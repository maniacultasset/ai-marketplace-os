"""The V2 listing-health repositories (migration 0042; Week 1 plan TL:108), thin on purpose: only
the calls v2-0 needs or its tests use. Later steps add their own (v2-1 snapshots, v2-3 scans and
issues, v2-5 fixes).

- `ListingSnapshotRepository`: `add`, `get`. Snapshots are append-only by grant.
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
from collections.abc import Sequence
from decimal import Decimal
from typing import Any, Final, NoReturn
from uuid import UUID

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


class ListingSnapshotRepository(TenantScopedRepository[ListingSnapshot]):
    model = ListingSnapshot

    async def get(self, snapshot_id: UUID) -> ListingSnapshot | None:
        return await self.get_by_id(_uuid("snapshot_id", snapshot_id))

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
