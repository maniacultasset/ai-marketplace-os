"""The V2 listing-health repositories (migration 0042; Week 1 plan TL:108), thin on purpose: only
the calls v2-0 needs or its tests use. Later steps add their own (v2-1 snapshots, v2-3 scans and
issues, v2-5 fixes).

- `ListingSnapshotRepository`: `add`, `get`; v2-1 adds `latest_for_skus` (the newest row per SKU,
  one `DISTINCT ON` query) and `add_many` (one multi-row INSERT). Snapshots are append-only by
  grant.
- `HealthScanRepository`: `add_finished`, the scan row's one write (an INSERT ... ON CONFLICT (id)
  DO NOTHING, so a replayed job writes nothing new), and `get`.
- `HealthCheckResultRepository.add_many`, `HealthIssueRepository.add_many`.
- `OptimizationVersionRepository.get`; v2-5 (T10) adds the fix writes: `add_proposed`,
  `set_after`, `move`, `set_verify_scan` (each one guarded `UPDATE ... RETURNING id` that answers
  whether it wrote; the `optimization_versions_guard` trigger is the second line), and the reads
  `open_for_listing`, `by_after_version`, `page`. Only this class issues an UPDATE here.

v2-3 (T10) adds the scan service's reads. A scan has no row while it is queued or running (the
row is inserted once, when its job ends), so its live state is read from `job_runs` (kind
`health_scan`):
- `HealthScanRepository.live_for_target` (a draft target matches on the job's `listing_id`, as
  `ux_job_runs_live` does; a snapshot target on the payload's `snapshot_id`), `count_live`,
  `get_view` (the row when written, else its job), `reusable` (a `succeeded` scan of the same
  input digest), `page` (finished scans, newest first; a listing's page includes the scans of
  its snapshots);
- `HealthCheckResultRepository.for_scan`, `HealthIssueRepository.for_scan`;
- `ListingSnapshotRepository.latest_for_listing` / `latest_for_listings`.

`health_scans` and `health_check_results` are append-only (the `listing_health_append_only()`
guard, and app_rw holds no UPDATE or DELETE): their repositories refuse the base `update_one`,
and nothing here issues an UPDATE or DELETE on them.
"""

from __future__ import annotations

import builtins
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, NoReturn
from uuid import UUID

from sqlalchemy import and_, func, insert, null, or_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.integrity import to_conflict
from app.db.models.listing_health import (
    HealthCheckResult,
    HealthIssue,
    HealthScan,
    ListingSnapshot,
    OptimizationVersion,
)
from app.db.models.ops import JobRun
from app.repositories.base import TenantScopedRepository

__all__ = [
    "FIX_STATES",
    "OPEN_FIX_STATES",
    "SCAN_ENTITY",
    "SCAN_REASONS",
    "SCAN_STATUSES",
    "HealthCheckResultRepository",
    "HealthIssueRepository",
    "HealthScanRepository",
    "LatestSnapshot",
    "ListingSnapshotRepository",
    "OptimizationVersionRepository",
    "ScanView",
]

# the `ck_health_scans_reason` and `ck_health_scans_status` values (0042/05)
SCAN_REASONS: Final = frozenset({"creation_gate", "manual", "bulk", "monitor", "fix_verify"})
SCAN_STATUSES: Final = frozenset({"succeeded", "unavailable", "failed"})
# the `job_runs.entity_type` of a scan job (its `entity_id` is the pre-drawn scan id)
SCAN_ENTITY: Final = "health_scan"
SCAN_KIND: Final = "health_scan"
# the `ck_optimization_versions_state` values (0042/09, 0046 phase A1) and the time column each state
# stamps; `validated` (0046) is open, as `uq_optimization_versions_open`. Nothing moves a fix to
# `validated` yet (the fix-safety lane writes the passing validation event first).
FIX_STATES: Final = frozenset(
    {
        "proposed",
        "validated",
        "approved",
        "rejected",
        "published",
        "verified_live",
        "verify_failed",
    }
)
OPEN_FIX_STATES: Final = ("proposed", "validated", "approved", "published")
FIX_STAMPS: Final = {
    "validated": "validated_at",
    "approved": "approved_at",
    "published": "published_at",
    "verified_live": "verified_at",
    "verify_failed": "verified_at",
}
DIGEST_BYTES: Final = 32
NULL_JSONB: Final = ("changes", "field_digests", "normalised_errors")
"""The nullable `listing_snapshots` jsonb columns `add_many` writes as SQL NULL when None."""
LIVE_JOB: Final = ("queued", "running")


def _uuid(name: str, value: object) -> UUID:
    if not isinstance(value, UUID):
        raise ValueError(f"{name} must be a UUID")
    return value


def _append_only(table: str) -> NoReturn:
    raise TypeError(f"{table} is append-only: a row is inserted once and never updated")


@dataclass(frozen=True, slots=True)
class LatestSnapshot:
    """v2-1 T15/T18: the newest `listing_snapshots` row of one SKU, as the write rule (D5) and
    `changes` read it. `price` is the row's B2C price, picked by the caller's `price_of`."""

    id: UUID
    seller_sku: str
    content_digest: bytes
    statuses: tuple[str, ...]
    suppressed: bool
    issue_codes: frozenset[str]
    price: Decimal | None
    fetched_at: datetime
    content: dict[str, Any]
    attributes: dict[str, Any]


class _Jobs(TenantScopedRepository[JobRun]):
    model = JobRun


@dataclass(frozen=True, slots=True)
class ScanView:
    """One scan as the API shows it: its row once written, else its live or ended job."""

    id: UUID
    status: str
    reason: str
    listing_id: UUID | None
    listing_version_id: UUID | None
    snapshot_id: UUID | None
    created_at: datetime
    finished_at: datetime | None
    row: HealthScan | None
    error_code: str | None


def _payload_uuid(payload: Any, key: str) -> UUID | None:
    raw = payload.get(key) if isinstance(payload, dict) else None
    try:
        return None if raw is None else UUID(str(raw))
    except ValueError:
        return None


class ListingSnapshotRepository(TenantScopedRepository[ListingSnapshot]):
    model = ListingSnapshot

    async def get(self, snapshot_id: UUID) -> ListingSnapshot | None:
        return await self.get_by_id(_uuid("snapshot_id", snapshot_id))

    async def latest_before(
        self, account_id: UUID, seller_sku: str, at: datetime
    ) -> ListingSnapshot | None:
        """v2-5 T30: the SKU's newest row fetched before `at` (the read before a fix's publish)."""
        stmt = (
            self._select()
            .where(
                ListingSnapshot.marketplace_account_id == _uuid("account_id", account_id),
                ListingSnapshot.seller_sku == seller_sku,
                ListingSnapshot.fetched_at < at,
            )
            .order_by(ListingSnapshot.fetched_at.desc(), ListingSnapshot.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def latest_for_listing(self, listing_id: UUID) -> ListingSnapshot | None:
        """v2-3 B6: the newest snapshot of one Kuinn listing, or None."""
        found = await self.latest_for_listings([_uuid("listing_id", listing_id)])
        return found.get(listing_id)

    async def latest_for_listings(self, listing_ids: Sequence[UUID]) -> dict[UUID, ListingSnapshot]:
        """v2-3 B6: the newest snapshot of each listing, one `DISTINCT ON (listing_id)` query over
        `ix_listing_snapshots_listing`."""
        wanted = sorted({_uuid("listing_id", i) for i in listing_ids})
        if not wanted:
            return {}
        t = ListingSnapshot
        stmt = (
            self._select()
            .where(t.listing_id.in_(wanted))
            .order_by(t.listing_id, t.fetched_at.desc(), t.id.desc())
            .distinct(t.listing_id)
        )
        rows = (await self.db.execute(stmt)).scalars().all()
        return {row.listing_id: row for row in rows if row.listing_id is not None}

    async def latest_for_skus(
        self,
        account_id: UUID,
        skus: Sequence[str],
        *,
        price_of: Callable[[Any], Decimal | None],
    ) -> dict[str, LatestSnapshot]:
        """v2-1 T18: the newest row of each SKU on the account, in one `DISTINCT ON
        (seller_sku)` query over `ix_listing_snapshots_sku`. `price_of` reads a row's stored
        offers (the service passes `registry.snapshot_price`), so this names no offer field."""
        _uuid("account_id", account_id)
        wanted = sorted({sku for sku in skus if isinstance(sku, str)})
        if not wanted:
            return {}
        t = ListingSnapshot
        stmt = (
            self._select()
            .where(t.marketplace_account_id == account_id, t.seller_sku.in_(wanted))
            .order_by(t.seller_sku, t.fetched_at.desc(), t.id.desc())
            .distinct(t.seller_sku)
        )
        rows = (await self.db.execute(stmt)).scalars().all()
        return {
            row.seller_sku: LatestSnapshot(
                id=row.id,
                seller_sku=row.seller_sku,
                content_digest=bytes(row.content_digest),
                statuses=tuple(row.statuses or ()),
                suppressed=bool(row.suppressed),
                issue_codes=frozenset(
                    str(i["code"])
                    for i in (row.issues or [])
                    if isinstance(i, dict) and i.get("code") is not None
                ),
                price=price_of(row.offers),
                fetched_at=row.fetched_at,
                content=dict(row.content or {}),
                attributes=dict(row.attributes or {}),
            )
            for row in rows
        }

    async def add_many(self, rows: Sequence[dict[str, Any]]) -> int:
        """v2-1 T18: insert snapshot rows (column dicts without `id`, `tenant_id` or
        `created_at`) in one INSERT, for this unit of work's tenant. A None (or absent)
        `changes`, `field_digests` or `normalised_errors` is SQL NULL, never the JSON `null`
        their CHECKs refuse; every row gets the same keys."""
        if not rows:
            return 0
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("snapshot write for another tenant's unit of work")
        columns = {attr.key for attr in ListingSnapshot.__table__.columns}
        refused = {"id", "tenant_id", "created_at"}
        values: list[dict[str, Any]] = []
        for row in rows:
            bad = sorted(key for key in row if key not in columns or key in refused)
            if bad:
                raise ValueError(f"add_many refuses column(s) {bad}")
            one = {**row, "tenant_id": self.tenant_id}
            for nullable in NULL_JSONB:  # SQL NULL, never the JSON `null` their CHECKs refuse
                if one.get(nullable) is None:
                    one[nullable] = null()
            values.append(one)
        await self.db.execute(insert(ListingSnapshot).values(values))
        return len(values)

    async def update_one(self, id: UUID, /, **values: object) -> None:
        _append_only("listing_snapshots")


class HealthScanRepository(TenantScopedRepository[HealthScan]):
    model = HealthScan

    async def add_finished(
        self,
        scan_id: UUID,
        *,
        reason: str,
        status: str,
        listing_id: UUID | None = None,
        listing_version_id: UUID | None = None,
        snapshot_id: UUID | None = None,
        job_run_id: UUID | None = None,
        **summary: Any,
    ) -> UUID:
        """Insert the finished scan `scan_id` (the id pre-drawn into `job_runs.entity_id`), of a
        draft version (with its listing) or of a snapshot, exactly one. `summary` carries the
        report columns of a stored report (`engine_version`, `checks_version`, `model_versions`,
        `score`, `band`, `coverage`, `confidence`, `hard_gates`, `not_measured`, `data_as_of`,
        `report`, `input_digest`, `cost_usd`, `previous_scan_id`, and the 0046 `content_band`,
        `compliance_score`, `compliance_state`, `compliance_coverage`, `category_pack_version`).
        A second call with the same id writes nothing and returns the id again (a replayed
        job)."""
        _uuid("scan_id", scan_id)
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("scan write for another tenant's unit of work")
        if (listing_version_id is None) == (snapshot_id is None):
            raise ValueError("a scan is of a draft version or of a snapshot, exactly one")
        if (listing_version_id is None) != (listing_id is None):
            raise ValueError("a draft scan names its listing; a snapshot scan names none")
        if reason not in SCAN_REASONS:
            raise ValueError(f"unknown scan reason {reason!r}")
        if status not in SCAN_STATUSES:
            raise ValueError(f"unknown scan status {status!r}")
        columns = {attr.key for attr in HealthScan.__table__.columns}
        refused = {"id", "tenant_id", "created_at"} | {"reason", "status", "job_run_id"}
        bad = sorted(key for key in summary if key not in columns or key in refused)
        if bad:
            raise ValueError(f"add_finished refuses column(s) {bad}")
        if "cost_usd" in summary and not isinstance(summary["cost_usd"], Decimal):
            raise ValueError("cost_usd must be a Decimal")
        stmt = (
            pg_insert(HealthScan)
            .values(
                id=scan_id,
                tenant_id=self.tenant_id,
                reason=reason,
                status=status,
                listing_id=listing_id,
                listing_version_id=listing_version_id,
                snapshot_id=snapshot_id,
                job_run_id=job_run_id,
                **summary,
            )
            .on_conflict_do_nothing(index_elements=[HealthScan.id])
        )
        await self.db.execute(stmt)
        return scan_id

    async def get(self, scan_id: UUID) -> HealthScan | None:
        return await self.get_by_id(_uuid("scan_id", scan_id))

    async def scores(self, scan_ids: Sequence[UUID | None]) -> dict[UUID, Any]:
        """Each stored scan's score, one query (v2-5: the fix reads); a missing scan is absent."""
        wanted = sorted({s for s in scan_ids if isinstance(s, UUID)})
        if not wanted:
            return {}
        stmt = (
            self._select()
            .where(HealthScan.id.in_(wanted))
            .with_only_columns(HealthScan.id, HealthScan.score)
        )
        return {row[0]: row[1] for row in (await self.db.execute(stmt)).all()}

    def _jobs(self) -> Any:
        return _Jobs(self.db, self.tenant_id)._select()

    async def live_for_target(
        self, *, listing_id: UUID | None = None, snapshot_id: UUID | None = None
    ) -> UUID | None:
        """The scan id of the live (`queued`/`running`) scan job of one target, or None. A draft
        target is keyed on its listing (so an edit between two requests still finds the live
        scan), a snapshot target on the job payload's `snapshot_id`."""
        if (listing_id is None) == (snapshot_id is None):
            raise ValueError("name exactly one of listing_id and snapshot_id")
        stmt = self._jobs().where(JobRun.kind == SCAN_KIND, JobRun.status.in_(LIVE_JOB))
        if listing_id is not None:
            stmt = stmt.where(JobRun.listing_id == _uuid("listing_id", listing_id))
        else:
            stmt = stmt.where(
                JobRun.listing_id.is_(None),
                JobRun.payload_json["snapshot_id"].astext == str(_uuid("snapshot_id", snapshot_id)),
            )
        stmt = stmt.order_by(JobRun.queued_at, JobRun.id).limit(1)
        job = (await self.db.execute(stmt)).scalar_one_or_none()
        return None if job is None else job.entity_id

    async def live_for_fix(self, fix_id: UUID) -> UUID | None:
        """v2-5 T30: the scan id of a fix's live verify scan job (payload `fix_id`), or None.
        Callers take `lock_entity(f"fix_verify:{fix_id}")` first, in the same transaction."""
        stmt = (
            self._jobs()
            .where(
                JobRun.kind == SCAN_KIND,
                JobRun.status.in_(LIVE_JOB),
                JobRun.payload_json["fix_id"].astext == str(_uuid("fix_id", fix_id)),
            )
            .order_by(JobRun.queued_at, JobRun.id)
            .limit(1)
        )
        job = (await self.db.execute(stmt)).scalar_one_or_none()
        return None if job is None else job.entity_id

    async def count_live(self) -> int:
        """This tenant's live scan jobs (kind `health_scan`, `queued` or `running`), whatever
        their entity, so verify scans count too: they share the one-slot `scan` queue."""
        stmt = (
            self._jobs()
            .where(JobRun.kind == SCAN_KIND, JobRun.status.in_(LIVE_JOB))
            .with_only_columns(func.count())
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def _job(self, *, job_id: UUID | None = None, scan_id: UUID | None = None) -> Any:
        stmt = self._jobs()
        if job_id is not None:
            stmt = stmt.where(JobRun.id == job_id)
        else:
            stmt = stmt.where(JobRun.entity_type == SCAN_ENTITY, JobRun.entity_id == scan_id)
        stmt = stmt.order_by(JobRun.queued_at.desc(), JobRun.id.desc()).limit(1)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_view(self, scan_id: UUID) -> ScanView | None:
        """The scan as the API shows it: the row once written (its job's `queued_at` as
        `created_at` while the job is kept), else the job whose entity is the scan (`queued`,
        `running`, or `failed` when it ended without a row); None when neither exists.

        The worker writes the row and ends the job in one transaction, but this read is two
        statements, each on its own READ COMMITTED snapshot: a row read just before that commit
        and a job read just after it would show a finished scan as `failed` with no error code.
        So an ended job read after a missing row reads the row once more."""
        _uuid("scan_id", scan_id)
        row = await self.get(scan_id)
        if row is None:
            job = await self._job(scan_id=scan_id)
            if job is None:
                return None
            if job.status in LIVE_JOB:
                return self._job_view(scan_id, job)
            row = await self.get(scan_id)
            if row is None:
                return self._job_view(scan_id, job)
        job = None if row.job_run_id is None else await self._job(job_id=row.job_run_id)
        return ScanView(
            id=row.id,
            status=row.status,
            reason=row.reason,
            listing_id=row.listing_id,
            listing_version_id=row.listing_version_id,
            snapshot_id=row.snapshot_id,
            created_at=row.created_at if job is None else job.queued_at,
            finished_at=row.created_at,
            row=row,
            error_code=None if job is None or row.status != "failed" else job.error_code,
        )

    @staticmethod
    def _job_view(scan_id: UUID, job: Any) -> ScanView:
        """A scan with no row: its live job, or `failed` once the job ended without one."""
        payload = job.payload_json
        reason = payload.get("reason") if isinstance(payload, dict) else None
        version = _payload_uuid(payload, "listing_version_id")
        return ScanView(
            id=scan_id,
            status=job.status if job.status in LIVE_JOB else "failed",
            reason=reason if reason in SCAN_REASONS else "manual",
            listing_id=job.listing_id if version is not None else None,
            listing_version_id=version,
            snapshot_id=_payload_uuid(payload, "snapshot_id"),
            created_at=job.queued_at,
            finished_at=None if job.status in LIVE_JOB else job.finished_at,
            row=None,
            error_code=None if job.status in LIVE_JOB else job.error_code,
        )

    async def queued_at(self, job_ids: Sequence[UUID]) -> dict[UUID, datetime]:
        """When each scan job was queued (the scan's `created_at` in the API), one query; a job
        removed by retention is simply absent."""
        wanted = sorted({j for j in job_ids if isinstance(j, UUID)})
        if not wanted:
            return {}
        stmt = (
            self._jobs().where(JobRun.id.in_(wanted)).with_only_columns(JobRun.id, JobRun.queued_at)
        )
        return {row[0]: row[1] for row in (await self.db.execute(stmt)).all()}

    async def reusable(
        self, input_digest: bytes, checks_version: int, since: datetime
    ) -> HealthScan | None:
        """The newest `succeeded` scan of the same input digest and definitions since `since`."""
        stmt = (
            self._select()
            .where(
                HealthScan.input_digest == input_digest,
                HealthScan.checks_version == checks_version,
                HealthScan.status == "succeeded",
                HealthScan.created_at >= since,
            )
            .order_by(HealthScan.created_at.desc(), HealthScan.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def page(
        self,
        *,
        listing_id: UUID | None = None,
        snapshot_id: UUID | None = None,
        after: tuple[datetime, UUID] | None = None,
        limit: int = 50,
    ) -> tuple[builtins.list[HealthScan], bool]:
        """Finished scans, newest first, keyset `(created_at, id)`; `(rows, has_more)`. A listing's
        page also holds the scans of its snapshots. A live scan is not history."""
        stmt = self._select()
        if listing_id is not None:
            snapshots = (
                ListingSnapshotRepository(self.db, self.tenant_id)
                ._select()
                .where(ListingSnapshot.listing_id == _uuid("listing_id", listing_id))
                .with_only_columns(ListingSnapshot.id)
            )
            stmt = stmt.where(
                or_(HealthScan.listing_id == listing_id, HealthScan.snapshot_id.in_(snapshots))
            )
        if snapshot_id is not None:
            stmt = stmt.where(HealthScan.snapshot_id == _uuid("snapshot_id", snapshot_id))
        if after is not None:
            at, last = after
            stmt = stmt.where(
                or_(
                    HealthScan.created_at < at,
                    and_(HealthScan.created_at == at, HealthScan.id < last),
                )
            )
        stmt = stmt.order_by(HealthScan.created_at.desc(), HealthScan.id.desc()).limit(limit + 1)
        rows = builtins.list((await self.db.execute(stmt)).scalars())
        return rows[:limit], len(rows) > limit

    async def update_one(self, id: UUID, /, **values: object) -> None:
        _append_only("health_scans")


class HealthCheckResultRepository(TenantScopedRepository[HealthCheckResult]):
    model = HealthCheckResult

    async def add_many(self, rows: Sequence[HealthCheckResult]) -> builtins.list[HealthCheckResult]:
        """Insert a scan's check results (in the scan row's transaction)."""
        return [await self.add(row) for row in rows]

    async def for_scan(self, scan_id: UUID) -> builtins.list[HealthCheckResult]:
        stmt = (
            self._select()
            .where(HealthCheckResult.scan_id == _uuid("scan_id", scan_id))
            .order_by(HealthCheckResult.check_id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def update_one(self, id: UUID, /, **values: object) -> None:
        _append_only("health_check_results")


class HealthIssueRepository(TenantScopedRepository[HealthIssue]):
    model = HealthIssue

    async def add_many(self, rows: Sequence[HealthIssue]) -> builtins.list[HealthIssue]:
        """Insert a scan's issues (`approval_required` stays its default, true)."""
        return [await self.add(row) for row in rows]

    async def for_scan(self, scan_id: UUID) -> builtins.list[HealthIssue]:
        stmt = (
            self._select()
            .where(HealthIssue.scan_id == _uuid("scan_id", scan_id))
            .order_by(HealthIssue.issue_key)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())


class OptimizationVersionRepository(TenantScopedRepository[OptimizationVersion]):
    model = OptimizationVersion

    async def get(self, fix_id: UUID) -> OptimizationVersion | None:
        return await self.get_by_id(_uuid("fix_id", fix_id))

    async def add_proposed(
        self,
        listing_id: UUID,
        before_version_id: UUID,
        before_digest: bytes,
        before_scan_id: UUID,
    ) -> UUID:
        """A new `proposed` fix; a second open fix of the listing is 409 `LISTING_BUSY`
        (`uq_optimization_versions_open`)."""
        if not isinstance(before_digest, bytes) or len(before_digest) != DIGEST_BYTES:
            raise ValueError("before_digest must be 32 bytes")
        row = OptimizationVersion(
            listing_id=_uuid("listing_id", listing_id),
            before_version_id=_uuid("before_version_id", before_version_id),
            before_digest=before_digest,
            before_scan_id=_uuid("before_scan_id", before_scan_id),
        )
        return (await self.add(row)).id

    async def _write(self, fix_id: UUID, where: Sequence[Any], values: dict[str, Any]) -> bool:
        stmt = self._scoped_write(
            update(OptimizationVersion)
            .where(
                OptimizationVersion.id == _uuid("fix_id", fix_id),
                self._tenant_criterion(include_platform=False),
                *where,
            )
            .values(**values)
            .returning(OptimizationVersion.id)
        )
        try:
            result = await self.db.execute(stmt)
        except IntegrityError as exc:
            raise to_conflict(exc) from exc
        return result.first() is not None

    async def set_after(
        self,
        fix_id: UUID,
        after_version_id: UUID,
        after_digest: bytes,
        after_scan_id: UUID | None,
    ) -> bool:
        """Link the drafted version, once: only a `proposed` fix with no after-version."""
        if not isinstance(after_digest, bytes) or len(after_digest) != DIGEST_BYTES:
            raise ValueError("after_digest must be 32 bytes")
        return await self._write(
            fix_id,
            [
                OptimizationVersion.state == "proposed",
                OptimizationVersion.after_version_id.is_(None),
            ],
            {
                "after_version_id": _uuid("after_version_id", after_version_id),
                "after_digest": after_digest,
                "after_scan_id": (
                    None if after_scan_id is None else _uuid("after_scan_id", after_scan_id)
                ),
            },
        )

    async def move(
        self, fix_id: UUID, *, from_states: Sequence[str], to: str, at: datetime
    ) -> bool:
        """`from_states -> to`, stamping `to`'s time column; False when the fix is in no state of
        `from_states` (nothing written)."""
        if to not in FIX_STATES or not from_states or set(from_states) - FIX_STATES:
            raise ValueError("unknown fix state")
        values: dict[str, Any] = {"state": to}
        stamp = FIX_STAMPS.get(to)
        if stamp is not None:
            values[stamp] = at
        return await self._write(
            fix_id, [OptimizationVersion.state.in_(builtins.list(from_states))], values
        )

    async def set_verify_scan(self, fix_id: UUID, scan_id: UUID) -> bool:
        """Name the verify scan of a `published` fix."""
        return await self._write(
            fix_id,
            [OptimizationVersion.state == "published"],
            {"verify_scan_id": _uuid("scan_id", scan_id)},
        )

    async def open_for_listing(
        self, listing_id: UUID, *, for_update: bool = False
    ) -> OptimizationVersion | None:
        """The listing's open fix (`proposed`, `validated`, `approved` or `published`), if any."""
        stmt = self._select().where(
            OptimizationVersion.listing_id == _uuid("listing_id", listing_id),
            OptimizationVersion.state.in_(OPEN_FIX_STATES),
        )
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def by_after_version(self, version_id: UUID) -> OptimizationVersion | None:
        """The fix whose drafted version this is (newest first; a version is one fix's)."""
        stmt = (
            self._select()
            .where(OptimizationVersion.after_version_id == _uuid("version_id", version_id))
            .order_by(OptimizationVersion.proposed_at.desc(), OptimizationVersion.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def page(
        self,
        *,
        listing_id: UUID | None = None,
        state: str | None = None,
        after: tuple[datetime, UUID] | None = None,
        limit: int = 50,
    ) -> tuple[builtins.list[OptimizationVersion], bool]:
        """Fixes, newest first, keyset `(proposed_at, id)`; `(rows, has_more)`."""
        stmt = self._select()
        if listing_id is not None:
            stmt = stmt.where(OptimizationVersion.listing_id == _uuid("listing_id", listing_id))
        if state is not None:
            if state not in FIX_STATES:
                raise ValueError("unknown fix state")
            stmt = stmt.where(OptimizationVersion.state == state)
        if after is not None:
            at, last = after
            stmt = stmt.where(
                or_(
                    OptimizationVersion.proposed_at < at,
                    and_(OptimizationVersion.proposed_at == at, OptimizationVersion.id < last),
                )
            )
        stmt = stmt.order_by(
            OptimizationVersion.proposed_at.desc(), OptimizationVersion.id.desc()
        ).limit(limit + 1)
        rows = builtins.list((await self.db.execute(stmt)).scalars())
        return rows[:limit], len(rows) > limit
