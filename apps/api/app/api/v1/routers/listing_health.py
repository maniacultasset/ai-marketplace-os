"""Listing Health routes (V2): the seven `/listing-health/*` ops with their final shapes.

v2-3 (M4-02) builds the three scan ops; the snapshot list (v2-1), the fixes and the adopt (v2-5)
answer 501 `NOT_IMPLEMENTED` until their owner steps build them, after the role check.

The scan ops answer 501 while Listing Health is off for the caller's tenant: every one asks
`v2_feature_on("LISTING_HEALTH_ENABLED", principal.tenant_id, settings)`, never the setting
itself (the string `off` is truthy).
- `POST /listing-health/scans` (202, Idempotency-Key): scan one listing or a selection; a daily
  scan cap or the live-scan backlog is 429 `BUDGET_EXCEEDED`, more than 200 targets 422
  `BATCH_TOO_LARGE`, a foreign or missing id 404.
- `GET /listing-health/scans`: finished scans, newest first (`listing_id` also lists its
  snapshots' scans).
- `GET /listing-health/scans/{scan_id}`: one scan; a queued or running scan comes from its job,
  a finished one from its row (`report` when `succeeded`, `error_code` when `failed`).
Routes import no `sqlalchemy` or `app.db`; domain errors render through the shared handlers."""

from __future__ import annotations

from typing import Annotated, Final, NoReturn
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from mkos_schemas.codes import ErrorCode

from app.api.errors import ApiError, NotImplementedYet
from app.api.pagination import PageInfo, PageParams, encode_cursor
from app.api.v1.deps import IdempotencyKey, get_current_principal
from app.api.v1.schemas.listing_health import (
    HealthFixIn,
    HealthScanBatchOut,
    HealthScanCreateIn,
    HealthScanOut,
    HealthScanPage,
    HealthScanSummaryOut,
)
from app.api.v1.surface import OPS, route, stub
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.rbac import Principal
from app.services import health_scan_requests as scans
from app.services.budget import BudgetExceededError, CreditPausedError
from app.services.listing_health.scans import ScanTargetIn

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
FLAG: Final = "LISTING_HEALTH_ENABLED"


def _gate(principal: Principal, op_id: str) -> None:
    if not v2_feature_on(FLAG, principal.tenant_id, get_settings()):
        raise NotImplementedYet(op_id)


@route(router, OPS["listing_health_scans_create"])
async def listing_health_scans_create(
    body: HealthScanCreateIn,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    response: Response,
) -> HealthScanBatchOut:
    """Scan one listing or a selection (up to 200). A Kuinn listing is scanned as its latest
    marketplace snapshot when it has one, else as its current draft. 202 names one scan per
    target, in request order (`queued`; a scan already queued or running for a target is
    returned, not queued again). Poll `GET /listing-health/scans/{scan_id}`."""
    _gate(principal, "listing_health_scans_create")
    targets = [ScanTargetIn(t.listing_id, t.snapshot_id) for t in body.targets]
    try:
        status, out = await scans.request(
            principal,
            targets,
            idempotency_key,
            request.url.path,
            scans.payload_bytes(targets),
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
    return HealthScanBatchOut.model_validate(out)


@route(router, OPS["listing_health_scans_list"])
async def listing_health_scans_list(
    principal: CurrentPrincipal,
    page: Annotated[PageParams, Depends()],
    listing_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
) -> HealthScanPage:
    """Finished scans, newest first; `listing_id` also lists the scans of its snapshots. A scan
    still queued or running is read with `GET /listing-health/scans/{scan_id}`."""
    _gate(principal, "listing_health_scans_list")
    rows, more = await scans.page(
        principal,
        listing_id=listing_id,
        snapshot_id=snapshot_id,
        after=page.after,
        limit=page.limit,
    )
    data = [HealthScanSummaryOut.model_validate(r) for r in rows]
    cursor = encode_cursor(data[-1].created_at, data[-1].id) if more and data else None
    return HealthScanPage(
        data=data, page=PageInfo(next_cursor=cursor, has_more=more, limit=page.limit)
    )


@route(router, OPS["listing_health_scans_get"])
async def listing_health_scans_get(scan_id: UUID, principal: CurrentPrincipal) -> HealthScanOut:
    """One scan and, once `succeeded`, its health report (`agent_runs` left out)."""
    _gate(principal, "listing_health_scans_get")
    return HealthScanOut.model_validate(await scans.get(principal, scan_id))


@route(router, OPS["listing_health_scans_fix"])
@stub
async def listing_health_scans_fix(
    scan_id: UUID,
    idempotency_key: IdempotencyKey,
    body: Annotated[HealthFixIn | None, Body()] = None,
) -> NoReturn:
    """Fix a scan's issues; a human approves every change (v2-5)."""
    raise NotImplementedYet("listing_health_scans_fix")


@route(router, OPS["listing_health_snapshots_list"])
@stub
async def listing_health_snapshots_list(page: Annotated[PageParams, Depends()]) -> NoReturn:
    """The latest read of each live or imported marketplace listing (v2-1)."""
    raise NotImplementedYet("listing_health_snapshots_list")


@route(router, OPS["listing_health_snapshots_adopt"])
@stub
async def listing_health_snapshots_adopt(
    snapshot_id: UUID, idempotency_key: IdempotencyKey
) -> NoReturn:
    """Bring a marketplace listing into Kuinn (v2-5)."""
    raise NotImplementedYet("listing_health_snapshots_adopt")


@route(router, OPS["listing_health_fixes_get"])
@stub
async def listing_health_fixes_get(fix_id: UUID) -> NoReturn:
    """One fix and its before, after and verify scores (v2-5)."""
    raise NotImplementedYet("listing_health_fixes_get")
