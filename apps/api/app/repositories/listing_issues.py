"""`listing_issues` (DATABASE.md §5.7 :1304-1336; S19 T17): the seller's issue rows.

- `upsert_open(new)`: `INSERT … ON CONFLICT (listing_id, dedupe_key) WHERE status='open' DO UPDATE
  SET occurrences + 1, last_seen_at, last_validation_run_id, message, value_submitted` (the
  `li_one_open` index); a fresh row links `recurrence_of_id` to the latest closed row with the
  same key. Returns the row and whether it was new.
- `close_missing(listing_id, source, keep_keys, resolution, ...)`: closes this listing's open rows
  of one source whose key is not in `keep_keys`. `field_paths=None` is full scope (rules,
  schema and vision runs); a list closes only rows on those paths (an adapter result covers the
  fields it sent); an empty list closes nothing.
- `page(filters, after=, limit=)`: the inbox, newest first by `(created_at, id)` (the open-inbox
  and all-status indexes).
- `open_row(listing_id, key)` and `close_open(issue_id, resolution)` (SI4): the open row of a key,
  and a system compare-and-set close in the status `closed_status(resolution)` names.
- `lock(issue_id)` and `dismiss(issue_id, user_id)`: the dismissal is a compare-and-set that only
  matches an open warning; `listing_issues_guard` (GRD01) is the backstop.
- `acknowledge(issue_id, user_id)` (0047, v2-4): the set-once compare-and-set that marks an open
  alert of an `ACKABLE_SOURCES` source as seen, never a dry run's row; the status stays `open`.

Every write is a Core statement scoped to the repository's tenant (no raw SQL INSERT).
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource
from sqlalchemy import (
    ColumnElement,
    and_,
    exists,
    func,
    literal,
    literal_column,
    not_,
    or_,
    select,
    text,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.integrity import map_db_error, to_conflict
from app.db.models.issues import HumanTask, ListingIssue
from app.db.models.listings import Listing
from app.repositories.base import TenantScopedRepository
from app.repositories.human_tasks import answered_with_value, task_in_inbox

PAGE_LIMIT_MAX: Final = 200
# 0047 (design V2-W2-0047 2.1): the sources whose open alerts a seller may acknowledge. A repository
# rule, not a DB CHECK: the v1.1 "new marketplace error" alert is the adapter row, not a monitor
# row. A `health` mirror row (and any V1 rules or vision row) is never acknowledged.
ACKABLE_SOURCES: Final = frozenset(
    {
        ErrorSource.MONITOR.value,
        ErrorSource.AMAZON_ADAPTER.value,
        ErrorSource.FLIPKART_ADAPTER.value,
    }
)
# v2-4 (design V2-W2 5.5): the one acknowledgeable source whose open row is repeated only by a
# new event (the monitor pass), so `last_seen_at > acknowledged_at` is a real re-raise there. An
# adapter row is repeated by every status sync while the error persists (never a re-raise;
# `services.monitoring.lifecycle.REPEATING_SOURCES`).
RERAISABLE_SOURCE: Final = ErrorSource.MONITOR.value
OPEN: Final = "open"
# v2-3 (B1, AC11): sources whose rows are advisory. The Inbox list, its groups and its count show
# them; Home's tiles, the needs-you count and the display state never count them, so a health
# mirror row (and, v2-4 D8, a monitor row) changes nothing a V1 seller already sees.
INERT_ISSUE_SOURCES: Final = frozenset({"health", "monitor"})
# V2 week 2 T66: the monitor row that records a difference the seller accepted (`services.sent_kept`)
KEPT_FIELD: Final = "sent_kept"
# Kuinn's own checks: each covers the current version whole and closes what it no longer finds
OWN_CHECKS: Final = ("rules_engine", "vision_model", "schema")
# SI11 (CP-D4): the dry run's rows (`services.issues.PREVIEW_SUFFIX`); `|` is not a LIKE wildcard
PREVIEW_KEY_LIKE: Final = "%|preview"


@dataclass(frozen=True, slots=True)
class NewIssue:
    listing_id: uuid.UUID
    marketplace: str
    source: str
    field_path: str
    error_code: str
    error_class: str
    retry_class: str
    severity: str
    message: str
    dedupe_key: str
    listing_version_id: uuid.UUID | None = None
    validation_run_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    listing_item_id: uuid.UUID | None = None
    auto_fixable: bool = False
    fix_action: str | None = None
    rule_id: uuid.UUID | None = None
    marketplace_code: str | None = None
    suggestion: str | None = None
    value_submitted: str | None = None


@dataclass(frozen=True, slots=True)
class IssueFilter:
    status: str = OPEN
    listing_id: uuid.UUID | None = None
    source: str | None = None
    error_code: str | None = None
    marketplace: str | None = None


def closed_status(resolution: str) -> str:
    """The closed status a resolution takes: `auto_fixed` only for `deterministic_fix`
    (ck_listing_issues_auto_fixed); every other one, `ai_correction` included, is `resolved`."""
    return "auto_fixed" if resolution == "deterministic_fix" else "resolved"


def format_missing() -> ColumnElement[bool]:
    """The row says Kuinn holds no marketplace format for the category (`CATEGORY_NOT_MAPPED`).
    Nothing in the listing is wrong and no seller can fix it, so for a person it is no job: it is
    left out of the needs-you count, Home's blocking issues and the Inbox, and the listing reads
    `publish_state: waiting_for_format` instead. The one definition of all of them. The checks
    that decide (`ListingIssueRepository.open_errors`, the approve and the publish) still see it."""
    return and_(
        ListingIssue.error_code == ErrorCode.CATEGORY_NOT_MAPPED.value,
        ListingIssue.severity == "error",
        ListingIssue.source.not_in(INERT_ISSUE_SOURCES),
    )


def issue_in_inbox() -> ColumnElement[bool]:
    """An issue the Inbox lists: not one of an archived listing (its product was deleted), nor a
    missing marketplace format (`format_missing`), nor the record of an accepted difference
    (`KEPT_FIELD`: an answer of the seller, not a problem). The one definition of the Issues list, its
    count and the Home summary's (client pass 2, B16)."""
    archived = exists(
        select(Listing.id)
        .where(
            Listing.tenant_id == ListingIssue.tenant_id,
            Listing.id == ListingIssue.listing_id,
            Listing.archived_at.is_not(None),
        )
        .correlate_except(Listing)  # a caller may join listings itself
    )
    return and_(~archived, not_(format_missing()), ListingIssue.field_path != KEPT_FIELD)


def waits_on_open_question() -> ColumnElement[bool]:
    """The issue row's `human_task_id` names an open task the Inbox lists (`task_in_inbox`): the
    All view shows such an issue only as its question. The one definition of
    `issues_without_question` (Home's Inbox counts) and of the grouped Inbox's All view (G1)."""
    return (
        select(literal(1))
        .where(
            HumanTask.tenant_id == ListingIssue.tenant_id,
            HumanTask.id == ListingIssue.human_task_id,
            HumanTask.status == "open",
            task_in_inbox(),
        )
        .exists()
    )


def on_any_version() -> ColumnElement[bool]:
    """The open row speaks of the listing as it is now, whatever version it names: it names none
    (a listing-level answer), or one of our own checks raised it (`OWN_CHECKS`).

    A row keeps the version it was first opened on (`listing_issues_guard`), and a check that
    finds the same problem on a later version repeats that row. A check closes the row once it no
    longer finds the problem, so while the row is open the problem is there, and after an edit it
    is still counted. A marketplace's row answers for the version that was sent, so it counts on
    that version only. The one rule of `open_error_counts` and of Home (`home.open_errors`,
    `newest_open_errors`)."""
    return or_(
        ListingIssue.listing_version_id.is_(None),
        ListingIssue.source.in_(OWN_CHECKS),
    )


def on_current_version(
    versions: Sequence[tuple[uuid.UUID, uuid.UUID | None]],
) -> ColumnElement[bool]:
    """The row counts for its listing now, given `(listing_id, current_version_id)` pairs: it
    names the current version, or it is `on_any_version`."""
    current = [(listing, version) for listing, version in versions if version is not None]
    named = tuple_(ListingIssue.listing_id, ListingIssue.listing_version_id).in_(current)
    return or_(on_any_version(), named)


class ListingIssueRepository(TenantScopedRepository[ListingIssue]):
    model = ListingIssue

    def _own_session(self) -> None:
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("listing_issues write for another tenant's unit of work")

    async def _run(self, stmt: Any) -> Any:
        try:
            return await self.db.execute(stmt, execution_options={"populate_existing": True})
        except IntegrityError as exc:
            raise to_conflict(exc) from exc
        except DBAPIError as exc:
            mapped = map_db_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise

    async def latest_closed(self, listing_id: uuid.UUID, key: str) -> ListingIssue | None:
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id == listing_id,
                ListingIssue.dedupe_key == key,
                ListingIssue.status != OPEN,
            )
            .order_by(ListingIssue.resolved_at.desc(), ListingIssue.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def task_ids_for_job(self, job_id: uuid.UUID) -> builtins.list[uuid.UUID]:
        """The human tasks linked to the issues a job raised (S21: `human_resolution`)."""
        stmt = (
            self._select()
            .where(ListingIssue.job_id == job_id, ListingIssue.human_task_id.is_not(None))
            .with_only_columns(ListingIssue.human_task_id)
        )
        return [row for row in (await self.db.execute(stmt)).scalars() if row is not None]

    async def link_task(self, listing_id: uuid.UUID, job_id: uuid.UUID, task_id: uuid.UUID) -> int:
        """Link the open issues a job raised on a listing to a human task (S21 CP8)."""
        self._own_session()
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(ListingIssue)
            .where(
                criterion,
                ListingIssue.listing_id == listing_id,
                ListingIssue.job_id == job_id,
                ListingIssue.status == OPEN,
            )
            .values(human_task_id=task_id)
        ).returning(ListingIssue.id)
        return len((await self._run(stmt)).all())

    async def close_answered(
        self, listing_id: uuid.UUID, keys: Sequence[str], task_kinds: Sequence[str]
    ) -> int:
        """Close the open rows with these keys whose linked task of `task_kinds` a person already
        closed: the refusal that came back opens as a new row of the new job, so it gets its own
        task. An issue's job never changes, and both the task link and `human_resolution` read
        the issues of the last attempt's job."""
        self._own_session()
        if not keys:
            return 0
        done = exists(
            select(HumanTask.id).where(
                HumanTask.tenant_id == ListingIssue.tenant_id,
                HumanTask.id == ListingIssue.human_task_id,
                HumanTask.kind.in_(tuple(task_kinds)),
                HumanTask.status == "applied",
            )
        )
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(ListingIssue)
            .where(
                criterion,
                ListingIssue.listing_id == listing_id,
                ListingIssue.dedupe_key.in_(list(keys)),
                ListingIssue.status == OPEN,
                done,
            )
            .values(
                status=closed_status("human_answer"),
                resolution="human_answer",
                resolved_at=func.now(),
            )
        ).returning(ListingIssue.id)
        return len((await self._run(stmt)).all())

    async def unresolved_auth(self, listing_ids: Sequence[uuid.UUID]) -> builtins.list[uuid.UUID]:
        """The open `AUTH_EXPIRED` issues of `listing_ids` that no `answered`/`applied` task
        covers (the 0004 publish gate's anti-loop rule would refuse their listing's publish)."""
        if not listing_ids:
            return []
        covered = exists(
            select(HumanTask.id).where(
                HumanTask.tenant_id == ListingIssue.tenant_id,
                HumanTask.id == ListingIssue.human_task_id,
                HumanTask.status.in_(("answered", "applied")),
            )
        )
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id.in_(tuple(listing_ids)),
                ListingIssue.status == OPEN,
                ListingIssue.error_code == "AUTH_EXPIRED",
                ~covered,
            )
            .with_only_columns(ListingIssue.id)
            .order_by(ListingIssue.id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def open_errors(
        self,
        listing_id: uuid.UUID,
        sources: Sequence[str],
        *,
        channel: Literal["live", "preview"] | None = None,
    ) -> builtins.list[ListingIssue]:
        """SI4 A13: this listing's open blocking (`error`) rows of the given sources, oldest
        first: the rows a question may stand behind (a warning never asks, Approval record).
        SI11: `channel` keeps only the dry run's rows (`preview`) or only the others (`live`)."""
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id == listing_id,
                ListingIssue.status == OPEN,
                ListingIssue.severity == "error",
                ListingIssue.source.in_(tuple(sources)),
            )
            .order_by(ListingIssue.created_at, ListingIssue.id)
        )
        if channel is not None:
            is_preview = ListingIssue.dedupe_key.like(PREVIEW_KEY_LIKE)
            stmt = stmt.where(is_preview if channel == "preview" else not_(is_preview))
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def open_warning_keys(self, listing_id: uuid.UUID, source: str) -> set[str]:
        """Feedback 7: the dedupe keys of this listing's open `warning` rows of `source`, so a
        photo check can tell a warning the photos no longer raise (a recommended view added)."""
        stmt = self._select().where(
            ListingIssue.listing_id == listing_id,
            ListingIssue.status == OPEN,
            ListingIssue.severity == "warning",
            ListingIssue.source == source,
        )
        return {row.dedupe_key for row in (await self.db.execute(stmt)).scalars()}

    async def open_error_counts(
        self, versions: Sequence[tuple[uuid.UUID, uuid.UUID | None]]
    ) -> dict[uuid.UUID, int]:
        """The open blocking (`error`) rows per listing, of the given `(listing_id,
        current_version_id)` pairs: one grouped query for a whole page (the display state). A
        row counts when `on_current_version` says so: a marketplace's row of an older version is
        history, a row with no version or of our own checks is not. A missing marketplace format
        is left out (`format_missing`)."""
        if not versions:
            return {}
        current = dict(versions)
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id.in_(tuple(current)),
                on_current_version(versions),
                ListingIssue.status == OPEN,
                ListingIssue.severity == "error",
                ListingIssue.source.not_in(INERT_ISSUE_SOURCES),
                not_(format_missing()),
            )
            .with_only_columns(ListingIssue.listing_id, func.count())
            .group_by(ListingIssue.listing_id)
        )
        return {listing_id: int(n) for listing_id, n in (await self.db.execute(stmt)).all()}

    async def waiting_for_format(
        self, versions: Sequence[tuple[uuid.UUID, uuid.UUID | None]]
    ) -> set[uuid.UUID]:
        """The listings, of the given `(listing_id, current_version_id)` pairs, with an open
        `CATEGORY_NOT_MAPPED` error that counts now (`on_current_version`): Kuinn holds no marketplace format for
        them yet, so they cannot be sent, whatever else is open on them. One query for a page."""
        written = [(listing_id, version) for listing_id, version in versions if version is not None]
        if not written:
            return set()
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id.in_([listing_id for listing_id, _version in written]),
                on_current_version(written),
                ListingIssue.status == OPEN,
                format_missing(),
            )
            .with_only_columns(ListingIssue.listing_id)
            .distinct()
        )
        return set((await self.db.execute(stmt)).scalars())

    async def open_adapter_category_issue(
        self, listing_id: uuid.UUID, version_id: uuid.UUID | None
    ) -> uuid.UUID | None:
        """SI13 T8: the open marketplace `CATEGORY_MISMATCH` row of the listing's current version
        (the reason a rejected listing may still be recategorised), or None."""
        if version_id is None:
            return None
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id == listing_id,
                ListingIssue.listing_version_id == version_id,
                ListingIssue.status == OPEN,
                ListingIssue.severity == "error",
                ListingIssue.error_code == "CATEGORY_MISMATCH",
                ListingIssue.source.in_(("amazon_adapter", "flipkart_adapter")),
            )
            .with_only_columns(ListingIssue.id)
            .order_by(ListingIssue.created_at, ListingIssue.id)
            .limit(1)
        )
        found: uuid.UUID | None = (await self.db.execute(stmt)).scalar_one_or_none()
        return found

    async def open_by_ids(
        self, listing_id: uuid.UUID, issue_ids: Sequence[uuid.UUID]
    ) -> builtins.list[ListingIssue]:
        """SI11 T15: the listing's still open rows among `issue_ids`, oldest first."""
        if not issue_ids:
            return []
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id == listing_id,
                ListingIssue.status == OPEN,
                ListingIssue.id.in_(builtins.list(issue_ids)),
            )
            .order_by(ListingIssue.created_at, ListingIssue.id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def listings_for_task(
        self, task_id: uuid.UUID, sources: Sequence[str]
    ) -> builtins.list[uuid.UUID]:
        """SI11 T17: the listings with a row of `sources` linked to the task, in id order."""
        stmt = (
            self._select()
            .where(ListingIssue.human_task_id == task_id, ListingIssue.source.in_(tuple(sources)))
            .with_only_columns(ListingIssue.listing_id)
            .distinct()
            .order_by(ListingIssue.listing_id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def answered_paths(
        self, listing_id: uuid.UUID, sources: Sequence[str], kinds: Sequence[str]
    ) -> builtins.list[str]:
        """SI11 T17: the target paths of the questions answered with a value behind this listing's
        open rows of `sources` (the facts one fact-only version records), sorted."""
        answered = (
            select(HumanTask.target_path)
            .where(
                HumanTask.tenant_id == ListingIssue.tenant_id,
                HumanTask.id == ListingIssue.human_task_id,
                answered_with_value(),
                HumanTask.kind.in_(tuple(kinds)),
                HumanTask.target_path.is_not(None),
            )
            .scalar_subquery()
        )
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id == listing_id,
                ListingIssue.status == OPEN,
                ListingIssue.source.in_(tuple(sources)),
                ListingIssue.human_task_id.is_not(None),
            )
            .with_only_columns(answered)
            .distinct()
        )
        return sorted(p for p in (await self.db.execute(stmt)).scalars() if p is not None)

    async def blocking_task_ids(self, task_ids: Sequence[uuid.UUID]) -> set[uuid.UUID]:
        """QA 2026-11-09: the tasks of `task_ids` an open ERROR row is linked to (the question
        blocks a listing: `issue_questions` opens it for that row, or reuses it)."""
        if not task_ids:
            return set()
        stmt = (
            self._select()
            .where(
                ListingIssue.human_task_id.in_(list(task_ids)),
                ListingIssue.status == "open",
                ListingIssue.severity == "error",
            )
            .with_only_columns(ListingIssue.human_task_id)
            .distinct()
        )
        return {row for row in (await self.db.execute(stmt)).scalars() if row is not None}

    async def live_task_ids(self, listing_id: uuid.UUID) -> builtins.list[uuid.UUID]:
        """SI4 A12: the distinct human tasks linked to this listing's rows (any status) whose
        task is still live (`open`/`answered`): the ones to re-check after a sync."""
        live = exists(
            select(HumanTask.id).where(
                HumanTask.tenant_id == ListingIssue.tenant_id,
                HumanTask.id == ListingIssue.human_task_id,
                HumanTask.status.in_(("open", "answered")),
            )
        )
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id == listing_id,
                ListingIssue.human_task_id.is_not(None),
                live,
            )
            .with_only_columns(ListingIssue.human_task_id)
            .distinct()
            .order_by(ListingIssue.human_task_id)
        )
        return [row for row in (await self.db.execute(stmt)).scalars() if row is not None]

    async def task_link_counts(self, task_id: uuid.UUID) -> tuple[int, int]:
        """SI4 A12: (rows linked to the task, of them still open), across every listing."""
        stmt = (
            self._select()
            .where(ListingIssue.human_task_id == task_id)
            .with_only_columns(
                func.count(ListingIssue.id),
                func.count(ListingIssue.id).filter(ListingIssue.status == OPEN),
            )
        )
        total, still_open = (await self.db.execute(stmt)).one()
        return int(total), int(still_open)

    async def unlinked(self, issue_ids: Sequence[uuid.UUID]) -> builtins.list[uuid.UUID]:
        """SI11: of these rows, the open ones no human task stands behind, oldest first."""
        if not issue_ids:
            return []
        stmt = (
            self._select()
            .where(
                ListingIssue.id.in_(tuple(issue_ids)),
                ListingIssue.status == OPEN,
                ListingIssue.human_task_id.is_(None),
            )
            .with_only_columns(ListingIssue.id)
            .order_by(ListingIssue.created_at, ListingIssue.id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def link_ids(self, issue_ids: Sequence[uuid.UUID], task_id: uuid.UUID) -> int:
        """Link open issues, by id, to a human task."""
        self._own_session()
        if not issue_ids:
            return 0
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(ListingIssue)
            .where(criterion, ListingIssue.id.in_(tuple(issue_ids)), ListingIssue.status == OPEN)
            .values(human_task_id=task_id)
        ).returning(ListingIssue.id)
        return len((await self._run(stmt)).all())

    async def upsert_open(self, new: NewIssue) -> tuple[ListingIssue, bool]:
        self._own_session()
        previous = await self.latest_closed(new.listing_id, new.dedupe_key)
        values: dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "listing_id": new.listing_id,
            "marketplace": new.marketplace,
            "listing_item_id": new.listing_item_id,
            "listing_version_id": new.listing_version_id,
            "validation_run_id": new.validation_run_id,
            "last_validation_run_id": new.validation_run_id,
            "job_id": new.job_id,
            "source": new.source,
            "field_path": new.field_path,
            "error_code": new.error_code,
            "error_class": new.error_class,
            "retry_class": new.retry_class,
            "severity": new.severity,
            "auto_fixable": new.auto_fixable,
            "fix_action": new.fix_action,
            "rule_id": new.rule_id,
            "marketplace_code": new.marketplace_code,
            "message": new.message,
            "suggestion": new.suggestion,
            "value_submitted": new.value_submitted,
            "dedupe_key": new.dedupe_key,
            "recurrence_of_id": None if previous is None else previous.id,
        }
        insert = pg_insert(ListingIssue).values(**values)
        stmt: Any = insert.on_conflict_do_update(
            index_elements=[ListingIssue.listing_id, ListingIssue.dedupe_key],
            # a literal predicate: a bound one stops Postgres inferring `li_one_open` once psycopg
            # prepares the statement (from the 11th run on one connection)
            index_where=text("status = 'open'"),
            set_={
                "occurrences": ListingIssue.occurrences + 1,
                "last_seen_at": func.now(),
                "last_validation_run_id": insert.excluded.last_validation_run_id,
                "message": insert.excluded.message,
                "value_submitted": insert.excluded.value_submitted,
            },
        ).returning(ListingIssue, literal_column("(xmax = 0)").label("inserted"))
        row = (await self._run(stmt)).one()
        return row[0], bool(row[1])

    async def close_missing(
        self,
        listing_id: uuid.UUID,
        source: str,
        keep_keys: Sequence[str],
        resolution: str,
        resolver: uuid.UUID | None = None,
        *,
        field_paths: Sequence[str] | None = None,
        channel: Literal["live", "preview"] = "live",
        key_like: str | None = None,
    ) -> int:
        """Close this listing's open rows of `source` whose key is absent (module docstring).
        SI11 (CP-D4): only rows of `channel`: a preview row (key ending `|preview`) closes only by
        a later preview, a live row never by a preview. v2-5 (CR5e, B7): `key_like` limits the
        close to keys matching that LIKE pattern (the health mirror closes only its `check:`
        rows, never a fix's verify row)."""
        self._own_session()
        if field_paths is not None and not field_paths:
            return 0
        criterion = self._tenant_criterion(include_platform=False)
        status = closed_status(resolution)
        stmt = update(ListingIssue).where(
            criterion,
            ListingIssue.listing_id == listing_id,
            ListingIssue.source == source,
            ListingIssue.status == OPEN,
        )
        if keep_keys:
            stmt = stmt.where(ListingIssue.dedupe_key.not_in(list(keep_keys)))
        if field_paths is not None:
            stmt = stmt.where(ListingIssue.field_path.in_(list(field_paths)))
        if key_like is not None:
            stmt = stmt.where(ListingIssue.dedupe_key.like(key_like))
        is_preview = ListingIssue.dedupe_key.like(PREVIEW_KEY_LIKE)
        stmt = stmt.where(is_preview if channel == "preview" else not_(is_preview))
        stmt = self._scoped_write(
            stmt.values(
                status=status,
                resolution=resolution,
                resolved_at=func.now(),
                resolved_by_user_id=resolver,
            )
        ).returning(ListingIssue.id)
        return len((await self._run(stmt)).all())

    async def open_field_codes(
        self, listing_id: uuid.UUID, exclude_sources: Sequence[str]
    ) -> set[tuple[str, str]]:
        """v2-3 (AC9): the `(field_path, error_code)` of every open row (errors and warnings) of
        the listing from a source not in `exclude_sources`; the health mirror skips these."""
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id == listing_id,
                ListingIssue.status == OPEN,
                ListingIssue.source.not_in(tuple(exclude_sources)),
            )
            .with_only_columns(ListingIssue.field_path, ListingIssue.error_code)
        )
        return {(str(f), str(c)) for f, c in (await self.db.execute(stmt)).all()}

    async def open_live_severities(
        self, listing_id: uuid.UUID, sources: Collection[str]
    ) -> set[str]:
        """The severities of this listing's open rows of `sources`, the marketplace dry run's
        rows (`preview`) left out: whether the marketplace's own live issues are already in the
        Inbox (the health mirror's C02 skip)."""
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id == listing_id,
                ListingIssue.status == OPEN,
                ListingIssue.source.in_(tuple(sources)),
                not_(ListingIssue.dedupe_key.like(PREVIEW_KEY_LIKE)),
            )
            .with_only_columns(ListingIssue.severity)
            .distinct()
        )
        return {str(s) for s in (await self.db.execute(stmt)).scalars()}

    async def keys_with_code(
        self, listing_ids: Sequence[uuid.UUID], code: str
    ) -> builtins.list[str]:
        """The dedupe keys of every row (open or closed) of `code` on these listings, one query
        (v2-5: which fixes wrote their `FIX_VERIFY_FAILED` warning)."""
        wanted = sorted(set(listing_ids))
        if not wanted:
            return []
        stmt = (
            self._select()
            .where(ListingIssue.listing_id.in_(wanted), ListingIssue.error_code == code)
            .with_only_columns(ListingIssue.dedupe_key)
        )
        return [str(k) for k in (await self.db.execute(stmt)).scalars()]

    async def open_row(self, listing_id: uuid.UUID, key: str) -> ListingIssue | None:
        """The listing's open row with this key (`li_one_open`: at most one)."""
        stmt = self._select().where(
            ListingIssue.listing_id == listing_id,
            ListingIssue.dedupe_key == key,
            ListingIssue.status == OPEN,
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def open_for_source(
        self, listing_ids: Sequence[uuid.UUID], source: str
    ) -> builtins.list[ListingIssue]:
        """v2-4 T9 (AC7 sweeps): the open rows of `source` on these listings, one query. Rows
        already in the session are refreshed (`populate_existing`), so a re-read after this
        pass's own upserts sees their new `last_seen_at`."""
        wanted = sorted({i for i in listing_ids if isinstance(i, uuid.UUID)})
        if not wanted:
            return []
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id.in_(wanted),
                ListingIssue.source == source,
                ListingIssue.status == OPEN,
            )
            .order_by(ListingIssue.listing_id, ListingIssue.created_at, ListingIssue.id)
        )
        return builtins.list(
            (await self.db.execute(stmt, execution_options={"populate_existing": True})).scalars()
        )

    async def seen_at(self, listing_id: uuid.UUID, keys: Sequence[str]) -> dict[str, datetime]:
        """v2-4 T9 (CODE-PLAN B1): each key's `last_seen_at`, from its open row, else its newest
        closed row (dismissed or closed); a key never raised is absent. `resolved_at` is never
        used: a snapshot after the raising pass and before a dismissal must re-open."""
        wanted = sorted({k for k in keys if isinstance(k, str)})
        if not wanted:
            return {}
        stmt = (
            self._select()
            .where(ListingIssue.listing_id == listing_id, ListingIssue.dedupe_key.in_(wanted))
            .order_by(
                ListingIssue.dedupe_key,
                (ListingIssue.status == OPEN).desc(),
                ListingIssue.created_at.desc(),
                ListingIssue.id.desc(),
            )
            .distinct(ListingIssue.dedupe_key)
            .with_only_columns(ListingIssue.dedupe_key, ListingIssue.last_seen_at)
        )
        return {str(k): at for k, at in (await self.db.execute(stmt)).all()}

    async def close_open(self, issue_id: uuid.UUID, resolution: str) -> bool:
        """The compare-and-set that closes one open row with a system resolution (no user), in
        the status `closed_status` names. False for a closed row or another tenant's id."""
        self._own_session()
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(ListingIssue)
            .where(criterion, ListingIssue.id == issue_id, ListingIssue.status == OPEN)
            .values(
                status=closed_status(resolution),
                resolution=resolution,
                resolved_at=func.now(),
                resolved_by_user_id=None,
            )
        ).returning(ListingIssue.id)
        return len((await self._run(stmt)).all()) == 1

    async def set_open_message(self, issue_id: uuid.UUID, message: str) -> bool:
        """V2 week 2 T43: a new text on one open row, and nothing else: it is no new occurrence, so
        `last_seen_at` (what the close rules compare with) stays. False for a closed row or
        another tenant's id."""
        self._own_session()
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(ListingIssue)
            .where(criterion, ListingIssue.id == issue_id, ListingIssue.status == OPEN)
            .values(message=message)
        ).returning(ListingIssue.id)
        return len((await self._run(stmt)).all()) == 1

    async def close_auto_fixed(self, issue_id: uuid.UUID, action_taken: str) -> bool:
        """SI4 A10 (CP-D2): the compare-and-set that closes one open row the fix pass fixed,
        `auto_fixed` / `deterministic_fix` with the trail text; the system resolves it (no user).
        False for a closed row or another tenant's id (0 rows)."""
        self._own_session()
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(ListingIssue)
            .where(criterion, ListingIssue.id == issue_id, ListingIssue.status == OPEN)
            .values(
                status="auto_fixed",
                resolution="deterministic_fix",
                action_taken=action_taken,
                resolved_at=func.now(),
                resolved_by_user_id=None,
            )
        ).returning(ListingIssue.id)
        return len((await self._run(stmt)).all()) == 1

    async def page(
        self,
        filters: IssueFilter,
        *,
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
    ) -> tuple[builtins.list[ListingIssue], bool]:
        if isinstance(limit, bool) or not 1 <= limit <= PAGE_LIMIT_MAX:
            raise ValueError(f"limit must be in 1..{PAGE_LIMIT_MAX}")
        stmt = self._select().where(ListingIssue.status == filters.status)
        stmt = stmt.where(issue_in_inbox())
        if filters.listing_id is not None:
            stmt = stmt.where(ListingIssue.listing_id == filters.listing_id)
        if filters.source is not None:
            stmt = stmt.where(ListingIssue.source == filters.source)
        if filters.error_code is not None:
            stmt = stmt.where(ListingIssue.error_code == filters.error_code)
        if filters.marketplace is not None:
            stmt = stmt.where(ListingIssue.marketplace == filters.marketplace)
        if after is not None:
            at, row_id = after
            bound = tuple_(
                literal(at, ListingIssue.created_at.type), literal(row_id, ListingIssue.id.type)
            )
            stmt = stmt.where(tuple_(ListingIssue.created_at, ListingIssue.id) < bound)
        stmt = stmt.order_by(ListingIssue.created_at.desc(), ListingIssue.id.desc())
        rows = builtins.list((await self.db.execute(stmt.limit(limit + 1))).scalars())
        return rows[:limit], len(rows) > limit

    async def open_ids_for_listings(
        self, listing_ids: Sequence[uuid.UUID]
    ) -> builtins.list[uuid.UUID]:
        """The open rows of these listings, in id order (product delete: the audit names them;
        they stay open with their archived listing and leave the inbox)."""
        if not listing_ids:
            return []
        stmt = (
            self._select()
            .where(ListingIssue.listing_id.in_(list(listing_ids)), ListingIssue.status == OPEN)
            .with_only_columns(ListingIssue.id)
            .order_by(ListingIssue.id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def get(self, issue_id: uuid.UUID) -> ListingIssue | None:
        """SI13: one row of this tenant (the diagnosis job's sample), unlocked."""
        stmt = self._select().where(ListingIssue.id == issue_id)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def lock(self, issue_id: uuid.UUID) -> ListingIssue | None:
        stmt = (
            self._select()
            .where(ListingIssue.id == issue_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def dismiss(self, issue_id: uuid.UUID, user_id: uuid.UUID) -> ListingIssue | None:
        """The compare-and-set: only an open warning matches; None otherwise."""
        self._own_session()
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(ListingIssue)
            .where(
                criterion,
                ListingIssue.id == issue_id,
                ListingIssue.status == OPEN,
                ListingIssue.severity == "warning",
            )
            .values(
                status="dismissed",
                resolution="accepted_warning",
                resolved_at=func.now(),
                resolved_by_user_id=user_id,
            )
        ).returning(ListingIssue)
        found: ListingIssue | None = (await self._run(stmt)).scalar_one_or_none()
        return found

    async def alerts_page(
        self,
        *,
        listing_id: uuid.UUID | None,
        open_only: bool,
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
        sources: Collection[str] = ACKABLE_SOURCES,
    ) -> tuple[builtins.list[ListingIssue], bool]:
        """v2-4 (V2-W2 design 5.5): the monitoring alerts, newest first by `(created_at, id)`
        (keyset below `after`): rows of an `ACKABLE_SOURCES` source (the monitor's own, and the
        adapters' new-marketplace-error rows), never a dry run's row (`PREVIEW_KEY_LIKE`: a
        pre-check finding, not a live alert, and never acknowledgeable), optionally one
        listing's, optionally open only, optionally only of some of those `sources`.
        At most `limit` rows, and whether more follow."""
        if not 1 <= limit <= PAGE_LIMIT_MAX:
            raise ValueError("limit out of range")
        stmt = self._select().where(
            ListingIssue.source.in_(sorted(ACKABLE_SOURCES.intersection(sources))),
            not_(ListingIssue.dedupe_key.like(PREVIEW_KEY_LIKE)),
            issue_in_inbox(),
        )
        if listing_id is not None:
            stmt = stmt.where(ListingIssue.listing_id == listing_id)
        if open_only:
            stmt = stmt.where(ListingIssue.status == OPEN)
        if after is not None:
            at, last = after
            bound = tuple_(
                literal(at, ListingIssue.created_at.type), literal(last, ListingIssue.id.type)
            )
            stmt = stmt.where(tuple_(ListingIssue.created_at, ListingIssue.id) < bound)
        stmt = stmt.order_by(ListingIssue.created_at.desc(), ListingIssue.id.desc()).limit(
            limit + 1
        )
        rows = builtins.list((await self.db.execute(stmt)).scalars())
        return rows[:limit], len(rows) > limit

    async def open_alerts_of(self, listing_ids: Sequence[uuid.UUID]) -> builtins.list[ListingIssue]:
        """V2 week 2 T48: every open alert (the rule of `alerts_page`) of the listings, in one
        query."""
        ids = sorted(set(listing_ids))
        if not ids:
            return []
        stmt = (
            self._select()
            .where(
                ListingIssue.listing_id.in_(ids),
                ListingIssue.status == OPEN,
                ListingIssue.source.in_(sorted(ACKABLE_SOURCES)),
                not_(ListingIssue.dedupe_key.like(PREVIEW_KEY_LIKE)),
                issue_in_inbox(),
            )
            .order_by(ListingIssue.created_at, ListingIssue.id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def newest_of_codes(
        self, listing_ids: Sequence[uuid.UUID], source: str, codes: Sequence[str]
    ) -> builtins.list[ListingIssue]:
        """V2 week 2 T48: the newest row (any status) of each key of the listings' rows of
        `source` with one of `codes`, in one query."""
        ids = sorted(set(listing_ids))
        if not ids:
            return []
        t = ListingIssue
        stmt = (
            self._select()
            .where(t.listing_id.in_(ids), t.source == source, t.error_code.in_(sorted(codes)))
            .order_by(t.listing_id, t.dedupe_key, t.created_at.desc(), t.id.desc())
            .distinct(t.listing_id, t.dedupe_key)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def acknowledge(self, issue_id: uuid.UUID, user_id: uuid.UUID) -> ListingIssue | None:
        """0047 (v2-4): mark an open alert of an `ACKABLE_SOURCES` source as seen by `user_id`,
        once per raise: a `RERAISABLE_SOURCE` row raised again after its acknowledgement
        (`last_seen_at > acknowledged_at`, the derived `reraised`) may be acknowledged again,
        which moves the who and when to this call. The status stays `open` (an acknowledged alert
        still dedupes and can be resolved).
        A second call, a closed row, another source or a dry run's row (`PREVIEW_KEY_LIKE`: a
        pre-check finding, not a live alert) changes nothing and returns the row as it is; None
        for an unknown id or another tenant's. `ck_listing_issues_acknowledged` and the
        membership FK are the backstops. The FK admits a deactivated member (memberships are
        never deleted), so the caller (the PR-3 route) checks that `user_id` is active."""
        self._own_session()
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(ListingIssue)
            .where(
                criterion,
                ListingIssue.id == issue_id,
                ListingIssue.status == OPEN,
                or_(
                    ListingIssue.acknowledged_at.is_(None),
                    and_(
                        ListingIssue.source == RERAISABLE_SOURCE,
                        ListingIssue.last_seen_at > ListingIssue.acknowledged_at,
                    ),
                ),
                ListingIssue.source.in_(sorted(ACKABLE_SOURCES)),
                not_(ListingIssue.dedupe_key.like(PREVIEW_KEY_LIKE)),
            )
            .values(acknowledged_at=func.now(), acknowledged_by_user_id=user_id)
        ).returning(ListingIssue)
        found: ListingIssue | None = (await self._run(stmt)).scalar_one_or_none()
        if found is not None:
            return found
        current = self._select().where(ListingIssue.id == issue_id)
        return (
            await self.db.execute(current, execution_options={"populate_existing": True})
        ).scalar_one_or_none()
