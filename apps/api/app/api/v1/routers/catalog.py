"""The catalog reads (owner step SI12): what each marketplace needs for a category. Any member.
Platform rows only, so no tenant data is involved.

Client feedback 11 Nov (item 5): the categories a seller can pick, with what each marketplace is
sent for them (any member, platform rows only), and the category suggestion before a product is
saved (ask: `product:import`; read: any member of the tenant, another tenant's is 404). 3.1.0: the photo
check before a product is saved, with the same roles. Routes import no `sqlalchemy` or `app.db`; domain errors render through the shared handlers.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi import Path as PathParam
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import Marketplace

from app.api.errors import ApiError, NotImplementedYet
from app.api.v1.deps import IdempotencyKey, get_current_principal
from app.api.v1.schemas.catalog import (
    CategoryCatalogOut,
    CategoryDraftIn,
    CategoryDraftSuggestionOut,
    CategoryOut,
    CategoryRequestIn,
    CategoryRequestOut,
    MarketplaceCategoryOut,
    PhotoCheckIn,
    PhotoCheckOut,
    PhotoViewRuleOut,
    RequirementLevelsOut,
    RequirementsOut,
    SizeProfileOut,
)
from app.api.v1.surface import OPS, route
from app.core.category_support import NOTHING, Support
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.rbac import Principal
from app.services import category_draft, category_requests, photo_draft
from app.services.budget import BudgetExceededError, CreditPausedError
from app.services.catalog_categories import CategoryChoice, list_categories
from app.services.images import ImageTooLargeError
from app.services.photo_views import VIEW_LABELS, VIEW_SLOTS, MergedView
from app.services.requirements import get_requirements

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
CategoryQuery = Annotated[str, Query(pattern=r"^[a-z0-9_]{2,64}$", examples=["tshirts"])]


def photo_view_fields(rule: MergedView) -> dict[str, Any]:
    """A merged checklist row as `PhotoViewRuleOut` fields (the product read adds its status)."""
    slot, role = VIEW_SLOTS[rule.view]
    return {
        "view": rule.view,
        "label": VIEW_LABELS[rule.view],
        "slot": slot,
        "role": role,
        "requirement": rule.requirement,
        "why": rule.why,
        "amazon": rule.by_marketplace.get(Marketplace.AMAZON),
        "flipkart": rule.by_marketplace.get(Marketplace.FLIPKART),
    }


@route(router, OPS["catalog_requirements_get"])
async def catalog_requirements_get(
    category: CategoryQuery, principal: CurrentPrincipal
) -> RequirementsOut:
    """The dictionary keys Amazon and Flipkart need for a listing of `category`: each
    marketplace's required facts, the category template's required attributes and a reviewed
    extras table (Flipkart: HSN, package size and weight; Amazon: a barcode or the GTIN
    exemption, and the audience for Kurta sets and T-shirts). Shown as "Needed"; the extras are
    never sent. An unknown category answers the facts and extras only, with empty levels.
    `photo_views` is the category's photo checklist (each view required, recommended or optional,
    and why). `levels` gives each marketplace template's requirement level per attribute
    (`required`, `conditional`, `recommended`, `optional`, `unsupported`); a missing
    `recommended` one is a non-blocking warning on review."""
    found = await get_requirements(principal, category)
    return RequirementsOut(
        category=found.category,
        amazon=list(found.amazon),
        flipkart=list(found.flipkart),
        photo_views=[
            PhotoViewRuleOut.model_construct(**photo_view_fields(r)) for r in found.photo_views
        ],
        levels=RequirementLevelsOut.model_validate(
            {m.value: dict(v) for m, v in found.levels.items()}
        ),
        size_profile=(
            None
            if found.size_profile is None
            else SizeProfileOut(
                size_system=found.size_profile.size_system,
                sizes=list(found.size_profile.sizes),
                measures=list(found.size_profile.measures),
            )
        ),
    )


@route(router, OPS["catalog_categories_list"])
async def catalog_categories_list(principal: CurrentPrincipal) -> CategoryCatalogOut:
    """Every category with a current template, sorted by its plain name: whether it can be
    picked for a new product (`enabled`; lamps only while `CATEGORY_LAMPS_ENABLED` is on), and
    per marketplace the product type the listing sends, its plain name and the external
    category id (null until mapped). `suggest_enabled` says whether the category suggestion is
    switched on. W3C-22: the category's `availability` and, per marketplace, its
    `support_level` and `publishable` (`catalog_categories.support_of`). The same answer for
    every tenant, except W3C-23: a category gated by NEW_CATEGORIES_ENABLED is `enabled` only
    where that switch is on for the caller's tenant (`pilot`: the pilot tenants)."""
    found = await list_categories(principal)
    return CategoryCatalogOut(
        items=[_category_out(item, found.support) for item in found.items],
        suggest_enabled=found.suggest_enabled,
    )


def _category_out(item: CategoryChoice, support: Mapping[tuple[str, str], Support]) -> CategoryOut:
    """One picker row; a (category, marketplace) with no support entry reads as `NOTHING`."""
    cells = [support.get((item.category, m.marketplace), NOTHING) for m in item.marketplaces]
    return CategoryOut(
        category=item.category,
        label=item.label,
        enabled=item.enabled,
        group=item.group,
        # the same on every marketplace (the matrix row's); none shown reads `not_available`
        availability=cells[0].availability if cells else NOTHING.availability,
        marketplaces=[
            MarketplaceCategoryOut.model_validate(m, from_attributes=True).model_copy(
                update={"support_level": cell.support_level, "publishable": cell.can_publish}
            )
            for m, cell in zip(item.marketplaces, cells, strict=True)
        ],
    )


@route(router, OPS["catalog_category_suggest"])
async def catalog_category_suggest(
    body: CategoryDraftIn,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    response: Response,
) -> CategoryDraftSuggestionOut:
    """Suggest up to 3 categories from what the seller typed so far (the name, and the
    description, brand and attribute values when given), before the product is saved. 202 names
    the suggestion to read with `GET /catalog/category-suggestions/{suggestion_id}`. Nothing is
    set or saved: the seller picks the category. The same draft asked again answers the earlier
    suggestion with nothing spent: 202 while it runs, 200 with its candidates within a day.
    While the suggestion is switched off (or no category can be offered) it is 200
    `unavailable` with nothing spent. While AI is paused for
    every brand it is 503 with the pause's code (SI10); past the daily cap 429."""
    draft = category_draft.Draft(
        title=body.title,
        description=body.description,
        brand=body.brand,
        attributes=dict(body.attributes),
    )
    try:
        status, answer = await category_draft.request_draft_suggestion(
            principal, idempotency_key, request.url.path, draft
        )
    except BudgetExceededError as exc:
        raise ApiError(
            429,
            ErrorCode.BUDGET_EXCEEDED,
            exc.message,
            headers={"Retry-After": str(exc.retry_after_s)},
        ) from None
    except CreditPausedError as exc:
        raise ApiError(503, exc.code, exc.message) from None
    response.status_code = status
    return CategoryDraftSuggestionOut.model_validate(answer)


@route(router, OPS["catalog_category_suggestion_get"])
async def catalog_category_suggestion_get(
    suggestion_id: Annotated[UUID, PathParam()], principal: CurrentPrincipal
) -> CategoryDraftSuggestionOut:
    """One category suggestion: `queued` while it runs, then `suggested` with up to 3
    candidates (highest confidence first; `unsure` below 0.80), `unavailable` or `failed`.
    Another tenant's suggestion is 404, as a missing one."""
    answer = await category_draft.read_draft_suggestion(principal, suggestion_id)
    return CategoryDraftSuggestionOut.model_validate(answer)


@route(router, OPS["catalog_photo_check_create"])
async def catalog_photo_check_create(
    body: PhotoCheckIn,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    response: Response,
) -> PhotoCheckOut:
    """Does the uploaded Front photo show the product the seller is typing, in the colour they
    typed? Ask once the photo is up and the name and the type are filled, when the seller
    leaves that step (with no colour yet, only the product is judged): 202 with the check to
    read with `GET /catalog/photo-checks/{check_id}`.
    Nothing is saved. The same photo, colour and type answer the earlier check with nothing
    spent (202 while it runs, 200 with its answer), and `POST /products` with the same photo
    moves the answer to the product, so it is paid for once. When no check can run it is 200
    `unavailable`: go on, the product's own check follows after the save. While AI is paused for
    every brand it is 503 with the pause's code; past the daily cap 429."""
    draft = photo_draft.DraftCheck(
        form_id=body.form_id,
        storage_key=body.storage_key,
        title=body.title,
        category=body.category,
        colour=body.colour,
        product_type=body.product_type,
    )
    try:
        status, answer = await photo_draft.request_draft_check(
            principal, idempotency_key, request.url.path, draft
        )
    except BudgetExceededError as exc:
        raise ApiError(
            429,
            ErrorCode.BUDGET_EXCEEDED,
            exc.message,
            headers={"Retry-After": str(exc.retry_after_s)},
        ) from None
    except CreditPausedError as exc:
        raise ApiError(503, exc.code, exc.message) from None
    except ImageTooLargeError:
        raise ApiError(413, ErrorCode.PAYLOAD_TOO_LARGE) from None
    response.status_code = status
    return PhotoCheckOut.model_validate(answer)


@route(router, OPS["catalog_photo_check_get"])
async def catalog_photo_check_get(
    check_id: Annotated[UUID, PathParam()], principal: CurrentPrincipal
) -> PhotoCheckOut:
    """One photo check: `queued` while it runs, then `checked` with its `photo_match` (an unkept
    `mismatch` is a question for the seller), `unavailable` or `failed`. Another tenant's check is
    404, as a missing one."""
    return PhotoCheckOut.model_validate(await photo_draft.read_draft_check(principal, check_id))


@route(router, OPS["catalog_category_requests_create"])
async def catalog_category_requests_create(
    body: CategoryRequestIn,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    response: Response,
) -> CategoryRequestOut:
    """Save the category a seller says Kuinn does not offer ("My category isn't here"), in
    the seller's own words, optionally for the product being added. A later request for the
    same product replaces its words (still one request). The words are stored and counted for
    the team only; they are never sent to a model. At most 100 requests a day without a
    product (429). 501 while category requests are switched off for this workspace."""
    if not v2_feature_on("CATEGORY_REQUESTS_ENABLED", principal.tenant_id, get_settings()):
        raise NotImplementedYet("catalog_category_requests_create")
    status, out = await category_requests.accept_category_request(
        principal,
        idempotency_key,
        request.url.path,
        words=body.words,
        product_id=body.product_id,
    )
    response.status_code = status
    return CategoryRequestOut.model_validate(out)
