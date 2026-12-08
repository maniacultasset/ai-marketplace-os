"""Marketplace accounts and OAuth (owner step S15): connect, the callback, confirm, the list and
revoke. The routes map requests onto `app.services.marketplaces` and its views onto the API models.

The callback is public: the tenant comes only from the server-side `oauth_states` row, consumed
once. It answers `303 See Other` to the dashboard's fixed route with only an opaque single-use
`pending` handle; the authenticated confirm binds the account to the user who started the flow.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from fastapi import Path as PathParam
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ADAPTER_MARKETPLACES, Marketplace

from app.api.errors import ApiError, NotImplementedYet
from app.api.pagination import PageInfo, PageParams, encode_cursor
from app.api.v1.deps import get_current_principal
from app.api.v1.schemas.marketplaces import (
    CALLBACK_LOCATION_TEMPLATE,
    OAUTH_PARAM_MAX,
    SELLER_ID_PATTERN,
    ConnectConfirmRequest,
    ConnectOut,
    ConnectRequest,
    MarketplaceAccountOut,
    MarketplaceAccountPage,
)
from app.api.v1.surface import OPS, route
from app.core.config import get_settings
from app.core.errors import ConflictError
from app.core.flags import account_marketplace, publish_enabled
from app.core.rbac import Principal
from app.services import marketplaces as service

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
NO_STORE = "no-store"
OAuthParam = Annotated[str, Query(min_length=1, max_length=OAUTH_PARAM_MAX)]
OptionalOAuthParam = Annotated[str | None, Query(min_length=1, max_length=OAUTH_PARAM_MAX)]
SellerParam = Annotated[str | None, Query(pattern=SELLER_ID_PATTERN)]


def account_out(view: service.AccountView) -> MarketplaceAccountOut:
    """A DB-sourced row is built, not validated (the DB CHECKs are the read-side truth). The
    region is the stored one, else the deployment's marketplace's (Chrome pass 2: "—")."""
    settings = get_settings()
    marketplace_id, region = account_marketplace(view.marketplace, settings)
    return MarketplaceAccountOut.model_construct(
        id=view.id,
        marketplace=Marketplace(view.marketplace),
        seller_id=view.seller_id,
        region=view.region or region,
        marketplace_id=marketplace_id,
        status=view.status,
        needs_reconnect_since=view.needs_reconnect_since,
        expires_at=view.expires_at,
        created_at=view.created_at,
        publishing_enabled=publish_enabled(view.marketplace, settings),
    )


def _one_code(code: str | None, spapi_oauth_code: str | None) -> str:
    """Flipkart returns `code`, Amazon `spapi_oauth_code`: exactly one, else 422."""
    if (code is None) == (spapi_oauth_code is None):
        raise ApiError(
            422,
            ErrorCode.VALIDATION_FAILED,
            details=[
                {"loc": ["query", "code"], "msg": "Send exactly one of code or spapi_oauth_code."}
            ],
        )
    return code if code is not None else spapi_oauth_code  # type: ignore[return-value]


@route(router, OPS["marketplaces_connect"])
async def marketplaces_connect(
    body: ConnectRequest, principal: CurrentPrincipal, response: Response
) -> ConnectOut:
    """Start OAuth for a marketplace: returns the consent URL (owner or admin). A marketplace
    that is not configured here answers 501 NOT_IMPLEMENTED and writes nothing."""
    try:
        url = await service.start_connect(principal, body.marketplace.value)
    except service.MarketplaceNotConfiguredError:
        raise NotImplementedYet("marketplaces_connect") from None
    response.headers["Cache-Control"] = NO_STORE
    return ConnectOut(authorize_url=url)


@route(router, OPS["marketplaces_callback"])
async def marketplaces_callback(
    marketplace: Annotated[Marketplace, PathParam()],
    state: OAuthParam,
    code: OptionalOAuthParam = None,
    spapi_oauth_code: OptionalOAuthParam = None,
    selling_partner_id: SellerParam = None,
) -> Response:
    """OAuth return (no JWT). Flipkart sends `code`; Amazon sends `spapi_oauth_code` and
    `selling_partner_id`. A forged, expired or replayed `state`, or a path marketplace that is not
    the state's, is 409 OAUTH_STATE_INVALID. The answer is a 303 to the dashboard's fixed route
    carrying only an opaque single-use `pending` handle."""
    if marketplace not in ADAPTER_MARKETPLACES:  # v1.1: no state is ever issued for one
        raise ApiError(409, ErrorCode.OAUTH_STATE_INVALID)
    the_code = _one_code(code, spapi_oauth_code)
    try:
        handle = await service.complete_callback(
            marketplace.value,
            state=state,
            code=the_code,
            selling_partner_id=selling_partner_id,
        )
    except service.MarketplaceNotConfiguredError:
        raise NotImplementedYet("marketplaces_callback") from None
    except service.MarketplaceUnavailableError:
        raise ApiError(503, ErrorCode.MARKETPLACE_UNAVAILABLE) from None
    except service.MarketplaceUnknownError:
        raise ApiError(502, ErrorCode.MARKETPLACE_UNKNOWN_ERROR) from None
    except service.SellerUnverifiedError:  # V1 hardening #11: the declared 409, its own message
        raise ApiError(
            409, ErrorCode.OAUTH_STATE_INVALID, message=service.SELLER_UNVERIFIED_MESSAGE
        ) from None
    location = get_settings().dashboard_base_url + CALLBACK_LOCATION_TEMPLATE.format(pending=handle)
    return Response(
        status_code=303,
        headers={"Location": location, "Cache-Control": NO_STORE, "Referrer-Policy": "no-referrer"},
    )


@route(router, OPS["marketplaces_accounts"])
async def marketplaces_accounts(
    page: Annotated[PageParams, Depends()], principal: CurrentPrincipal
) -> MarketplaceAccountPage:
    """Connected marketplace accounts and their connection health (`status`: `active`,
    `needs_reconnect` or `revoked`), newest first. No credential is returned."""
    views, has_more = await service.list_accounts(principal, limit=page.limit, after=page.after)
    last = views[-1] if views else None
    next_cursor = encode_cursor(last.created_at, last.id) if has_more and last else None
    return MarketplaceAccountPage(
        data=[account_out(v) for v in views],
        page=PageInfo(next_cursor=next_cursor, has_more=has_more, limit=page.limit),
    )


@route(router, OPS["marketplaces_connect_confirm"])
async def marketplaces_connect_confirm(
    body: ConnectConfirmRequest, principal: CurrentPrincipal
) -> MarketplaceAccountOut:
    """Confirm the pending connection named by the callback's `pending` handle (owner or admin).
    Only the user who started the flow, in its tenant, can confirm it; an unknown, used, expired
    or foreign handle is 409 OAUTH_STATE_INVALID. A seller account already live (in this tenant
    under another seller, or in any other tenant) is 409 MARKETPLACE_ACCOUNT_CONFLICT: revoke it
    first."""
    try:
        view = await service.confirm(principal, body.pending)
    except ConflictError as exc:
        if exc.code is not ErrorCode.MARKETPLACE_ACCOUNT_CONFLICT:
            raise
        raise ApiError(409, exc.code, service.SELLER_CONFLICT_MESSAGE) from None
    return account_out(view)


@route(router, OPS["marketplaces_accounts_revoke"])
async def marketplaces_accounts_revoke(
    account_id: Annotated[UUID, PathParam()], principal: CurrentPrincipal
) -> MarketplaceAccountOut:
    """Revoke a marketplace connection (owner or admin). This deletes the stored tokens only: the
    app stays authorized at the marketplace until the brand removes it in Seller Central (Amazon)
    or the Flipkart seller dashboard. Revoking an already revoked account returns it unchanged."""
    return account_out(await service.revoke(principal, account_id))
