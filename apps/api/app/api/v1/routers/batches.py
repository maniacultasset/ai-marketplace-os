"""Batches (v2-2 T22): `GET /batches/{batch_id}`, a batch and its jobs by state, with the bulk
draft driver's counts. Another tenant's batch is 404, never 403; 501 while bulk drafting is off
for the caller's tenant (Week 1: the one V2 switch).

Week 1 v1.1 item 5 (DOC:302-305): the batch read carries the run's per-row state (`items`), and
three routes serve the partial-failure report: `GET /batches/{batch_id}/failed-items` (a page of
failed rows with reason and next step), `GET /batches/{batch_id}/failed-items.csv` (all of them
as a CSV download) and `POST /batches/{batch_id}/retry-failed` ("retry failed only", 202 with
the new driver job; Idempotency-Key)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from fastapi import Path as PathParam
from fastapi.responses import Response

from app.api.errors import NotImplementedYet
from app.api.pagination import PageInfo, PageParams, encode_cursor
from app.api.v1.admission import admission_error
from app.api.v1.deps import IdempotencyKey, get_current_principal
from app.api.v1.schemas.batches import BatchDraftAccepted, BatchEnvelope, FailedItemPage
from app.api.v1.surface import FILE_RESPONSES, OPS, route
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.rbac import Principal
from app.services.budget import BudgetExceededError, CreditPausedError
from app.services.bulk_draft import read, resume

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
# the spec's media type; Starlette adds `; charset=utf-8` to a `text/*` answer
CSV_MEDIA_TYPE = FILE_RESPONSES["batches_failed_items_csv"][0]


def _switch(principal: Principal, op_id: str) -> None:
    if not v2_feature_on("LISTING_HEALTH_ENABLED", principal.tenant_id, get_settings()):
        raise NotImplementedYet(op_id)


@route(router, OPS["batches_get"])
async def batches_get(
    batch_id: Annotated[UUID, PathParam()], principal: CurrentPrincipal
) -> BatchEnvelope:
    """A batch and its jobs by state (`waiting` is a generation the brand's backlog holds back),
    with its bulk draft driver's sent, skipped and unsent counts, and (runs since Week 1 v1.1)
    its rows by state, outcome and AI cost. Poll it at most once per 3 s."""
    _switch(principal, "batches_get")
    return BatchEnvelope.model_validate(await read.read_batch(principal, batch_id))


@route(router, OPS["batches_failed_items"])
async def batches_failed_items(
    batch_id: Annotated[UUID, PathParam()],
    page: Annotated[PageParams, Depends()],
    principal: CurrentPrincipal,
) -> FailedItemPage:
    """The bulk draft run's failed rows, in row order: each with its reason, its next step,
    whether the failure was temporary, its tries and its AI cost."""
    _switch(principal, "batches_failed_items")
    after_id = page.after[1] if page.after is not None else None
    found = await read.failed_page(principal, batch_id, after_id=after_id, limit=page.limit)
    next_cursor = (
        encode_cursor(found.last_created_at, found.last_id)
        if found.has_more and found.last_id is not None
        else None
    )
    return FailedItemPage.model_validate(
        {
            "data": found.rows,
            "page": PageInfo(next_cursor=next_cursor, has_more=found.has_more, limit=page.limit),
        }
    )


@route(router, OPS["batches_failed_items_csv"])
async def batches_failed_items_csv(
    batch_id: Annotated[UUID, PathParam()], principal: CurrentPrincipal
) -> Response:
    """Every failed row of the bulk draft run as a CSV download (the same columns as the page)."""
    _switch(principal, "batches_failed_items_csv")
    body = await read.failed_csv(principal, batch_id)
    return Response(
        content=body,
        media_type=CSV_MEDIA_TYPE,
        headers={"Content-Disposition": f'attachment; filename="failed-rows-{batch_id}.csv"'},
    )


@route(router, OPS["batches_retry_failed"])
async def batches_retry_failed(
    batch_id: Annotated[UUID, PathParam()],
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> BatchDraftAccepted:
    """Send the run's failed rows (and any the daily budget left unsent) again, and only those: a
    drafted row is never drafted again. 202 with the new driver job; one run per brand at a time
    (429 RATE_LIMITED); nothing to retry, or a batch from before per-row state, is 409."""
    _switch(principal, "batches_retry_failed")
    try:
        stored = await resume.accept_retry_failed(
            principal, idempotency_key, request.url.path, batch_id, b""
        )
    except (BudgetExceededError, CreditPausedError) as exc:
        raise admission_error(exc) from None
    return BatchDraftAccepted.model_validate(stored)
