"""The `health_scan` job hooks (v2-3 T13; AC4; append-only scans, Week 1 realign 2026-12-04).

A scan has no row until its job ends; every path of the body writes exactly one row through its
`persist`. A job that ends another way (reaped, cancelled, timed out, a body crash) left none, so
`on_scan_terminal` writes the terminal `failed` row then: `record_failed`, in a savepoint inside
the terminal transaction. When the insert is refused because the target is gone (the version or
snapshot FK), the savepoint rolls back, `health_scan.no_row` is logged (ids only) and the job's own
`failed` status and `error_code` are the record (`get_view` shows them). A row already there is
left alone (the insert is ON CONFLICT DO NOTHING). Nothing here ever updates a scan row.

A staff requeue is refused: a scan is asked for again through the API.
"""

from __future__ import annotations

from typing import Any, Final
from uuid import UUID

from sqlalchemy.exc import IntegrityError

from app.core.logging import get_logger
from app.db.models.ops import JobRun
from app.repositories.listing_health import SCAN_ENTITY, SCAN_REASONS
from app.repositories.uow import repositories_on
from app.workers.registry import Outcome

__all__ = ["on_scan_requeue", "on_scan_terminal", "record_failed"]

log = get_logger(__name__)

FAILED: Final = "failed"
ENDED_WITHOUT_ROW: Final = frozenset({"failed", "cancelled", "dead_letter"})


def _target(job: JobRun) -> tuple[UUID | None, UUID | None, UUID | None, str] | None:
    """(listing, version, snapshot, reason) from the job, or None when its payload is not a scan
    payload (a caller bug the body already failed on)."""
    payload = job.payload_json if isinstance(job.payload_json, dict) else {}
    try:
        version = payload.get("listing_version_id")
        snapshot = payload.get("snapshot_id")
        version_id = None if version is None else UUID(str(version))
        snapshot_id = None if snapshot is None else UUID(str(snapshot))
    except ValueError:
        return None
    reason = payload.get("reason")
    if (version_id is None) == (snapshot_id is None) or reason not in SCAN_REASONS:
        return None
    if version_id is not None and job.listing_id is None:
        return None
    listing_id = job.listing_id if version_id is not None else None
    return listing_id, version_id, snapshot_id, str(reason)


async def record_failed(session: Any, job: JobRun) -> bool:
    """Insert the terminal `failed` row of `job`'s scan; False when no row could be written (the
    target is gone, or the payload names none)."""
    target = _target(job)
    if target is None or job.entity_type != SCAN_ENTITY:
        log.info("health_scan.no_row", job_run_id=str(job.id), cause="payload")
        return False
    listing_id, version_id, snapshot_id, reason = target
    scans = repositories_on(session, job.tenant_id).health_scans
    try:
        async with session.begin_nested():
            await scans.add_finished(
                job.entity_id,
                reason=reason,
                status=FAILED,
                listing_id=listing_id,
                listing_version_id=version_id,
                snapshot_id=snapshot_id,
                job_run_id=job.id,
            )
    except IntegrityError:
        log.info(
            "health_scan.no_row",
            job_run_id=str(job.id),
            scan_id=str(job.entity_id),
            cause="target_gone",
        )
        return False
    return True


async def on_scan_terminal(session: Any, job: JobRun, outcome: Outcome | None) -> None:
    """A scan job that ended without its row gets the `failed` row (module docstring)."""
    del outcome
    if job.entity_type != SCAN_ENTITY or job.status not in ENDED_WITHOUT_ROW:
        return
    scans = repositories_on(session, job.tenant_id).health_scans
    if await scans.get(job.entity_id) is not None:
        return
    await record_failed(session, job)


async def on_scan_requeue(session: Any, old: JobRun, new: JobRun) -> None:
    from app.repositories.jobs import NotEligibleError

    del session, new
    log.info("health_scan.requeue_refused", job_run_id=str(old.id))
    raise NotEligibleError("a scan is asked for again through the API")
