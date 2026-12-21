"""The brand profile (owner step S16): read it, and update it under `If-Match`. ADR-0032: an owner
adds another brand (`POST /tenants`)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response
from mkos_schemas.auth import JWTClaims
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import Marketplace

from app.api.errors import ApiError
from app.api.rate_limit import enforce_tenant_create_limit
from app.api.v1.deps import (
    IdempotencyKey,
    IfMatch,
    access_claims,
    check_recent_mfa,
    get_current_principal,
)
from app.api.v1.schemas.tenant_create import TenantCreate, TenantCreated
from app.api.v1.schemas.tenants import TenantCapabilitiesOut, TenantOut, TenantPatch
from app.api.v1.surface import OPS, route
from app.core.config import get_settings
from app.core.errors import ForbiddenError
from app.core.flags import publish_enabled, v2_feature_on
from app.core.rbac import Principal
from app.services import health_fix_requests as fixes
from app.services import tenant_create, tenants

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
Claims = Annotated[JWTClaims, Depends(access_claims)]


def capabilities_out(tenant_id: UUID, *, fix_engine: bool = False) -> TenantCapabilitiesOut:
    """The deployment's switches, read the way the services read them; a V2 switch for
    `tenant_id` (its pilot scope). `fix_engine` is the fix routes' `propose_fix` lookup
    (`capabilities_for` makes it); a fix can run only when Listing Health and the fixes switch
    `LISTING_HEALTH_FIXES_ENABLED` are on for the tenant too."""
    s = get_settings()
    # Catalog import, monitoring, adopt, keywords and competitors run only on top of Listing Health
    # (the v2-1, v2-4, v2-5 and v2-6 gate rule), so their capabilities are true only when Listing
    # Health is on for the tenant too.
    listing_health = v2_feature_on("LISTING_HEALTH_ENABLED", tenant_id, s)
    return TenantCapabilitiesOut(
        amazon_publishing_enabled=publish_enabled(Marketplace.AMAZON, s),
        category_suggest_enabled=s.category_suggest_enabled,
        column_map_ai_enabled=s.column_map_ai_enabled,
        photo_qa_enabled=s.photo_qa_enabled,
        category_lamps_enabled=s.category_lamps_enabled,
        size_chart_read_enabled=s.size_chart_read_enabled,
        image_edit_enabled=s.image_edit_enabled,
        sheet_photos_enabled=s.sheet_photos_enabled,
        tenant_create_enabled=s.tenant_create_enabled,
        listing_health_enabled=listing_health,
        listing_health_fixes_enabled=listing_health
        and v2_feature_on("LISTING_HEALTH_FIXES_ENABLED", tenant_id, s)
        and fix_engine,
        catalog_import_enabled=listing_health
        and v2_feature_on("CATALOG_IMPORT_ENABLED", tenant_id, s),
        monitoring_enabled=listing_health and v2_feature_on("MONITORING_ENABLED", tenant_id, s),
        listing_health_adopt_enabled=listing_health
        and v2_feature_on("LISTING_HEALTH_ADOPT_ENABLED", tenant_id, s),
        keywords_enabled=listing_health and v2_feature_on("KEYWORDS_ENABLED", tenant_id, s),
        new_categories_enabled=v2_feature_on("NEW_CATEGORIES_ENABLED", tenant_id, s),
        category_requests_enabled=v2_feature_on("CATEGORY_REQUESTS_ENABLED", tenant_id, s),
        ai_spend_view_enabled=v2_feature_on("AI_SPEND_VIEW_ENABLED", tenant_id, s),
        competitors_enabled=listing_health and v2_feature_on("COMPETITORS_ENABLED", tenant_id, s),
        # Profit stands alone (Q46), like new categories, category requests and the spend view:
        # it reads no scan, so it never waits on Listing Health.
        profit_enabled=v2_feature_on("PROFIT_ENABLED", tenant_id, s),
    )


async def capabilities_for(tenant_id: UUID) -> TenantCapabilitiesOut:
    """`capabilities_out` with the fix routes' own checks: Listing Health and the fixes switch on
    for the tenant, then the `propose_fix` lookup (off the event loop; skipped while either is
    off)."""
    on = v2_feature_on("LISTING_HEALTH_ENABLED", tenant_id, get_settings())
    on = on and fixes.fixes_switch_on(tenant_id)
    return capabilities_out(tenant_id, fix_engine=on and await fixes.fix_engine_available())


async def _out(view: tenants.TenantView) -> TenantOut:
    return TenantOut.model_validate(
        {
            "id": view.id,
            "name": view.name,
            "slug": view.slug,
            "tone": view.tone,
            "guidelines": view.guidelines,
            "glossary": view.glossary,
            "status": view.status,
            "trial_ends_at": view.trial_ends_at,
            "capabilities": await capabilities_for(view.id),
            "owner_self_approval": view.owner_self_approval,
            "auto_fix_enabled": view.auto_fix_enabled,
        }
    )


@route(router, OPS["tenants_me"])
async def tenants_me(principal: CurrentPrincipal, response: Response) -> TenantOut:
    """The brand profile of the caller's tenant (tone, guidelines, glossary), with its `ETag`."""
    view, tag = await tenants.get_profile(principal)
    response.headers["ETag"] = tag
    return await _out(view)


@route(router, OPS["tenants_me_update"])
async def tenants_me_update(
    body: TenantPatch,
    if_match: IfMatch,
    principal: CurrentPrincipal,
    claims: Claims,
    response: Response,
) -> TenantOut:
    """Update the brand profile. `If-Match` is the `ETag` from GET; a stale one is 409
    `STALE_VERSION`. A voice change (tone, guidelines, glossary) re-embeds the profile chunks.
    `owner_self_approval` (ADR-0031) needs the owner role (else 403 `PERMISSION_DENIED`), then a
    step-up like a team change (403 `MFA_STEP_UP_REQUIRED` / `MFA_ENROLLMENT_REQUIRED`).
    `auto_fix_enabled` (client item 20) follows the same rules."""
    fields = body.model_dump(include=body.model_fields_set)
    if set(fields) & set(tenants.SETTINGS):
        if principal.role not in tenants.SETTING_ROLES:
            raise ApiError(403, ErrorCode.PERMISSION_DENIED)
        await check_recent_mfa(claims, principal, otp_only=False)
    try:
        view, tag = await tenants.update_profile(principal, fields, if_match)
    except ForbiddenError:  # demoted or deactivated since the request's probe
        raise ApiError(403, ErrorCode.PERMISSION_DENIED) from None
    response.headers["ETag"] = tag
    return await _out(view)


# ADR-0032: the 403 messages say which rule refused (one code, PERMISSION_DENIED)
REFUSALS: dict[tenant_create.Refusal, str] = {
    "not_owner": "Only an owner of this brand can add another brand.",
    "suspended": "A brand you own is suspended. Contact support to add a brand.",
    "trial_cap_reached": (
        f"On a trial you can own up to {tenant_create.TRIAL_MAX_OWNED} brands. "
        "Contact support to add more."
    ),
    "cap_reached": "You own the most brands allowed. Contact support to add more.",
}


@route(router, OPS["tenants_create"])
async def tenants_create(
    body: TenantCreate,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    response: Response,
) -> TenantCreated:
    """Add another brand without a new sign-up review (ADR-0032). The caller must own the brand
    the token names (an admin there is 403), own no suspended brand, and own fewer live brands
    than the cap, 3 while none they own is `active` (403 `PERMISSION_DENIED`, the message says
    which). The new brand is a `trial` made as an approved sign-up is, with the caller as its
    owner; its trial ends with the owner's own trial while they are on one; `website` goes on its brand
    profile. Then switch to it with `POST /auth/switch-tenant`. 501 while the switch
    (`TENANT_CREATE_ENABLED`) is off. Limited per user."""
    if not get_settings().tenant_create_enabled:
        raise ApiError(501, ErrorCode.NOT_IMPLEMENTED, "Adding a brand is switched off.")
    await enforce_tenant_create_limit(principal.user_id)
    try:
        status, out = await tenant_create.create_tenant(
            principal, body.name, body.website, idempotency_key, request.url.path
        )
    except tenant_create.TenantCreateRefusedError as refused:
        raise ApiError(403, ErrorCode.PERMISSION_DENIED, REFUSALS[refused.reason]) from None
    response.status_code = status
    return TenantCreated.model_validate(out)
