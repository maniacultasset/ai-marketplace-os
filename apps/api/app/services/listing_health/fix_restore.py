"""A rejected Listing Health fix puts its listing back as it was (revision 0052).

A fix on a `blocked` or `failed` listing moves it to `generating` at request
(`health_fix_requests.request_fix`), and the fix's `request` row records the status and reason it
had then. When the fix job ends without a version (`failed`, `dead_letter` or `cancelled`), the
terminal hook calls `restore_on_fix_end` instead of the V1 `failed/generation_failed` move:

- `prior_state`: the recorded status and reason, only for a `health_fix` job whose fix drafted
  nothing and whose recorded status is `blocked` or `failed` with a reason. Anything else (a
  deferred fix's apply job, a legacy fix with no `request` row) gives None, and the hook keeps
  the V1 move;
- the move `generating -> <prior>` on `fix_not_applied`, the job as actor, and one
  `listing.fix_not_applied` audit row. The approval is not touched: the request cleared it
  (the V1 regenerate move), and only a person approves.

`repair_tenant` is the staff repair (`listings restore-fix-state`) for listings the old hook
already moved to `failed/generation_failed`: the listing's newest generate job is a `health_fix`
job that ended without a version, and its fix recorded a `blocked` or `failed` prior state. A
fix asked for after an earlier failed fix recorded `failed/generation_failed` (the old hook's
state), so the repair walks back through the listing's generate jobs while each is such a fix
whose prior is `generation_failed`, and takes the first other prior (at most `CHAIN_LIMIT`
jobs; any other job in the chain skips the listing). It moves `failed -> <prior>` on
`fix_not_applied` (the newest job as actor) and writes one `staff` audit row. A listing already
put back is no longer `failed/generation_failed`, so a rerun changes nothing.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from typing import Any, Final

from app.core.logging import get_logger
from app.repositories.listings import JobActor
from app.repositories.uow import TenantUnitOfWork

log = get_logger(__name__)

EVENT: Final = "fix_not_applied"
HEALTH_FIX_MODE: Final = "health_fix"
ENDED: Final = frozenset({"failed", "dead_letter", "cancelled"})
RESTORE_STATUSES: Final = frozenset({"blocked", "failed"})
OLD_HOOK_REASON: Final = "generation_failed"
CHAIN_LIMIT: Final = 5


@dataclass(frozen=True, slots=True)
class PriorState:
    status: str
    reason: str


async def prior_state(uow: TenantUnitOfWork, job: Any) -> PriorState | None:
    """The state the fix's listing had before the fix moved it, or None (module docstring)."""
    payload = getattr(job, "payload_json", None) or {}
    if payload.get("mode") != HEALTH_FIX_MODE or job.status not in ENDED:
        return None
    if payload.get("checked_event_id") is not None:
        return None  # an apply job: its listing was moved by the check job, not the request
    try:
        fix_id = uuid.UUID(str(payload.get("fix_id")))
    except ValueError:
        return None
    fix = await uow.optimization_versions.get(fix_id)
    if fix is None or fix.after_version_id is not None:
        return None
    request = await uow.fix_events.request_of(fix_id)
    if request is None or request.job_run_id not in (None, job.id):
        return None
    status, reason = request.prior_status, request.prior_status_reason
    if status not in RESTORE_STATUSES or not reason:
        return None
    return PriorState(status=status, reason=reason)


async def _audit(
    uow: TenantUnitOfWork,
    listing: Any,
    job: Any,
    from_status: str,
    *,
    staff_email: str | None = None,
) -> None:
    await uow.audit.write(
        tenant_id=listing.tenant_id,
        actor_type="staff" if staff_email else "system",
        actor_user_id=None,
        actor_email=staff_email,
        action="listing.fix_not_applied",
        entity_type="listing",
        entity_id=listing.id,
        before=json.dumps({"status": from_status}),
        after=json.dumps({"status": listing.status, "status_reason": listing.status_reason}),
        reason="Kuinn's fix was not applied",
        job_id=job.id,
    )


async def restore_on_fix_end(uow: TenantUnitOfWork, listing: Any, job: Any) -> bool:
    """The hook's restore of a `generating` listing; False when it does not apply."""
    prior = await prior_state(uow, job)
    if prior is None:
        return False
    moved = await uow.listings.move(
        listing, to=prior.status, reason=prior.reason, event=EVENT, actor=JobActor(job.id)
    )
    await _audit(uow, moved, job, "generating")
    log.info(
        "health_fix.listing_restored",
        job_run_id=str(job.id),
        job_status=job.status,
        status=prior.status,
        reason=prior.reason,
    )
    return True


@dataclass(slots=True)
class RepairCounts:
    restored: list[uuid.UUID] = field(default_factory=list)
    skipped: int = 0


async def repair_tenant(uow: TenantUnitOfWork, *, staff_email: str, apply: bool) -> RepairCounts:
    """Put back the tenant's listings the old hook failed after a rejected fix. `apply` False:
    count only, write nothing."""
    counts = RepairCounts()
    for listing_id in await uow.listings.generation_failed_ids():
        listing = await uow.listings.get_for_update(listing_id)
        if listing is None or not _still_failed(listing):
            counts.skipped += 1
            continue
        found = await _chain_prior(uow, listing_id)
        if found is None:
            counts.skipped += 1
            continue
        job, prior = found
        counts.restored.append(listing_id)
        if not apply:
            continue
        moved = await uow.listings.move(
            listing, to=prior.status, reason=prior.reason, event=EVENT, actor=JobActor(job.id)
        )
        await _audit(uow, moved, job, "failed", staff_email=staff_email)
        log.info("health_fix.listing_repaired", job_run_id=str(job.id), status=prior.status)
    return counts


async def _chain_prior(
    uow: TenantUnitOfWork, listing_id: uuid.UUID
) -> tuple[Any, PriorState] | None:
    """The newest generate job and the state to put back, walking back through fixes that each
    recorded the old hook's `failed/generation_failed`; None when the chain breaks or runs out."""
    newest: Any = None
    for job_id in await uow.listings.generate_job_ids(listing_id, limit=CHAIN_LIMIT):
        job = await uow.job_runs.get_by_id(job_id)
        prior = await prior_state(uow, job) if job is not None else None
        if prior is None:
            return None
        newest = newest or job
        if prior.reason != OLD_HOOK_REASON:
            return newest, prior
    return None


def _still_failed(listing: Any) -> bool:
    return (
        listing.status == "failed"
        and listing.status_reason == "generation_failed"
        and listing.last_event == "generation_failed"
        and listing.paused_at is None
        and listing.archived_at is None
    )
