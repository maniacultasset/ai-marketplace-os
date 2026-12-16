"""One procrastinate task per `JobKind` (task name = the kind value, queue from the policy), each
calling the wrapper,
with the one retry strategy (`app.workers.retry`). The API defers by name (`app.db.queue.defer_on_session`) and never imports
this module; the worker registers the tasks on the queue app at start-up."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import procrastinate
from mkos_schemas.enums import JobKind

from app.workers import registry
from app.workers.policy import POLICIES
from app.workers.retry import JobRetryStrategy
from app.workers.wrapper import run_job


def _task_body() -> Callable[[str], Awaitable[None]]:
    async def task(job_run_id: str) -> None:
        await run_job(job_run_id)

    return task


def register_bodies() -> None:
    """The job bodies the steps own (S13b `bulk_import`, S16 `brand_embed`, S17b
    `image_compliance`, S18 `listing_generate`, S21 `listing_publish`, V2 `health_scan` and
    `monitor_pass`); a body already set is kept (tests install fakes first)."""
    from app.workers.embed_jobs import run_embed_job
    from app.workers.generation import run_listing_generate
    from app.workers.health_jobs import run_health_scan
    from app.workers.image_jobs import run_image_job
    from app.workers.import_jobs import run_bulk_import_job
    from app.workers.monitor_jobs import run_monitor_pass
    from app.workers.publish import run_listing_publish
    from app.workers.sync_jobs import run_sync_job

    if registry.body_for(JobKind.BULK_IMPORT) is None:
        # v2-2 (B1): one router for the kind; the spreadsheet import, or the bulk draft driver
        registry.register(JobKind.BULK_IMPORT, run_bulk_import_job)
    if registry.body_for(JobKind.BRAND_EMBED) is None:
        # SI13: the error diagnosis rides the same kind (`op: diagnose`, CP-D1)
        registry.register(JobKind.BRAND_EMBED, run_embed_job)
    if registry.body_for(JobKind.IMAGE_COMPLIANCE) is None:
        # SI7 T11: the upload checks, or a candidate when the payload names one
        registry.register(JobKind.IMAGE_COMPLIANCE, run_image_job)
    if registry.body_for(JobKind.LISTING_GENERATE) is None:
        registry.register(JobKind.LISTING_GENERATE, run_listing_generate)
    if registry.body_for(JobKind.LISTING_PUBLISH) is None:
        registry.register(JobKind.LISTING_PUBLISH, run_listing_publish)
    if registry.body_for(JobKind.LISTING_STATUS_SYNC) is None:
        # SI11 T7: the status read, or the marketplace dry run when the payload says `op: preview`
        registry.register(JobKind.LISTING_STATUS_SYNC, run_sync_job)
    if registry.body_for(JobKind.HEALTH_SCAN) is None:
        # V2 (v2-0): an `unavailable` scan row; v2-3 runs the engine
        registry.register(JobKind.HEALTH_SCAN, run_health_scan)
    if registry.body_for(JobKind.MONITOR_PASS) is None:
        # v2-4: the monitoring pass over stored snapshots (no marketplace read)
        registry.register(JobKind.MONITOR_PASS, run_monitor_pass)


def register_tasks(app: procrastinate.App) -> None:
    """Register the job bodies and one task per kind on `app`; a second call is a no-op."""
    register_bodies()
    for kind, policy in POLICIES.items():
        if kind.value in app.tasks:
            continue
        app.task(name=kind.value, queue=policy.queue, pass_context=False, retry=JobRetryStrategy())(
            _task_body()
        )
