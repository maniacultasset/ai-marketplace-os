"""`listing_submissions`, `publish_field_results` and `listing_items` (S21 T6, T7; DATABASE.md
:834-887). Every statement is tenant-scoped (invariant 5); the 0004 guards (`ls_guard`,
`li_guard`) and the 0008 retry rule are the database backstops.

- `ListingSubmissionRepository`: the write-ahead `pending` row (`insert_pending`; a second open row
  of a listing is refused by `ux_ls_open` → 409 SUBMISSION_IN_FLIGHT), `mark_sent`, the fenced
  `resolve` (only a `pending` row, and only the given job's when `job_id` is passed), the sync's
  `accepted → …` move (`settle_accepted`), `supersede_open_accepted` (a newer version's attempt 1),
  `count_for_version`, `latest`, `sends_of` (every send of some listings, for the comparison with
  the marketplace), `accepted_skus`, `unanswered_creates` and, for a family's send,
  `unanswered_items` (whose item a SKU on the marketplace is) and the keyset `page` (newest first
  by `(created_at, id)`).
- `PublishFieldResultRepository`: append-only field verdicts and the retry payload of DATABASE.md
  :887: `DISTINCT ON (listing_item_id, field)` newest first over the approved version's rows,
  **then** filtered to `failed` (filtering first would resend a field that later succeeded).
  A family's send also keeps one **mark** per item here (`MARK`), saved before the item is written.
  It is Kuinn's own note and no field: every read of verdicts starts from `_verdicts`, which leaves
  it out, and only `item_answers` and `unanswered_items` tell of it.
- `ListingItemRepository`: the items upserted with the pending row (`first_submitted_at` set once),
  per-item state writes and reads by listing.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from mkos_schemas.codes import ErrorCode
from sqlalchemy import and_, func, literal, null, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.logging import get_logger
from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.integrity import map_db_error, to_conflict
from app.db.models.listings import Listing, ListingItem
from app.db.models.ops import ListingSubmission, PublishFieldResult
from app.repositories.base import TenantScopedRepository
from app.repositories.listings import db_values, job_actor

PAGE_LIMIT_MAX: Final = 200
TERMINAL_OUTCOMES: Final = frozenset(
    {"partially_accepted", "rejected", "error", "live", "superseded"}
)


MARK: Final = "request"
"""The `field` of a mark: a legal path that no marketplace answer names. The table's unique key
(send, item, field) gives it once, so one run writes the item."""
ANSWERS_AT_ONCE: Final = 2000
"""Rows of one insert: a statement takes a limited number of values, and a family has many rows."""

_log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class SendRow:
    """V2 week 2 T60: one send of a listing as the comparison with the marketplace reads it."""

    id: uuid.UUID
    listing_id: uuid.UUID
    version_id: uuid.UUID
    operation: str
    outcome: str
    payload_key: str
    responded_at: datetime | None
    resolved_at: datetime | None = None
    error_code: str | None = None

    @property
    def refused_later(self) -> bool:
        """The marketplace took it at first, and a later read closed it as refused."""
        return (
            self.outcome in ("rejected", "error")
            and self.responded_at is not None
            and self.resolved_at is not None
            and self.resolved_at > self.responded_at
        )


@dataclass(frozen=True, slots=True)
class UnansweredItem:
    """An item that went out with no answer: its SKU, the file of its send, seconds since then."""

    seller_sku: str
    payload_key: str
    age_s: float


@dataclass(frozen=True, slots=True)
class NewSubmission:
    """The columns of one write-ahead `pending` row (DATABASE.md:850-869)."""

    id: uuid.UUID
    listing_id: uuid.UUID
    listing_version_id: uuid.UUID
    marketplace: str
    marketplace_account_id: uuid.UUID
    job_id: uuid.UUID
    attempt: int
    operation: str
    payload_sha256: bytes
    payload_storage_key: str
    facts_digest: bytes
    idempotency_key: str
    requested_by_user_id: uuid.UUID
    field_paths: Sequence[str] | None = None
    retry_justification: str | None = None
    previous_submission_id: uuid.UUID | None = None
    # SI11 (T13, T41): an automatic resend is `system` (with `changed_input`) and lists what the
    # adapter changed (`corrections_json`, DATABASE.md:966-975)
    actor_type: Literal["user", "system"] = "user"
    corrections: Sequence[Mapping[str, Any]] | None = None


async def _run(db: Any, stmt: Any) -> Any:
    try:
        return await db.execute(stmt, execution_options={"populate_existing": True})
    except IntegrityError as exc:
        raise to_conflict(exc) from exc
    except DBAPIError as exc:
        mapped = map_db_error(exc)
        if mapped is not None:
            raise mapped from exc
        raise


class ListingSubmissionRepository(TenantScopedRepository[ListingSubmission]):
    model = ListingSubmission

    def _own_session(self) -> None:
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("listing_submissions write for another tenant's session")

    async def repoint_account(
        self,
        listing_ids: Sequence[uuid.UUID],
        from_ids: Sequence[uuid.UUID],
        to_id: uuid.UUID,
    ) -> int:
        """Move the submissions of `listing_ids` from the revoked `from_ids` to their listings' new
        account `to_id` (a reconnect of the same seller, `_adopt_revoked`), terminal rows
        included; the rows moved. ls_guard (0011b) allows exactly this move, so the attempt cap,
        the pending check and the previous-attempt FK keep working, and the old account's purge
        (Amazon DPP 1.7) never deletes this history."""
        self._own_session()
        if not listing_ids or not from_ids:
            return 0
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(ListingSubmission)
            .where(
                criterion,
                ListingSubmission.listing_id.in_(tuple(listing_ids)),
                ListingSubmission.marketplace_account_id.in_(tuple(from_ids)),
            )
            .values(marketplace_account_id=to_id)
        )
        result = await self.db.execute(stmt)
        return int(getattr(result, "rowcount", 0) or 0)

    async def insert_pending(self, new: NewSubmission) -> ListingSubmission:
        self._own_session()
        stmt = (
            pg_insert(ListingSubmission)
            .values(
                id=new.id,
                tenant_id=self.tenant_id,
                listing_id=new.listing_id,
                listing_version_id=new.listing_version_id,
                marketplace=new.marketplace,
                marketplace_account_id=new.marketplace_account_id,
                job_id=new.job_id,
                attempt=new.attempt,
                operation=new.operation,
                field_paths=None if new.field_paths is None else list(new.field_paths),
                payload_sha256=new.payload_sha256,
                payload_storage_key=new.payload_storage_key,
                facts_digest=new.facts_digest,
                idempotency_key=new.idempotency_key,
                retry_justification=new.retry_justification,
                previous_submission_id=new.previous_submission_id,
                requested_by_user_id=new.requested_by_user_id,
                actor_type=new.actor_type,
                corrections_json=None if new.corrections is None else list(new.corrections),
            )
            .returning(ListingSubmission)
        )
        row: ListingSubmission = (await _run(self.db, stmt)).scalar_one()
        return row

    async def get(self, submission_id: uuid.UUID) -> ListingSubmission | None:
        return await self.get_by_id(submission_id)

    async def latest(self, listing_id: uuid.UUID) -> ListingSubmission | None:
        stmt = (
            self._select()
            .where(ListingSubmission.listing_id == listing_id)
            .order_by(ListingSubmission.created_at.desc(), ListingSubmission.attempt.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def sends_of(
        self, listing_ids: Sequence[uuid.UUID]
    ) -> dict[uuid.UUID, builtins.list[SendRow]]:
        """V2 week 2 T60: every send of each listing, oldest first, in one query; a listing never
        sent is absent."""
        ids = sorted(set(listing_ids))
        if not ids:
            return {}
        t = ListingSubmission
        stmt = (
            self._select()
            .where(t.listing_id.in_(ids))
            .order_by(t.listing_id, t.created_at, t.attempt)
            .with_only_columns(
                t.id,
                t.listing_id,
                t.listing_version_id,
                t.operation,
                t.outcome,
                t.payload_storage_key,
                t.responded_at,
                t.resolved_at,
                t.error_code,
            )
        )
        out: dict[uuid.UUID, builtins.list[SendRow]] = {}
        for row in (await self.db.execute(stmt)).all():
            out.setdefault(row[1], []).append(SendRow(*row))
        return out

    async def error_reports(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, dict[str, Any]]:
        """The error report of each send that has one, in one query."""
        wanted = sorted(set(ids))
        if not wanted:
            return {}
        t = ListingSubmission
        stmt = self._select().where(t.id.in_(wanted)).with_only_columns(t.id, t.error_report_json)
        return {row[0]: row[1] for row in (await self.db.execute(stmt)).all() if row[1]}

    async def facts_digests(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, bytes]:
        """V2 week 2 T66: the facts digest each send was approved with, in one query."""
        wanted = sorted(set(ids))
        if not wanted:
            return {}
        t = ListingSubmission
        stmt = self._select().where(t.id.in_(wanted)).with_only_columns(t.id, t.facts_digest)
        return {row[0]: row[1] for row in (await self.db.execute(stmt)).all()}

    async def open_for_listing(self, listing_id: uuid.UUID) -> ListingSubmission | None:
        stmt = self._select().where(
            ListingSubmission.listing_id == listing_id,
            ListingSubmission.outcome.in_(("pending", "accepted")),
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def count_for(self, listing_id: uuid.UUID) -> int:
        """Every submission of the listing, all versions (the resolution read numbers sends)."""
        stmt = (
            self._select()
            .where(ListingSubmission.listing_id == listing_id)
            .with_only_columns(func.count())
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def count_for_version(self, listing_id: uuid.UUID, version_id: uuid.UUID) -> int:
        stmt = (
            self._select()
            .where(
                ListingSubmission.listing_id == listing_id,
                ListingSubmission.listing_version_id == version_id,
            )
            .with_only_columns(func.count())
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def has_outcome(
        self, listing_id: uuid.UUID, version_id: uuid.UUID, outcomes: Sequence[str]
    ) -> bool:
        stmt = (
            self._select()
            .where(
                ListingSubmission.listing_id == listing_id,
                ListingSubmission.listing_version_id == version_id,
                ListingSubmission.outcome.in_(list(outcomes)),
            )
            .with_only_columns(ListingSubmission.id)
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def listing_has_outcome(self, listing_id: uuid.UUID, outcomes: Sequence[str]) -> bool:
        """`has_outcome` over every version of the listing: whether any attempt of it ever
        reached the marketplace (an older version's partial makes the next version an update)."""
        stmt = (
            self._select()
            .where(
                ListingSubmission.listing_id == listing_id,
                ListingSubmission.outcome.in_(list(outcomes)),
            )
            .with_only_columns(ListingSubmission.id)
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def accepted_skus(self, listing_id: uuid.UUID) -> frozenset[str]:
        """The listing's seller SKUs the marketplace ever accepted from Kuinn, by the sends alone:
        a field of the item was accepted, or a whole send was that had the item (one found applied
        by a read keeps no field rows; one settled later was answered first)."""
        s, r, item = ListingSubmission, PublishFieldResult, ListingItem
        by_field = (
            select(item.seller_sku)
            .join(r, and_(r.listing_item_id == item.id, r.tenant_id == item.tenant_id))
            .where(
                self._criterion_for(item),
                self._criterion_for(r),
                item.listing_id == listing_id,
                r.status == "succeeded",
            )
        )
        by_send = (
            select(item.seller_sku)
            .join(s, and_(s.listing_id == item.listing_id, s.tenant_id == item.tenant_id))
            .where(
                self._criterion_for(item),
                self._criterion_for(s),
                item.listing_id == listing_id,
                s.operation.in_(("create", "update")),
                s.created_at >= item.first_submitted_at,
                or_(
                    s.outcome.in_(("accepted", "live", "superseded")),
                    s.resolved_at > s.responded_at,
                ),
            )
        )
        found: set[str] = set()
        for stmt in (by_field, by_send):
            found.update((await self.db.execute(self._scoped_read(stmt.distinct()))).scalars())
        return frozenset(found)

    async def unanswered_creates(self, listing_id: uuid.UUID) -> builtins.list[str]:
        """The snapshot keys of the listing's `create` sends that went out and got no answer:
        still `pending`, or closed because a read did not find them."""
        s = ListingSubmission
        stmt = (
            self._select()
            .where(
                s.listing_id == listing_id,
                s.operation == "create",
                s.sent_at.is_not(None),
                or_(
                    s.outcome == "pending",
                    s.error_code == ErrorCode.SUBMISSION_NOT_APPLIED.value,
                ),
            )
            .with_only_columns(s.payload_storage_key)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def unanswered_items(self, listing_id: uuid.UUID) -> builtins.list[UnansweredItem]:
        """The items of the listing's family sends, of any outcome, that went out and never got an
        answer: a mark, and no other row than the ones that closed the send without one."""
        s, r, item = ListingSubmission, PublishFieldResult, ListingItem
        marks = (
            select(
                r.submission_id,
                r.listing_item_id,
                item.seller_sku,
                s.payload_storage_key,
                func.extract("epoch", func.now() - r.created_at),
            )
            .join(s, and_(s.id == r.submission_id, s.tenant_id == r.tenant_id))
            .join(item, and_(item.id == r.listing_item_id, item.tenant_id == r.tenant_id))
            .where(
                self._criterion_for(r),
                self._criterion_for(s),
                self._criterion_for(item),
                s.listing_id == listing_id,
                r.field == MARK,
            )
        )
        found = (await self.db.execute(self._scoped_read(marks))).all()
        if not found:
            return []
        answers = (
            select(r.submission_id, r.listing_item_id)
            .where(
                self._criterion_for(r),
                r.submission_id.in_({row[0] for row in found}),
                r.field != MARK,
                or_(
                    r.status != "failed",
                    r.error_json["error_code"].astext != ErrorCode.SUBMISSION_NOT_APPLIED.value,
                ),
            )
            .distinct()
        )
        answered = {tuple(row) for row in (await self.db.execute(self._scoped_read(answers))).all()}
        return [
            UnansweredItem(sku, key, float(age))
            for send, item_id, sku, key, age in found
            if (send, item_id) not in answered
        ]

    async def lock_open(self, submission_id: uuid.UUID) -> ListingSubmission | None:
        """The send, its row locked, while it is `pending`: nothing closes it meanwhile."""
        stmt = (
            self._select()
            .where(ListingSubmission.id == submission_id, ListingSubmission.outcome == "pending")
            .with_for_update()
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def last_for_version(
        self, listing_id: uuid.UUID, version_id: uuid.UUID
    ) -> ListingSubmission | None:
        stmt = (
            self._select()
            .where(
                ListingSubmission.listing_id == listing_id,
                ListingSubmission.listing_version_id == version_id,
            )
            .order_by(ListingSubmission.attempt.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    def _write(self, *where: Any) -> Any:
        criterion = self._tenant_criterion(include_platform=False)
        return self._scoped_write(update(ListingSubmission).where(criterion, *where))

    async def mark_sent(self, submission_id: uuid.UUID) -> bool:
        self._own_session()
        stmt = (
            self._write(
                ListingSubmission.id == submission_id, ListingSubmission.outcome == "pending"
            )
            .values(sent_at=func.now())
            .returning(ListingSubmission.id)
        )
        return (await _run(self.db, stmt)).scalar_one_or_none() is not None

    async def resolve(
        self,
        submission_id: uuid.UUID,
        *,
        outcome: str,
        job_id: uuid.UUID | None = None,
        error_code: str | None = None,
        report: Mapping[str, Any] | None = None,
        submission_ref: str | None = None,
        raw_key: str | None = None,
        raw_sha: bytes | None = None,
    ) -> bool:
        """`pending → outcome`, fenced on the row still `pending` (and on `job_id` when given):
        a stale job's write changes 0 rows and returns False."""
        self._own_session()
        where = [ListingSubmission.id == submission_id, ListingSubmission.outcome == "pending"]
        if job_id is not None:
            where.append(ListingSubmission.job_id == job_id)
        values: dict[str, Any] = {
            "outcome": outcome,
            "error_code": error_code,
            "error_report_json": null() if report is None else dict(report),
            "responded_at": func.now(),
            "resolved_at": func.now() if outcome in TERMINAL_OUTCOMES else None,
        }
        if submission_ref is not None:
            values["submission_ref"] = submission_ref[:128]
        if raw_key is not None:
            values["raw_response_storage_key"] = raw_key
            values["raw_response_sha256"] = raw_sha
        stmt = self._write(*where).values(**values).returning(ListingSubmission.id)
        return (await _run(self.db, stmt)).scalar_one_or_none() is not None

    async def settle_accepted(
        self,
        submission_id: uuid.UUID,
        *,
        outcome: str,
        error_code: str | None = None,
        report: Mapping[str, Any] | None = None,
    ) -> bool:
        """The status sync's `accepted → live | partially_accepted | rejected | error` (the last
        only as MARKETPLACE_UNCONFIRMED, `ls_guard`)."""
        self._own_session()
        stmt = (
            self._write(
                ListingSubmission.id == submission_id, ListingSubmission.outcome == "accepted"
            )
            .values(
                outcome=outcome,
                error_code=error_code,
                error_report_json=null() if report is None else dict(report),
                resolved_at=func.now(),
            )
            .returning(ListingSubmission.id)
        )
        return (await _run(self.db, stmt)).scalar_one_or_none() is not None

    async def supersede_open_accepted(self, listing_id: uuid.UUID, version_id: uuid.UUID) -> int:
        """An older version's open `accepted` row → `superseded` (DATABASE.md:872); run in the
        transaction that inserts the newer version's attempt 1."""
        self._own_session()
        stmt = (
            self._write(
                ListingSubmission.listing_id == listing_id,
                ListingSubmission.outcome == "accepted",
                ListingSubmission.listing_version_id != version_id,
            )
            .values(outcome="superseded", resolved_at=func.now())
            .returning(ListingSubmission.id)
        )
        return len((await _run(self.db, stmt)).all())

    async def page(
        self,
        listing_id: uuid.UUID,
        *,
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
    ) -> tuple[builtins.list[ListingSubmission], bool]:
        if isinstance(limit, bool) or not 1 <= limit <= PAGE_LIMIT_MAX:
            raise ValueError(f"limit must be in 1..{PAGE_LIMIT_MAX}")
        s = ListingSubmission
        stmt = self._select().where(s.listing_id == listing_id)
        if after is not None:
            at, row_id = after
            bound = tuple_(literal(at, s.created_at.type), literal(row_id, s.id.type))
            stmt = stmt.where(tuple_(s.created_at, s.id) < bound)
        stmt = stmt.order_by(s.created_at.desc(), s.id.desc()).limit(limit + 1)
        rows = builtins.list((await self.db.execute(stmt)).scalars())
        return rows[:limit], len(rows) > limit


@dataclass(frozen=True, slots=True)
class NewFieldResult:
    submission_id: uuid.UUID
    listing_id: uuid.UUID
    listing_version_id: uuid.UUID
    listing_item_id: uuid.UUID
    field: str
    status: str
    error_json: Mapping[str, Any] | None = None
    marketplace_code: str | None = None


@dataclass(frozen=True, slots=True)
class ItemAnswer:
    """What a send has of one item: seconds since its mark (None: never written), its verdicts."""

    mark_age_s: float | None
    rows: tuple[PublishFieldResult, ...]


class PublishFieldResultRepository(TenantScopedRepository[PublishFieldResult]):
    model = PublishFieldResult

    def _verdicts(self) -> Any:
        """Every read of what a marketplace answered: a mark is no answer."""
        return self._select().where(PublishFieldResult.field != MARK)

    def _insert(self, rows: Sequence[NewFieldResult]) -> Any:
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("publish_field_results write for another tenant")
        return pg_insert(PublishFieldResult).values(
            [
                {
                    "tenant_id": self.tenant_id,
                    "submission_id": r.submission_id,
                    "listing_id": r.listing_id,
                    "listing_version_id": r.listing_version_id,
                    "listing_item_id": r.listing_item_id,
                    "field": r.field,
                    "status": r.status,
                    "error_json": null() if r.error_json is None else dict(r.error_json),
                    "marketplace_code": (
                        None if r.marketplace_code is None else r.marketplace_code[:128]
                    ),
                }
                for r in rows
            ]
        )

    async def insert_many(self, rows: Sequence[NewFieldResult]) -> int:
        if not rows:
            return 0
        await _run(self.db, self._insert(rows))
        return len(rows)

    async def add_mark(self, send: ListingSubmission, item_id: uuid.UUID) -> bool:
        """The mark of one item of `send`, saved before it is written. False: it is there already,
        so the write is another run's. A transaction that has it open makes this one wait."""
        mark = NewFieldResult(
            submission_id=send.id,
            listing_id=send.listing_id,
            listing_version_id=send.listing_version_id,
            listing_item_id=item_id,
            field=MARK,
            status="skipped",
        )
        stmt = self._insert([mark]).on_conflict_do_nothing(
            index_elements=["submission_id", "listing_item_id", "field"]
        )
        made = await _run(self.db, stmt.returning(PublishFieldResult.id))
        return made.scalar_one_or_none() is not None

    async def add_answers(self, rows: Sequence[NewFieldResult]) -> None:
        """The verdicts that are not there yet; one that is stays as it was first told."""
        for start in range(0, len(rows), ANSWERS_AT_ONCE):
            stmt = self._insert(rows[start : start + ANSWERS_AT_ONCE]).on_conflict_do_nothing(
                index_elements=["submission_id", "listing_item_id", "field"]
            )
            await _run(self.db, stmt)

    async def item_answers(self, submission_id: uuid.UUID) -> dict[uuid.UUID, ItemAnswer]:
        """What the send has of each item, by listing item; one never written is absent."""
        r = PublishFieldResult
        marks = (
            self._select()
            .where(r.submission_id == submission_id, r.field == MARK)
            .with_only_columns(r.listing_item_id, func.extract("epoch", func.now() - r.created_at))
        )
        ages = {row[0]: float(row[1]) for row in (await self.db.execute(marks)).all()}
        rows: dict[uuid.UUID, builtins.list[PublishFieldResult]] = {}
        for row in await self.for_submissions([submission_id]):
            rows.setdefault(row.listing_item_id, []).append(row)
        return {
            item_id: ItemAnswer(ages.get(item_id), tuple(rows.get(item_id, ())))
            for item_id in {*ages, *rows}
        }

    async def retry_payload(
        self, listing_id: uuid.UUID, version_id: uuid.UUID
    ) -> dict[str, tuple[str, ...]]:
        """{seller_sku: failed paths}: the newest verdict per (item, field) of the version, then
        only the failed ones (DATABASE.md:887)."""
        r = PublishFieldResult
        latest = (
            self._verdicts()
            .where(r.listing_id == listing_id, r.listing_version_id == version_id)
            .with_only_columns(r.listing_item_id, r.field, r.status)
            .distinct(r.listing_item_id, r.field)
            .order_by(r.listing_item_id, r.field, r.created_at.desc(), r.id.desc())
            .subquery()
        )
        stmt = self._scoped_outer(
            select(latest.c.listing_item_id, latest.c.field)
            .where(latest.c.status == "failed")
            .order_by(latest.c.listing_item_id, latest.c.field),
            latest,
        )
        failed: dict[uuid.UUID, builtins.list[str]] = {}
        for item_id, path in (await self.db.execute(stmt)).all():
            failed.setdefault(item_id, []).append(path)
        if not failed:
            return {}
        skus = {
            row.id: row.seller_sku
            for row in await ListingItemRepository(self.db, self.tenant_id).for_listing(listing_id)
        }
        return {skus[i]: tuple(sorted(paths)) for i, paths in failed.items() if i in skus}

    async def newest_on(self, listing_id: uuid.UUID, field: str) -> dict[str, str]:
        """{seller_sku: status} of the listing's newest verdict on `field`, over every version; an
        item that never had one is absent."""
        r = PublishFieldResult
        stmt = (
            self._verdicts()
            .where(r.listing_id == listing_id, r.field == field)
            .with_only_columns(r.listing_item_id, r.status)
            .distinct(r.listing_item_id)
            .order_by(r.listing_item_id, r.created_at.desc(), r.id.desc())
        )
        found = {row[0]: str(row[1]) for row in (await self.db.execute(stmt)).all()}
        if not found:
            return {}
        items = await ListingItemRepository(self.db, self.tenant_id).for_listing(listing_id)
        return {i.seller_sku: found[i.id] for i in items if i.id in found}

    async def for_submissions(
        self, submission_ids: Sequence[uuid.UUID]
    ) -> builtins.list[PublishFieldResult]:
        if not submission_ids:
            return []
        stmt = (
            self._verdicts()
            .where(PublishFieldResult.submission_id.in_(list(submission_ids)))
            .order_by(PublishFieldResult.listing_item_id, PublishFieldResult.field)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())


@dataclass(frozen=True, slots=True)
class NewItem:
    product_id: uuid.UUID
    item_role: str
    seller_sku: str


class ListingItemRepository(TenantScopedRepository[ListingItem]):
    model = ListingItem

    async def listing_ids_by_sku(
        self, account_id: uuid.UUID, skus: Sequence[str]
    ) -> dict[str, uuid.UUID]:
        """v2-1 T18: the Kuinn listing each seller SKU belongs to on the account (non-archived
        listings only). When one SKU is on two listings of the account, the most recently
        published wins (`last_published_at DESC NULLS LAST, id`); a tie is logged with counts
        only."""
        if not isinstance(account_id, uuid.UUID):
            raise ValueError("account_id must be a UUID")
        wanted = sorted({sku for sku in skus if isinstance(sku, str)})
        if not wanted:
            return {}
        item, listing = ListingItem, Listing
        stmt = self._scoped_read(
            select(item.seller_sku, listing.id)
            .join(listing, and_(listing.id == item.listing_id, listing.tenant_id == item.tenant_id))
            .where(
                self._criterion_for(item),
                self._criterion_for(listing),
                listing.marketplace_account_id == account_id,
                listing.archived_at.is_(None),
                item.seller_sku.in_(wanted),
            )
            .order_by(item.seller_sku, listing.last_published_at.desc().nulls_last(), listing.id)
        )
        out: dict[str, uuid.UUID] = {}
        shared = 0
        for sku, listing_id in (await self.db.execute(stmt)).all():
            if sku in out:
                shared += int(out[sku] != listing_id)
                continue
            out[sku] = listing_id
        if shared:
            _log.info("listing_items.sku_on_two_listings", skus=len(out), shared=shared)
        return out

    async def published_skus(self, account_id: uuid.UUID) -> dict[str, uuid.UUID]:
        """v2-4 T5 (CD8): every seller SKU of the account's Kuinn listings that reached the
        marketplace (`last_published_at` set; provisional: a published listing being edited
        again is still live) and are not archived, to its listing. One SKU on two listings
        follows `listing_ids_by_sku`'s rule (the most recently published wins)."""
        if not isinstance(account_id, uuid.UUID):
            raise ValueError("account_id must be a UUID")
        item, listing = ListingItem, Listing
        stmt = self._scoped_read(
            select(item.seller_sku, listing.id)
            .join(listing, and_(listing.id == item.listing_id, listing.tenant_id == item.tenant_id))
            .where(
                self._criterion_for(item),
                self._criterion_for(listing),
                listing.marketplace_account_id == account_id,
                listing.archived_at.is_(None),
                listing.last_published_at.is_not(None),
                item.seller_sku.is_not(None),
            )
            .order_by(item.seller_sku, listing.last_published_at.desc().nulls_last(), listing.id)
        )
        out: dict[str, uuid.UUID] = {}
        for sku, listing_id in (await self.db.execute(stmt)).all():
            out.setdefault(sku, listing_id)
        return out

    async def upsert_for_submission(
        self, listing_id: uuid.UUID, marketplace: str, items: Sequence[NewItem]
    ) -> dict[str, ListingItem]:
        """Insert the listing's items (`li_guard` checks role, product and SKU) or keep the
        existing rows; `first_submitted_at` is set once. Returns {seller_sku: row}."""
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("listing_items write for another tenant's session")
        for one in items:
            stmt = (
                pg_insert(ListingItem)
                .values(
                    tenant_id=self.tenant_id,
                    listing_id=listing_id,
                    marketplace=marketplace,
                    product_id=one.product_id,
                    item_role=one.item_role,
                    seller_sku=one.seller_sku,
                    first_submitted_at=func.now(),
                )
                .on_conflict_do_update(
                    index_elements=[ListingItem.listing_id, ListingItem.product_id],
                    set_={
                        "first_submitted_at": func.coalesce(
                            ListingItem.first_submitted_at, func.now()
                        )
                    },
                )
            )
            await _run(self.db, stmt)
        return {row.seller_sku: row for row in await self.for_listing(listing_id)}

    async def add_adopted_standalone(
        self,
        *,
        listing_id: uuid.UUID,
        marketplace: str,
        product_id: uuid.UUID,
        seller_sku: str,
        external_id: str | None,
        submitted_at: datetime | None = None,
    ) -> None:
        """v2-5 W2-B: the one standalone item of an adopted listing, `processing` until the
        queued status sync reads it (`li_guard` checks role, product and SKU). The item is
        already on the marketplace, so `first_submitted_at` is set (`ck_item_live_minimum`:
        any state but `not_submitted` needs it): the read it was adopted from, else now."""
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("listing_items write for another tenant's session")
        stmt = pg_insert(ListingItem).values(
            tenant_id=self.tenant_id,
            listing_id=listing_id,
            marketplace=marketplace,
            product_id=product_id,
            item_role="standalone",
            seller_sku=seller_sku,
            external_id=external_id,
            marketplace_state="processing",
            first_submitted_at=submitted_at if submitted_at is not None else func.now(),
        )
        await _run(self.db, stmt)

    async def for_listing(self, listing_id: uuid.UUID) -> builtins.list[ListingItem]:
        stmt = (
            self._select()
            .where(ListingItem.listing_id == listing_id)
            .order_by(ListingItem.seller_sku)
            .execution_options(populate_existing=True)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def for_listings(self, listing_ids: Sequence[uuid.UUID]) -> builtins.list[ListingItem]:
        """V2 week 2 T48: the items of the listings, by listing and SKU, in one query."""
        ids = sorted(set(listing_ids))
        if not ids:
            return []
        stmt = (
            self._select()
            .where(ListingItem.listing_id.in_(ids))
            .order_by(ListingItem.listing_id, ListingItem.seller_sku)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def write_state(
        self, item_id: uuid.UUID, *, job_id: uuid.UUID | None = None, **values: Any
    ) -> None:
        """One item's state columns (`marketplace_state`, `external_id`, `live_*`,
        `last_synced_at`); `state_changed_at` follows a state change. `live` needs the job GUC
        (`li_guard`): the caller binds it."""
        allowed = {
            "marketplace_state",
            "external_id",
            "live_url",
            "live_version_id",
            "live_confirmed_at",
            "last_synced_at",
        }
        if not values or set(values) - allowed:
            raise ValueError("only the item state columns are written here")
        criterion = self._tenant_criterion(include_platform=False)
        values = db_values(values)
        if "marketplace_state" in values:
            values["state_changed_at"] = func.now()
        stmt = self._scoped_write(
            update(ListingItem).where(criterion, ListingItem.id == item_id).values(**values)
        )
        async with job_actor(self.db, job_id):  # `li_guard`: `live` only from a job
            await _run(self.db, stmt)
