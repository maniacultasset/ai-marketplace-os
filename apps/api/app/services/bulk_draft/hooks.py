"""The bulk draft row's end (Week 1 item 5; DOC:302-305): a step of the `listing_generate`
terminal hook (`app.services.generation_hooks`).

`on_row_terminal(session, job)` runs in the job's terminal transaction, after the listing move:

- a job with no `batch_id` (every V1 generation, a fix, a regenerate) returns at once, so V1 paths
  do exactly what they did;
- otherwise the `drafting` row of the job's batch sent as this job (`ix_batch_items_job`,
  locked) ends as `rows.settle` says, fenced on the row's job: drafted, skipped (cancelled, or
  superseded when a newer generation owns the listing), back to `queued` with a backoff (a
  temporary failure with tries left) or `failed` with its reason (dead-lettered). The job's
  `agent_runs` cost is added to the row. A batch made before this code has no rows: nothing
  happens.

It runs in a SAVEPOINT and never raises: a failure is logged and leaves the row `drafting`, for
`ledger.reconcile` to settle (the next driver run, "retry failed only", or the batch read once
nothing of the batch is live); the terminal write is never undone.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from app.core.logging import get_logger
from app.db.models.ops import JobRun
from app.repositories.batch_items import BatchItemRepository
from app.repositories.listings import ListingRepository
from app.services.bulk_draft import rows

log = get_logger(__name__)


async def settle_row(session: Any, job: JobRun, item: Any, now: datetime) -> str | None:
    """End `item` (a locked `drafting` row sent as `job`) from the job's final state; the state
    written, or None when the job is not terminal yet or the fence lost."""
    newest = True
    if job.status in rows.FAILED_JOB_STATES and job.listing_id is not None:
        found = await ListingRepository(session, job.tenant_id).latest_generate_job_id(
            job.listing_id
        )
        newest = found is None or found == job.id
    report = job.error_report_json if isinstance(job.error_report_json, dict) else {}
    flag = report.get("retryable")
    settled = rows.settle(
        job.status,
        job.error_code,
        item.attempts,
        newest=newest,
        now=now,
        report_retryable=flag if isinstance(flag, bool) else None,
    )
    if settled is None:
        return None
    items = BatchItemRepository(session, job.tenant_id)
    cost = await items.job_cost(job.id)
    moved = await items.finish(
        item.id,
        job.id,
        state=settled.state,
        now=now,
        cost_usd=cost,
        error_code=settled.error_code,
        retryable=settled.retryable,
        message=settled.message,
        skip_reason=settled.skip_reason,
        next_attempt_at=settled.next_attempt_at,
    )
    return settled.state if moved else None


async def on_row_terminal(session: Any, job: JobRun) -> None:
    """The hook step (module docstring); never raises."""
    if job.batch_id is None:
        return
    try:
        async with session.begin_nested():
            item = await BatchItemRepository(session, job.tenant_id).for_job(job.id, job.batch_id)
            if item is None:
                return
            state = await settle_row(session, job, item, datetime.now(UTC))
    except Exception as exc:  # the next driver run reconciles the row from job_runs
        log.warning(
            "bulk_draft.row_settle_failed", job_run_id=str(job.id), error_class=type(exc).__name__
        )
        return
    if state is not None:
        log.info(
            "bulk_draft.row_settled",
            job_run_id=str(job.id),
            batch_id=str(job.batch_id),
            state=state,
            attempts=item.attempts,
        )
