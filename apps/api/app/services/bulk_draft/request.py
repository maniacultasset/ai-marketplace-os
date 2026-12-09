"""Accepting a bulk draft (v2-2 T16, T17; AC1, AC6; D2, D3, D4, B6).

`accept_import_draft` (`POST /imports/{import_id}/draft`) and `accept_selection_draft`
(`POST /listings/generate/batch`) run the same order. The route checks the switch first (501).

1. `admit(tenant, now)`, outside any unit of work (a replay never sees its refusal: the handler
   raises it, and a stored replay never runs the handler).
2. `idempotent(...)`, whose handler, in one transaction:
   1. raises the admission refusal (429 `BUDGET_EXCEEDED`, or 503 while AI is paused);
   2. takes the tenant import lock, so two concurrent requests count live runs one after the
      other;
   3. import only: the import, 404 when missing or foreign; its job live → 409
      `INVALID_STATUS_TRANSITION`;
   4. a live bulk draft run of this tenant → 429 `RATE_LIMITED` (one live run per tenant, D2);
   5. the items: the products (the import's imported rows, or the selection: any requested id
      missing or foreign → 404 at `product_ids`, nothing accepted), expanded to styles and
      marketplaces, classified against their listings; nothing to draft → 409
      `INVALID_STATUS_TRANSITION` (B6), raised so the transaction, the key included, rolls back;
   6. the `generate` batch (`item_count` = the eligible items at request time) and its driver
      job (`bulk_import` on `import_draft`, `entity_id` = the batch). The payload names the
      batch, the marketplaces and the import or the selection, never an item list, and carries
      the `rows` marker (Week 1 item 5: the driver keeps per-row state in `batch_items`).
3. 202 with the batch, the job and the two poll URLs.

The driver reclassifies every item under its listing lock when it sends it (B4), so the count
here is the run's size, not a promise per item.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

from app.core.errors import ConflictError, LimitError, NotFoundError
from app.core.logging import get_logger
from app.core.rbac import Principal
from app.core.request_context import current_request_id
from app.repositories.imports import LIVE_JOB_STATES, ImportRepository
from app.repositories.jobs import DRAFT_ENTITY, EnqueueSpec
from app.repositories.products import ProductFacts
from app.repositories.uow import TenantUnitOfWork, repositories_on
from app.services.bulk_draft.items import DraftItem, classify, expand
from app.services.bulk_draft.rows import ROWS_MARKER, ROWS_VERSION
from app.services.idempotency import idempotent

log = get_logger(__name__)
API_V1: Final = "/api/v1"
DRAFT_OP: Final = "import_draft"
RUN_LIMIT: Final = "bulk draft runs per tenant"
SENDABLE: Final = frozenset({"generate", "regenerate"})


def _nothing_to_draft(op_id: str) -> ConflictError:
    return ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, op_id)


def accepted_body(batch_id: uuid.UUID, job_id: uuid.UUID, item_count: int) -> dict[str, Any]:
    return {
        "batch_id": str(batch_id),
        "job_id": str(job_id),
        "item_count": item_count,
        "poll_url": f"{API_V1}/jobs/{job_id}",
        "batch_url": f"{API_V1}/batches/{batch_id}",
    }


async def eligible_items(
    uow: TenantUnitOfWork, facts: Sequence[ProductFacts], marketplaces: Sequence[str]
) -> list[DraftItem]:
    """The items a run would send now: expanded, then classified against their listings."""
    items, _skipped = expand(facts, marketplaces)
    listings = await uow.listings.statuses_for_pairs([(i.product_id, i.marketplace) for i in items])
    out: list[DraftItem] = []
    for item in items:
        found = listings.get((item.product_id, item.marketplace))
        action = (
            classify(None, False, False)
            if found is None
            else classify(found.status, found.paused, found.archived)
        )
        if action in SENDABLE:
            out.append(item)
    return out


async def _start_run(
    uow: TenantUnitOfWork,
    principal: Principal,
    count: int,
    payload: dict[str, Any],
    import_id: uuid.UUID | None,
) -> dict[str, Any]:
    batch = await uow.batches.insert(
        "generate",
        count,
        principal.user_id,
        request_id=current_request_id(),
        import_id=import_id,
    )
    enqueued = await uow.job_runs.enqueue(
        EnqueueSpec(
            kind=JobKind.BULK_IMPORT,
            entity_type=DRAFT_ENTITY,
            entity_id=batch.id,
            created_by=principal.user_id,
            payload={
                "op": DRAFT_OP,
                "batch_id": str(batch.id),
                ROWS_MARKER: ROWS_VERSION,
                **payload,
            },
        )
    )
    log.info(
        "bulk_draft.accepted",
        tenant_id=str(principal.tenant_id),
        batch_id=str(batch.id),
        job_id=str(enqueued.job.id),
        items=count,
    )
    return accepted_body(batch.id, enqueued.job.id, count)


async def _accept(
    principal: Principal,
    key: str,
    path: str,
    payload: bytes,
    build: Any,
) -> dict[str, Any]:
    from app.services.budget import admit, refuse

    now = datetime.now(UTC)
    refusal = await admit(principal.tenant_id, now)
    tenant = principal.tenant_id

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        refuse(refusal, now)
        uow = repositories_on(session, tenant)
        await ImportRepository(session, tenant).lock_tenant_imports()
        return 202, await build(uow, session)

    _status, stored = await idempotent(principal, key, "POST", path, payload, handler)
    return stored


async def _no_live_run(uow: TenantUnitOfWork) -> None:
    if await uow.job_runs.live_draft_run() is not None:
        raise LimitError(RUN_LIMIT)


async def accept_import_draft(
    principal: Principal,
    key: str,
    path: str,
    import_id: uuid.UUID,
    marketplaces: Sequence[str],
    payload: bytes,
) -> dict[str, Any]:
    """`imports_draft` (module docstring). `payload` is the request body the key's hash covers."""
    markets = list(dict.fromkeys(marketplaces))

    async def build(uow: TenantUnitOfWork, session: Any) -> dict[str, Any]:
        imp = await ImportRepository(session, principal.tenant_id).get(import_id)
        if imp is None:
            raise NotFoundError("import_id")
        current = await uow.job_runs.get_by_id(imp.job_id)
        if current is not None and current.status in LIVE_JOB_STATES:
            raise _nothing_to_draft("imports_draft")
        await _no_live_run(uow)
        facts = await uow.products.draft_facts_for_import(import_id)
        items = await eligible_items(uow, facts, markets)
        if not items:
            raise _nothing_to_draft("imports_draft")
        return await _start_run(
            uow,
            principal,
            len(items),
            {"marketplaces": markets, "import_id": str(import_id)},
            import_id,
        )

    return await _accept(principal, key, path, payload, build)


async def accept_selection_draft(
    principal: Principal,
    key: str,
    path: str,
    product_ids: Sequence[uuid.UUID],
    marketplaces: Sequence[str],
    payload: bytes,
) -> dict[str, Any]:
    """`listings_generate_batch` (module docstring): the same steps without the import checks;
    it still takes the tenant import lock, so two concurrent selections see each other's run."""
    markets = list(dict.fromkeys(marketplaces))
    wanted = list(dict.fromkeys(product_ids))

    async def build(uow: TenantUnitOfWork, session: Any) -> dict[str, Any]:
        await _no_live_run(uow)
        facts = await uow.products.draft_facts_for_ids(wanted)
        if not set(wanted) <= {f.id for f in facts}:
            raise NotFoundError("product_ids")  # one answer, so no id's existence leaks
        items = await eligible_items(uow, facts, markets)
        if not items:
            raise _nothing_to_draft("listings_generate_batch")
        return await _start_run(
            uow,
            principal,
            len(items),
            {"marketplaces": markets, "product_ids": [str(i) for i in wanted]},
            None,
        )

    return await _accept(principal, key, path, payload, build)
