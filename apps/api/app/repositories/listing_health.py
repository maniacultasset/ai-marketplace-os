"""The V2 listing-health repositories (migration 0042; Week 1 plan TL:108), thin on purpose: only
the calls v2-0 needs or its tests use. Later steps add their own (v2-1 snapshots, v2-3 scans and
issues, v2-5 fixes).

- `ListingSnapshotRepository`: `add`, `get`; v2-1 adds `latest_for_skus` (the newest row per SKU,
  one `DISTINCT ON` query) and `add_many` (one multi-row INSERT). Snapshots are append-only by
  grant.
- `HealthScanRepository`: `add_finished`, the scan row's one write (an INSERT ... ON CONFLICT (id)
  DO NOTHING, so a replayed job writes nothing new), and `get`.
- `HealthCheckResultRepository.add_many`, `HealthIssueRepository.add_many`.
- `OptimizationVersionRepository.get`.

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

from sqlalchemy import insert, null
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.models.listing_health import (
    HealthCheckResult,
    HealthIssue,
    HealthScan,
    ListingSnapshot,
    OptimizationVersion,
)
from app.repositories.base import TenantScopedRepository

__all__ = [
    "SCAN_REASONS",
    "SCAN_STATUSES",
    "HealthCheckResultRepository",
    "HealthIssueRepository",
    "HealthScanRepository",
    "LatestSnapshot",
    "ListingSnapshotRepository",
    "OptimizationVersionRepository",
]

# the `ck_health_scans_reason` and `ck_health_scans_status` values (0042/05)
SCAN_REASONS: Final = frozenset({"creation_gate", "manual", "bulk", "monitor", "fix_verify"})
SCAN_STATUSES: Final = frozenset({"succeeded", "unavailable", "failed"})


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


class ListingSnapshotRepository(TenantScopedRepository[ListingSnapshot]):
    model = ListingSnapshot

    async def get(self, snapshot_id: UUID) -> ListingSnapshot | None:
        return await self.get_by_id(_uuid("snapshot_id", snapshot_id))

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
        `created_at`) in one INSERT, for this unit of work's tenant. A None `changes` is SQL
        NULL, never the JSON `null` the `ck_listing_snapshots_changes` CHECK refuses."""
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
            if one.get("changes") is None:
                one["changes"] = null()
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
        `report`, `input_digest`, `cost_usd`, `previous_scan_id`). A second call with the same id
        writes nothing and returns the id again (a replayed job)."""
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

    async def update_one(self, id: UUID, /, **values: object) -> None:
        _append_only("health_scans")


class HealthCheckResultRepository(TenantScopedRepository[HealthCheckResult]):
    model = HealthCheckResult

    async def add_many(self, rows: Sequence[HealthCheckResult]) -> builtins.list[HealthCheckResult]:
        """Insert a scan's check results (in the scan row's transaction)."""
        return [await self.add(row) for row in rows]

    async def update_one(self, id: UUID, /, **values: object) -> None:
        _append_only("health_check_results")


class HealthIssueRepository(TenantScopedRepository[HealthIssue]):
    model = HealthIssue

    async def add_many(self, rows: Sequence[HealthIssue]) -> builtins.list[HealthIssue]:
        """Insert a scan's issues (`approval_required` stays its default, true)."""
        return [await self.add(row) for row in rows]


class OptimizationVersionRepository(TenantScopedRepository[OptimizationVersion]):
    model = OptimizationVersion

    async def get(self, fix_id: UUID) -> OptimizationVersion | None:
        return await self.get_by_id(_uuid("fix_id", fix_id))
