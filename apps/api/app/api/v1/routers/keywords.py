"""Keyword routes (v2-6, Week 2; V2-W2-0047-DESIGN 6.3): a listing's keyword clusters with their
coverage map, and their apply.

Every route answers 501 `NOT_IMPLEMENTED` unless `KEYWORDS_ENABLED` **and**
`LISTING_HEALTH_ENABLED` are on for the caller's tenant (keyword sets ride the health scan): each
asks `v2_feature_on`, never a setting itself (the string `off` is truthy).
- `GET /keywords/listings/{listing_id}`: the latest set (`stale` once the listing's current
  version moved on), or `keyword_set: null`; `scanned_without_keywords`, whether a scan of the
  current version found none; and `search_terms_space`, how full the search terms are. Another
  tenant's or a missing listing is 404.
- `POST /keywords/listings/{listing_id}/apply` (200, Idempotency-Key): appends the chosen `high`
  or `medium` terms of the listing's latest set to its search terms as one new version through
  the V1 seller edit (the caller is its editor and cannot approve it); each other term is skipped
  with a reason. 409 `STALE_VERSION` (an older set, or `based_on_version_id` not current),
  `LISTING_BUSY`, `LISTING_PAUSED`, `LISTING_ARCHIVED`, `INVALID_STATUS_TRANSITION`; 422 for a set
  of another listing, or when the edited search terms fail the Rules Engine or the marketplace
  check (nothing saved): `error_report.errors` then names each check by its `error_code`,
  `BYTE_BUDGET_EXCEEDED` when the terms do not fit. A replay returns the stored body.
Routes import no `sqlalchemy` or `app.db`; domain errors render through the shared handlers."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from app.api.errors import NotImplementedYet
from app.api.v1.deps import IdempotencyKey, get_current_principal
from app.api.v1.schemas.market import (
    KeywordApplyIn,
    KeywordApplyOut,
    KeywordsOut,
)
from app.api.v1.surface import OPS, route
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.rbac import Principal
from app.services.market_data import keywords

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


def _gate(principal: Principal, op_id: str) -> None:
    settings = get_settings()
    if not (
        v2_feature_on("KEYWORDS_ENABLED", principal.tenant_id, settings)
        and v2_feature_on("LISTING_HEALTH_ENABLED", principal.tenant_id, settings)
    ):
        raise NotImplementedYet(op_id)


@route(router, OPS["keywords_listing_get"])
async def keywords_listing_get(listing_id: UUID, principal: CurrentPrincipal) -> KeywordsOut:
    """The listing's latest keyword clusters and their coverage map, `stale` once the listing
    changed after the scan that found them; `keyword_set` is null before the first scan with
    keywords, and `scanned_without_keywords` says that a scan of the current version found none.
    Terms are labelled with their source and carry no search volumes. `search_terms_space` is how
    many bytes of the marketplace's limit the search terms use, null when no limit is known."""
    _gate(principal, "keywords_listing_get")
    return KeywordsOut.model_validate(await keywords.keywords_get(principal, listing_id))


@route(router, OPS["keywords_listing_apply"])
async def keywords_listing_apply(
    listing_id: UUID,
    body: KeywordApplyIn,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> KeywordApplyOut:
    """Add chosen terms of the listing's latest keyword set to its backend search terms, as a
    seller edit: one new version that another member approves. A term that is not in the set,
    low or wrong, already there or past 50 terms is skipped with its reason. Nothing added: no
    new version, `version_id` is the current one. Terms a check refuses are a 422
    `VALIDATION_FAILED` at `keywords.search_terms` and nothing is saved; when they do not fit the
    marketplace's byte limit, `error_report.errors` has the code `BYTE_BUDGET_EXCEEDED`."""
    _gate(principal, "keywords_listing_apply")
    out = await keywords.keywords_apply(
        principal,
        idempotency_key,
        request.url.path,
        listing_id,
        keyword_set_id=body.keyword_set_id,
        based_on_version_id=body.based_on_version_id,
        terms=body.terms,
    )
    return KeywordApplyOut.model_validate(out)
