"""Ask for scans (v2-3 T19; AC7; D8, D10, D25, CD5; append-only, Week 1 realign 2026-12-04).

`request_scans(uow, targets, *, user_id, reservation, tenant_cap)` runs inside the request's one
transaction (the idempotent handler's) and returns one summary per target, in request order:

- more than `MAX_SCAN_TARGETS` targets -> 422 `BATCH_TOO_LARGE`, before any read;
- every target is resolved first, tenant-scoped (any miss -> 404 `NOT_FOUND`, nothing written):
  a snapshot as itself; a Kuinn listing as what a fix of it is built on (`live_is_base`): its
  latest snapshot while the live copy is the current one (or it has no version yet, or it was
  brought in from the marketplace), else its current version, so a listing edited after publishing
  or never accepted can be scanned and fixed again (neither a snapshot nor a version -> 404);
- abuse controls, before any write (D25): the tenant's quota lock, then (a) the tenant's scan
  spend today plus one reservation past its scan cap -> 429 `BUDGET_EXCEEDED`; then each
  target's lock (sorted, one order) and its live scan (a live scan's id is returned, no new job);
  then (b) the tenant's live scan jobs plus the new ones past `MAX_SCAN_TARGETS` -> 429
  `BUDGET_EXCEEDED`;
- one `health_scan` job per new target on the `scan` queue (its `entity_id` the pre-drawn scan
  id; `listing_id` only for a draft); no scan row is written here (the job writes it when it
  ends). Reason `manual` for one target, `bulk` for more.
- v2-4 system entry (V2-W2 design 6.4): `system_reason="monitor"` with no user (`user_id` None, the
  job's `created_by` NULL) is the monitoring pass's re-score of stored snapshots; the same
  budget and backlog checks apply.

`refresh_target(uow, listing_id)` (W1 audit P0-3, the staff "refresh snapshot"): the one target
that makes the scan job read the live listing first (`app.workers.scan_refresh`): the listing's
latest snapshot, when the listing is `refreshable` (published, or blocked because the marketplace
removed it; not paused, not archived). A missing or foreign listing is 404; a listing that is not
refreshable, or has no stored snapshot to read again (no SKU on an account yet), is 409
`INVALID_STATUS_TRANSITION`. `refreshable` is the one rule both this check and the worker's
`plan_refresh` apply.

The caller passes the reservation and the tenant cap, so this module imports nothing from
`app.workers` (`.importlinter` `listing-health-pure`); the procrastinate lock `scan:<tenant>`
comes from the enqueue's default `lock_for`.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final, Literal

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

from app.core.errors import ConflictError, InputError, NotFoundError
from app.repositories.jobs import EnqueueSpec
from app.repositories.listing_health import SCAN_ENTITY
from app.services.budget import BudgetExceededError, seconds_to_utc_midnight
from app.services.listing_health.adopt import is_adopted

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "MAX_SCAN_TARGETS",
    "ScanTargetIn",
    "live_is_base",
    "refresh_target",
    "refreshable",
    "request_scans",
]

MAX_SCAN_TARGETS: Final = 200
PUBLISHED: Final = "published"
# what the status sync writes when a live listing is no longer found (`status_sync.sync_decision`);
# the state is what tells it from the other blocks with this reason (inactive, never confirmed)
REMOVED: Final = ("blocked", "marketplace_action_required", "removed")
QUOTA_LOCK: Final = "health_scan_quota:"
TARGET_LOCK: Final = "health_scan:"
MAX_REJECTED_FIXES: Final = 10  # rejected fixes in a row `live_is_base` follows


@dataclass(frozen=True, slots=True)
class ScanTargetIn:
    """One requested target: exactly one id (the API model checks it)."""

    listing_id: uuid.UUID | None = None
    snapshot_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class _Resolved:
    index: int
    lock_key: uuid.UUID  # the listing (a draft) or the snapshot (CD5)
    listing_id: uuid.UUID | None  # a draft's listing; None for a snapshot
    version_id: uuid.UUID | None
    snapshot_id: uuid.UUID | None


async def live_is_base(uow: TenantUnitOfWork, listing: Any) -> bool:
    """Whether a fix of `listing` starts from what is live (CD11): its current version is the
    published one, or a rejected fix's version built on it (D23), also through more rejected fixes
    in a row (at most `MAX_REJECTED_FIXES`). A rejected fix of an edit made after publishing is not: starting from the live copy would drop the seller's edit, so its own
    version is scanned and fixed, as for a listing never published. The scan target, the fix
    request (`health_fix_requests._base`) and the fix job (`_base_ok`) read this one rule."""
    if listing.published_version_id is None or listing.current_version_id is None:
        return False
    version_id = listing.current_version_id
    for _ in range(MAX_REJECTED_FIXES):
        if version_id == listing.published_version_id:
            return True
        # an edit, or any other version a fix did not write, has no fix row: the chain ends there
        fix = await uow.optimization_versions.by_after_version(version_id)
        if fix is None or fix.state != "rejected":
            return False
        version_id = fix.before_version_id
    return bool(version_id == listing.published_version_id)


async def _resolve(uow: TenantUnitOfWork, index: int, target: ScanTargetIn) -> _Resolved:
    if target.snapshot_id is not None:
        snapshot = await uow.listing_snapshots.get(target.snapshot_id)
        if snapshot is None:
            raise NotFoundError("snapshot_id")
        return _Resolved(index, snapshot.id, None, None, snapshot.id)
    if target.listing_id is None:
        raise NotFoundError("listing_id")
    listing = await uow.listings.get(target.listing_id)
    if listing is None:
        raise NotFoundError("listing_id")
    latest = await uow.listing_snapshots.latest_for_listing(listing.id)
    if latest is not None and (
        listing.current_version_id is None
        or await live_is_base(uow, listing)
        # an adopted listing's draft lacks the seller facts its PATCH never sends (MRP, price): a
        # draft scan would call them critical, so its live copy stays the one scanned
        or await is_adopted(uow, listing.id)
    ):
        return _Resolved(index, latest.id, None, None, latest.id)
    if listing.current_version_id is None:
        raise NotFoundError("listing_id")
    return _Resolved(index, listing.id, listing.id, listing.current_version_id, None)


def refreshable(listing: Any) -> bool:
    """A listing whose live copy a scan reads again: published, or blocked because the marketplace
    removed it (no status sync reads that one again, so only a scan can say it is still gone, or
    back); not paused, not archived."""
    if listing.paused_at is not None or listing.archived_at is not None:
        return False
    if listing.status == PUBLISHED:
        return True
    return (listing.status, listing.status_reason, listing.marketplace_state) == REMOVED


async def refresh_target(uow: TenantUnitOfWork, listing_id: uuid.UUID) -> ScanTargetIn:
    """The scan target of a staff snapshot refresh (module docstring). Reads only."""
    listing = await uow.listings.get(listing_id)
    if listing is None:
        raise NotFoundError("listing_id")
    if not refreshable(listing):
        raise ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, "listing_not_published")
    latest = await uow.listing_snapshots.latest_for_listing(listing.id)
    if latest is None:
        raise ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, "listing_no_snapshot")
    return ScanTargetIn(snapshot_id=latest.id)


def _summary(
    resolved: _Resolved, scan_id: uuid.UUID, reason: str, status: str, created_at: datetime
) -> dict[str, Any]:
    return {
        "id": str(scan_id),
        "status": status,
        "reason": reason,
        "listing_id": None if resolved.listing_id is None else str(resolved.listing_id),
        "listing_version_id": None if resolved.version_id is None else str(resolved.version_id),
        "snapshot_id": None if resolved.snapshot_id is None else str(resolved.snapshot_id),
        "hard_gates": [],
        "created_at": created_at.isoformat(),
    }


async def request_scans(
    uow: TenantUnitOfWork,
    targets: Sequence[ScanTargetIn],
    *,
    user_id: uuid.UUID | None,
    reservation: Decimal,
    tenant_cap: Decimal,
    now: datetime | None = None,
    system_reason: Literal["monitor"] | None = None,
) -> list[dict[str, Any]]:
    """One scan summary per target (module docstring)."""
    if len(targets) > MAX_SCAN_TARGETS:
        raise InputError(ErrorCode.BATCH_TOO_LARGE, "targets")
    if system_reason is not None and user_id is not None:
        raise ValueError("a monitor re-score is the system's, never a person's")
    at = now or datetime.now(UTC)
    resolved = [await _resolve(uow, n, target) for n, target in enumerate(targets)]
    reason: str = system_reason or ("manual" if len(targets) == 1 else "bulk")
    tenant = uow.job_runs.tenant_id
    # (a) the tenant's scan budget: one reservation, not one per target (D25)
    await uow.job_runs.lock_entity(f"{QUOTA_LOCK}{tenant}")
    spent = await uow.budget.health_scan_spend(at.astimezone(UTC).date())
    if spent + reservation > await uow.budget.scan_cap(tenant_cap):
        raise BudgetExceededError(seconds_to_utc_midnight(at), "scan")
    live: dict[int, uuid.UUID] = {}
    for one in sorted(resolved, key=lambda r: str(r.lock_key)):
        await uow.job_runs.lock_entity(f"{TARGET_LOCK}{one.lock_key}")
        found = await uow.health_scans.live_for_target(
            listing_id=one.listing_id, snapshot_id=one.snapshot_id
        )
        if found is not None:
            live[one.index] = found
    # two targets that resolve to one scan (a listing and its own latest snapshot) share one job
    first_of: dict[uuid.UUID, int] = {}
    for one in resolved:
        first_of.setdefault(one.lock_key, one.index)
    fresh = [r for r in resolved if r.index not in live and first_of[r.lock_key] == r.index]
    # (b) the tenant's live scan backlog, new jobs only (a live scan returned is not new)
    if await uow.health_scans.count_live() + len(fresh) > MAX_SCAN_TARGETS:
        raise BudgetExceededError(seconds_to_utc_midnight(at), "tenant")
    out: dict[int, dict[str, Any]] = {}
    for one in resolved:
        first = first_of[one.lock_key]
        if first != one.index:  # filled from its twin below
            continue
        if one.index in live:
            scan_id = live[one.index]
            view = await uow.health_scans.get_view(scan_id)
            status = "queued" if view is None else view.status
            created = at if view is None else view.created_at
            out[one.index] = _summary(
                one, scan_id, view.reason if view is not None else reason, status, created
            )
            continue
        scan_id = uuid.uuid4()
        payload: dict[str, Any] = {"scan_id": str(scan_id), "reason": reason}
        if one.version_id is not None:
            payload["listing_version_id"] = str(one.version_id)
        else:
            payload["snapshot_id"] = str(one.snapshot_id)
        made = await uow.job_runs.enqueue(
            EnqueueSpec(
                kind=JobKind.HEALTH_SCAN,
                entity_type=SCAN_ENTITY,
                entity_id=scan_id,
                created_by=user_id,
                listing_id=one.listing_id,
                payload=payload,
            )
        )
        out[one.index] = _summary(one, scan_id, reason, "queued", made.job.queued_at or at)
    return [out[first_of[r.lock_key]] for r in resolved]
