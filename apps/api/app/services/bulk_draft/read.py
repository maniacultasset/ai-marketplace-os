"""`GET /api/v1/batches/{batch_id}` (v2-2 T22; AC5, AC6; D4): a batch and its jobs by state.

`read_batch(principal, batch_id)` reads, in one tenant unit of work: the batch row (a missing or
foreign one is `NotFoundError`, one answer for both), its jobs counted by state (a waiting
generation as `waiting`, every key of `COUNT_STATES` present), and its bulk draft driver (the
newest `import_draft` job on the batch) with the counts of its `result_json`. Any batch kind
reads; `driver` is None for a batch without one. It writes nothing.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from app.core.errors import NotFoundError
from app.core.rbac import Principal
from app.repositories.jobs import DRAFT_ENTITY
from app.repositories.uow import tenant_uow

COUNT_STATES: Final[tuple[str, ...]] = (
    "waiting",
    "queued",
    "running",
    "succeeded",
    "partial",
    "failed",
    "cancelled",
    "dead_letter",
)
SKIP_REASONS: Final = frozenset(
    {
        "variant_style_taken",
        "archived",
        "not_draftable",
        "busy",
        "no_category",
        "no_template",
        "category_off",
        "no_permission",
    }
)
STOP_REASONS: Final = frozenset({"budget", "ai_paused"})


def _count(raw: object) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else 0


def driver_view(job: Any) -> dict[str, Any]:
    """The driver's state and counts; a key its result does not hold yet reads as 0 or empty."""
    result = job.result_json if isinstance(job.result_json, dict) else {}
    raw_skipped = result.get("skipped")
    skipped = (
        {k: _count(v) for k, v in raw_skipped.items() if k in SKIP_REASONS}
        if isinstance(raw_skipped, dict)
        else {}
    )
    reason = result.get("stopped_reason")
    return {
        "job_id": job.id,
        "status": job.status,
        "sent": _count(result.get("sent")),
        "skipped": skipped,
        "not_sent": _count(result.get("not_sent")),
        "stopped_reason": reason if reason in STOP_REASONS else None,
    }


async def read_batch(principal: Principal, batch_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id) as uow:
        batch = await uow.batches.get_by_id(batch_id)
        if batch is None:
            raise NotFoundError("batch_id")
        counts = await uow.job_runs.batch_state_counts(batch_id)
        job = await uow.job_runs.latest_for_entity(DRAFT_ENTITY, batch_id)
        driver = None if job is None else driver_view(job)
    return {
        "batch_id": batch.id,
        "kind": batch.kind,
        "item_count": batch.item_count,
        "import_id": batch.import_id,
        "counts_by_state": {state: counts.get(state, 0) for state in COUNT_STATES},
        "driver": driver,
        "created_at": batch.created_at,
    }
