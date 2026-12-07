"""Client feedback 11 Nov (item 3, SKU ownership): the live SKU check (any member) and "Make one
for me" (`product:import`). The SKU is the seller SKU Kuinn sends to Amazon and Flipkart. Routes
import no `sqlalchemy` or `app.db`."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from pydantic import AfterValidator

from app.api.v1.deps import IdempotencyKey, get_current_principal
from app.api.v1.schemas.skus import (
    SkuAvailabilityOut,
    SkuBatchCheckIn,
    SkuBatchCheckOut,
    SkuSuggestionIn,
    SkuSuggestionOut,
)
from app.api.v1.surface import OPS, route
from app.core.rbac import Principal
from app.services import sku_help

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
# a NUL can never be stored (PostgreSQL text), so it is refused here rather than at the query


def _no_bom(value: str) -> str:
    """The `Sku` type refuses U+FEFF (ECMA-262 `\\s` covers it, pydantic's Rust regex does not), so
    the query does too: a 422 here, never a 500 when the response is built."""
    if "\ufeff" in value:
        raise ValueError("SKU must not contain whitespace.")
    return value


SkuQuery = Annotated[
    str,
    Query(pattern=r"^[^\]\s\x00]{1,64}$", max_length=64, examples=["ACME-KUR-0007"]),
    AfterValidator(_no_bom),
]


@route(router, OPS["skus_availability"])
async def skus_availability(sku: SkuQuery, principal: CurrentPrincipal) -> SkuAvailabilityOut:
    """Whether `sku` is free in this brand. Styles and variants share one set of SKUs, and a
    deleted product's SKU stays taken (`deleted: true`). A taken SKU names the product holding
    it. Another brand's SKUs never count."""
    found = await sku_help.check_sku(principal, sku)
    return SkuAvailabilityOut.model_validate(found, from_attributes=True)


@route(router, OPS["skus_availability_check"])
async def skus_availability_check(
    body: SkuBatchCheckIn, principal: CurrentPrincipal
) -> SkuBatchCheckOut:
    """Which of up to 1000 SKUs are already used in this brand, in one call: the variants grid
    and the bulk upload check before they submit. Same rules as `GET /skus/availability`; only
    the taken SKUs come back, each once. Another brand's SKUs never count. Nothing is written."""
    taken = await sku_help.check_skus(principal, body.skus)
    return SkuBatchCheckOut(
        checked=len(set(body.skus)),
        taken=[SkuAvailabilityOut.model_validate(t, from_attributes=True) for t in taken],
    )


@route(router, OPS["skus_suggest"])
async def skus_suggest(
    body: SkuSuggestionIn,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> SkuSuggestionOut:
    """A new SKU `<BRAND>-<CATEGORY>-<NNNN>` (the brand's first word, the category's short
    code, the next number for that pair). It is free in this brand now and was never offered
    before, so two people asking at once get different SKUs. A replay of the key answers the
    same SKU. It is not reserved: save the product to keep it. Variant SKUs are made from it."""
    _status, answer = await sku_help.suggest_sku(
        principal,
        idempotency_key,
        request.url.path,
        category=body.category,
        brand_name=body.brand_name,
    )
    return SkuSuggestionOut.model_validate(answer)
