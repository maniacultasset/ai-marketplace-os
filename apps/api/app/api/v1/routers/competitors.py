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
- `GET /competitors/products/{product_id}` and `POST /competitors/products/{product_id}/refresh`
  (V2 Week 2, T15): the same for a product, with no listing needed. Its 409 says in its message
  what to do about the Amazon account, and 422 at `category` that the product needs one.
Routes import no `sqlalchemy` or `app.db`; domain errors render through the shared handlers."""

from __future__ import annotations

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from mkos_schemas.jobs import JobAccepted

from app.api.errors import ApiError, NotImplementedYet
from app.api.v1.deps import IdempotencyKey, get_current_principal
from app.api.v1.schemas.competitors import CompetitorsOut, ProductResearchOut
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


@route(router, OPS["competitors_product_get"])
async def competitors_product_get(
    product_id: UUID, principal: CurrentPrincipal
) -> ProductResearchOut:
    """The product's latest similar products (at most 10 other sellers' products of the same
    type), the lowest, middle and highest of their prices, and where the product's saved price sits
    among them. The product needs no listing. A size or colour answers with its style's research.
    `comparables` is null before the first refresh; `cannot_measure` says what stops a refresh now.
    Reviews and ratings are never read."""
    _gate(principal, "competitors_product_get")
    out = await competitors.product_research_get(principal, product_id)
    return ProductResearchOut.model_validate(out)


@route(router, OPS["competitors_product_refresh"])
async def competitors_product_refresh(
    product_id: UUID,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    response: Response,
) -> JobAccepted:
    """Look on Amazon for products like this one and read their prices. The product needs no
    listing, and nothing is changed on Amazon. 202 names the job (a refresh already queued or
    running is returned). 409 `AUTH_EXPIRED`: no Amazon account can be read; `message` says what to
    do and `details.loc` is `marketplace_account`, then `not_connected` or `reconnect`. 422 at
    `category`: the product has no category (`VALIDATION_FAILED`), or one with no Amazon type yet
    (`CATEGORY_NOT_MAPPED`). 429 with Retry-After as for a listing. Poll `GET /jobs/{job_id}`, then
    read `last_refresh` on the product's competitors."""
    _gate(principal, "competitors_product_refresh")
    payload = json.dumps({"product_id": str(product_id)}, sort_keys=True).encode()
    try:
        status, out = await competitors.request_product_refresh(
            principal, product_id, idempotency_key, request.url.path, payload
        )
    except competitors.AccountNeededError as exc:
        details = [{"loc": list(exc.loc), "msg": exc.message}]
        raise ApiError(409, exc.code, exc.message, details=details) from None
    response.status_code = status
    return JobAccepted.model_validate(out)
