"""Competitor routes (v2-6 W3CA-29; CODE-PLAN T32): a listing's latest comparable products, and a
request to read them again.

Every route answers 501 `NOT_IMPLEMENTED` unless `COMPETITORS_ENABLED` **and**
`LISTING_HEALTH_ENABLED` are on for the caller's tenant: each asks `v2_feature_on`, never a
setting itself (the string `off` is truthy).
- `GET /competitors/listings/{listing_id}`: the newest stored set with its price position, or
  `comparables: null` before the first refresh; a listing not on Amazon reads `comparables: null`
  with `cannot_measure: [marketplace_unsupported]`; another tenant's or a missing listing is 404.
- `POST /competitors/listings/{listing_id}/refresh` (202, Idempotency-Key, no body): one refresh
  job, or the live one. 422 for a listing not on Amazon, 409 `AUTH_EXPIRED` with no active Amazon
  account, 429 `RATE_LIMITED` with `Retry-After` inside a cooldown or at the tenant's live cap.
Routes import no `sqlalchemy` or `app.db`; domain errors render through the shared handlers."""

from __future__ import annotations

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from mkos_schemas.jobs import JobAccepted

from app.api.errors import NotImplementedYet
from app.api.v1.deps import IdempotencyKey, get_current_principal
from app.api.v1.schemas.competitors import CompetitorsOut
from app.api.v1.surface import OPS, route
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.rbac import Principal
from app.services.market_data import competitors

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


def _gate(principal: Principal, op_id: str) -> None:
    settings = get_settings()
    if not (
        v2_feature_on("COMPETITORS_ENABLED", principal.tenant_id, settings)
        and v2_feature_on("LISTING_HEALTH_ENABLED", principal.tenant_id, settings)
    ):
        raise NotImplementedYet(op_id)


@route(router, OPS["competitors_listing_get"])
async def competitors_listing_get(listing_id: UUID, principal: CurrentPrincipal) -> CompetitorsOut:
    """The listing's latest comparable products (at most 10 other sellers' products of the same
    type), the seller's own item, and where the own price sits among their prices (min, median,
    max). Prices are as Amazon gave them. `comparables` is null before the first refresh. Reviews
    and ratings are never read."""
    _gate(principal, "competitors_listing_get")
    return CompetitorsOut.model_validate(await competitors.competitors_get(principal, listing_id))


@route(router, OPS["competitors_listing_refresh"])
async def competitors_listing_refresh(
    listing_id: UUID,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    response: Response,
) -> JobAccepted:
    """Read the listing's comparable products and their prices from Amazon again. Nothing is
    changed on Amazon. 202 names the job (a refresh already queued or running is returned). Soon
    after the last refresh, or with too many running in the workspace, it is 429 with Retry-After;
    the wait is shorter after a refresh that failed, stopped or came back incomplete. Poll
    `GET /jobs/{job_id}`, then read `last_refresh` on the listing's competitors."""
    _gate(principal, "competitors_listing_refresh")
    payload = json.dumps({"listing_id": str(listing_id)}, sort_keys=True).encode()
    status, out = await competitors.request_refresh(
        principal, listing_id, idempotency_key, request.url.path, payload
    )
    response.status_code = status
    return JobAccepted.model_validate(out)
