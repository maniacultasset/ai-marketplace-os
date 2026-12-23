"""Restarting a bulk draft run (Week 1 item 5; DOC:302-304).

Both ways start a new per-row driver job on the same batch (`enqueue_driver`): the driver, not
this module, sends rows, so the switch, the requester's role, the budget, the generate lock and
the attempt fence all apply as on the first run.

- `resume_due(tenant_id, batch_id)`: the reaper's retry sweep (`app.workers.periodic`), for a
  batch with a row whose retry time has come. In one tenant transaction under the tenant import
  lock, taken without waiting (held elsewhere: `busy`, so one slow request never stalls the whole
  reaper pass): the switch must be on and no bulk draft run of the tenant live (D2; the sweep
  tries again next minute); the batch's newest driver must be a per-row one that did not fail.
  Anything else parks the batch's due retries (no time left on them), so the sweep never spins
  on a batch it cannot run. The new driver is `retries_only` (it never sends the rows a stop
  left for the seller), carries the last run's stop, and acts as the user who started the last
  run (the original requester when that is unknown). Never raises.
- `accept_retry_failed(...)` (`POST /batches/{batch_id}/retry-failed`): "retry failed only".
  After the SI10 admission, in the `idempotent` transaction under the tenant import lock: the
  batch (404 when missing or foreign); 409 `INVALID_STATUS_TRANSITION` unless it is a `generate`
  batch with rows (a batch made before per-row state has none) and a per-row driver; 429 while a
  bulk draft run of the tenant is live; 429 `BUDGET_EXCEEDED` when today's allowance has no room
  for one more draft (the failed rows keep their reasons); then one capped pass of `ledger.reconcile_in` (a stale
  `drafting` row, its hook failed or an older image ran it, is settled so it can be retried
  now); every `failed` row back to `queued`; 409 when nothing is left to send (no failed row
  and no unsent one), raised so the key rolls back; then the driver. A drafted row is never
  touched.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

from app.core.config import get_settings
from app.core.errors import ConflictError, NotFoundError
from app.core.flags import v2_feature_on
from app.core.logging import get_logger
from app.core.rbac import Principal
from app.db.models.ops import JobRun
from app.repositories.batch_items import BatchItemRepository
from app.repositories.imports import ImportRepository
from app.repositories.jobs import DRAFT_ENTITY, EnqueueSpec
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.bulk_draft import budget as draft_budget
from app.services.bulk_draft.request import DRAFT_OP, _accept, _no_live_run, accepted_body
from app.services.bulk_draft.rows import (
    CARRIED_STOP,
    RETRIES_ONLY,
    ROWS_MARKER,
    ROWS_VERSION,
    STOP_REASONS,
)

log = get_logger(__name__)
OP_ID: Final = "batches_retry_failed"
FAILED_DRIVER: Final = frozenset({"failed", "dead_letter", "cancelled"})
_CARRIED: Final = ("marketplaces", "import_id", "product_ids")


def per_row_driver(job: JobRun | None) -> bool:
    payload = job.payload_json if job is not None else None
    return isinstance(payload, dict) and payload.get(ROWS_MARKER) == ROWS_VERSION


async def enqueue_driver(
    uow: TenantUnitOfWork,
    batch_id: uuid.UUID,
    created_by: uuid.UUID,
    last: JobRun,
    *,
    retries_only: bool = False,
) -> JobRun:
    """A new per-row driver job on the batch, carrying the last driver's marketplaces and item
    source (the rows exist, so the driver never expands them again). `retries_only` (the sweep):
    the run sends only rows whose retry time has come, and reports the last run's stop again."""
    source = last.payload_json if isinstance(last.payload_json, dict) else {}
    payload: dict[str, Any] = {k: source[k] for k in _CARRIED if k in source}
    payload.update({"op": DRAFT_OP, "batch_id": str(batch_id), ROWS_MARKER: ROWS_VERSION})
    if retries_only:
        payload[RETRIES_ONLY] = True
        result = last.result_json if isinstance(last.result_json, dict) else {}
        stop = result.get("stopped_reason")
        if stop in STOP_REASONS:
            payload[CARRIED_STOP] = stop
    enqueued = await uow.job_runs.enqueue(
        EnqueueSpec(
            kind=JobKind.BULK_IMPORT,
            entity_type=DRAFT_ENTITY,
            entity_id=batch_id,
            created_by=created_by,
            payload=payload,
        )
    )
    return enqueued.job


async def _resume(uow: TenantUnitOfWork, tenant_id: uuid.UUID, batch_id: uuid.UUID) -> str:
    items = BatchItemRepository(uow.session, tenant_id)
    if not await ImportRepository(uow.session, tenant_id).try_lock_tenant_imports():
        return "busy"
    if not v2_feature_on("LISTING_HEALTH_ENABLED", tenant_id, get_settings()):
        await items.park(batch_id)
        return "parked_off"
    if await uow.job_runs.live_draft_run() is not None:
        return "busy"
    batch = await uow.batches.get_by_id(batch_id)
    last = await uow.job_runs.latest_for_entity(DRAFT_ENTITY, batch_id)
    if batch is None or last is None or not per_row_driver(last) or last.status in FAILED_DRIVER:
        await items.park(batch_id)
        return "parked"
    actor = last.created_by or batch.created_by_user_id
    job = await enqueue_driver(uow, batch_id, actor, last, retries_only=True)
    log.info("bulk_draft.retry_started", batch_id=str(batch_id), job_id=str(job.id))
    return "started"


async def resume_due(tenant_id: uuid.UUID, batch_id: uuid.UUID) -> str:
    """The sweep's step for one batch (module docstring): `started`, `busy`, `parked`,
    `parked_off` or `error`; never raises."""
    try:
        async with tenant_uow(tenant_id) as uow:
            return await _resume(uow, tenant_id, batch_id)
    except Exception as exc:  # the next pass tries again
        log.warning(
            "bulk_draft.retry_sweep_failed", batch_id=str(batch_id), error_class=type(exc).__name__
        )
        return "error"


def _nothing_to_retry() -> ConflictError:
    return ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, OP_ID)


async def accept_retry_failed(
    principal: Principal, key: str, path: str, batch_id: uuid.UUID, payload: bytes
) -> dict[str, Any]:
    """`batches_retry_failed` (module docstring)."""
    from app.services.budget import refuse
    from app.services.bulk_draft.ledger import reconcile_in

    now = datetime.now(UTC)
    # read before the transaction, as `admit` is (it opens its own unit of work)
    _items, stop = await draft_budget.chunk_allowance(principal.tenant_id, now)

    async def build(uow: TenantUnitOfWork, session: Any) -> dict[str, Any]:
        items = BatchItemRepository(session, principal.tenant_id)
        batch = await uow.batches.get_by_id(batch_id)
        if batch is None:
            raise NotFoundError("batch_id")
        last = await uow.job_runs.latest_for_entity(DRAFT_ENTITY, batch_id)
        if batch.kind != "generate" or not per_row_driver(last) or last is None:
            raise _nothing_to_retry()
        if not await items.has_items(batch_id):
            raise _nothing_to_retry()
        await _no_live_run(uow)
        if stop == "budget":  # the run would stop at once, with the failed rows' reasons gone
            refuse("tenant", now)
        await reconcile_in(uow, principal.tenant_id, batch_id)
        requeued = await items.requeue_failed(batch_id)
        await items.park(batch_id)  # this run sends every queued row now, retry times or not
        counts = await items.counts(batch_id)
        pending = counts.by_state["queued"]
        if pending == 0:
            raise _nothing_to_retry()
        job = await enqueue_driver(uow, batch_id, principal.user_id, last)
        log.info(
            "bulk_draft.retry_failed_accepted",
            batch_id=str(batch_id),
            job_id=str(job.id),
            requeued=requeued,
            rows=pending,
        )
        return accepted_body(batch_id, job.id, pending)

    return await _accept(principal, key, path, payload, build)
