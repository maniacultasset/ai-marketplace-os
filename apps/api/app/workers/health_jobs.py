"""The v2-0 bodies of the two V2 job kinds (migration 0042; v2-0 CODE-PLAN T19, B2).

- `run_health_scan(ctx)`: a `health_scan` job about a `health_scan` entity, whose `entity_id` is
  the scan id drawn before the job was queued. Payload `{scan_id, listing_version_id | snapshot_id,
  reason}`. In v2-0 no engine runs: the body checks the payload against the job row (a read in
  its own tenant unit of work) and succeeds with a `persist` that inserts the scan row once,
  finished and `unavailable`. The insert runs in the wrapper's fenced terminal transaction
  (`app/workers/wrapper.py`, step 5), so a reaped attempt or a failed terminal write leaves no
  scan row beside a failed job. It never calls the pipeline seam, never reserves budget and never
  updates a scan row (the scans are append-only); v2-3 wires reserve, seam call and store. A draft
  scan takes its listing from the job row (`job_runs.listing_id`, set for a draft scan), so the
  scan's version always belongs to it. A replayed job writes nothing new (the insert is ON
  CONFLICT (id) DO NOTHING) and returns the same outcome.
- `run_monitor_pass(ctx)`: succeeds `unavailable` and writes nothing (v2-4 owns the pass).

A missing or malformed scan id, an id other than the job's entity, both or neither target, an
unknown reason, or a draft scan whose job names no listing fails the job (`INTERNAL_ERROR`, never
retried): it is a caller bug, and a retry would only repeat it.
"""

from __future__ import annotations

from typing import Any, Final
from uuid import UUID

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

from app.core.logging import get_logger
from app.repositories.listing_health import SCAN_REASONS
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.workers.errors import JobFailed, system_report
from app.workers.policy import POLICIES
from app.workers.registry import JobContext, Outcome

log = get_logger(__name__)

SCAN_ENTITY: Final = "health_scan"
UNAVAILABLE: Final = "unavailable"


def _failed(ctx: JobContext, message: str) -> JobFailed:
    return JobFailed(
        system_report(
            ErrorCode.INTERNAL_ERROR,
            message,
            attempt=ctx.attempt,
            max_attempts=POLICIES[JobKind.HEALTH_SCAN].max_attempts,
            request_id=ctx.request_id,
        )
    )


def _uuid(ctx: JobContext, value: Any, what: str) -> UUID:
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        raise _failed(ctx, f"the health scan job has no valid {what}") from None


def _payload(ctx: JobContext) -> tuple[UUID, UUID | None, UUID | None, str]:
    payload = ctx.payload
    if "scan_id" not in payload or payload["scan_id"] is None:
        raise _failed(ctx, "the health scan job has no scan id")
    scan_id = _uuid(ctx, payload["scan_id"], "scan id")
    version, snapshot = payload.get("listing_version_id"), payload.get("snapshot_id")
    if (version is None) == (snapshot is None):
        raise _failed(ctx, "a health scan is of a draft version or of a snapshot, exactly one")
    reason = payload.get("reason")
    if reason not in SCAN_REASONS:
        raise _failed(ctx, "the health scan job has no known reason")
    return (
        scan_id,
        None if version is None else _uuid(ctx, version, "listing version id"),
        None if snapshot is None else _uuid(ctx, snapshot, "snapshot id"),
        str(reason),
    )


async def run_health_scan(ctx: JobContext) -> Outcome:
    scan_id, version, snapshot, reason = _payload(ctx)
    async with tenant_uow(ctx.tenant_id) as uow:
        job = await uow.job_runs.get_by_id(ctx.job_run_id)
        if job is None or job.entity_type != SCAN_ENTITY or job.entity_id != scan_id:
            raise _failed(ctx, "the health scan id is not the job's entity")
        listing_id = None
        if version is not None:
            if job.listing_id is None:
                raise _failed(ctx, "a draft health scan job names no listing")
            listing_id = job.listing_id

    async def persist(terminal: TenantUnitOfWork) -> None:
        await terminal.health_scans.add_finished(
            scan_id,
            reason=reason,
            status=UNAVAILABLE,
            listing_id=listing_id,
            listing_version_id=version,
            snapshot_id=snapshot,
            job_run_id=ctx.job_run_id,
        )

    log.info(
        "health_scan.unavailable",
        scan_id=str(scan_id),
        job_run_id=str(ctx.job_run_id),
        target="draft" if version is not None else "snapshot",
    )
    return Outcome(
        "succeeded",
        {"status": UNAVAILABLE, "scan_id": str(scan_id)},
        zero_reservation=True,
        persist=persist,
    )


async def run_monitor_pass(ctx: JobContext) -> Outcome:
    log.info("monitor_pass.unavailable", job_run_id=str(ctx.job_run_id))
    return Outcome("succeeded", {"status": UNAVAILABLE})
