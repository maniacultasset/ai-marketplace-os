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
v2-5 (M5-02) builds the fix request and the fix read, behind the same switch:
- `POST /listing-health/scans/{scan_id}/fix` (202, Idempotency-Key): a fix of a Kuinn listing's
  scan; 404 an unknown or foreign scan; 409 `LISTING_NOT_IN_KUINN`, `STALE_VERSION`,
  `LISTING_BUSY` and the V1 listing refusals; 422 an unknown issue key, or "Nothing in this
  report can be fixed." (`VALIDATION_FAILED` at `issue_keys`, the same text as the message);
  429/503 the AI admission; 409 `NOT_IMPLEMENTED` "Fixes are not available yet." when the
  installed pipeline has no `propose_fix` (after the scan's 404, before admission; nothing is
  written): a routine answer, so a 4xx, never a 5xx.
- `GET /listing-health/fixes/{fix_id}`: one fix; 404 an unknown or foreign fix.
- `GET /listing-health/fixes`: fixes, newest first, by `listing_id` and `state`.
Week 1 v1.1 (M5-02, DOC 2.13) adds the fix history, behind the same switch:
- `GET /listing-health/fixes/{fix_id}/history`: one fix's events, oldest first (state moves,
  the request, each safety-check round with its reasons, seller edits, feedback); 404 an unknown
  or foreign fix.
- `GET /listing-health/listings/{listing_id}/fix-history`: every fix event of one listing;
  404 an unknown or foreign listing.
W1 audit P0-3 adds the staff snapshot refresh, behind the same switch:
- `POST /listing-health/listings/{listing_id}/refresh-snapshot` (202, Idempotency-Key; platform
  admins only, in the caller's own tenant): one manual scan of the published listing's latest
  snapshot, so the scan job reads the live listing first and records it (origin
  `scan_refresh`); 404 an unknown or foreign listing; 409 `INVALID_STATUS_TRANSITION` a listing
  that is not published (or is paused or archived) or has no snapshot yet; 429/503 the scan
  admission; 501 also while `HEALTH_SCAN_FRESH_READ_ENABLED` is off (the read would not run).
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
    HealthFixAcceptedOut,
    HealthFixHistoryOut,
    HealthFixIn,
    HealthFixOut,
    HealthFixPage,
    HealthFixState,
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
from app.services import health_fix_requests as fixes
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
async def listing_health_scans_fix(
    scan_id: UUID,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    body: Annotated[HealthFixIn | None, Body()] = None,
) -> HealthFixAcceptedOut:
    """Fix a scan's issues (v2-5). Kuinn rewrites only the fields the chosen issues name (no
    body: every critical, high and medium issue) into a new version, which a second person
    approves before anything is published; an issue only the seller can answer becomes a
    question. 202 names the fix (`proposed`; null when only questions were asked), the questions
    and the skipped issues. Poll `GET /listing-health/fixes/{fix_id}`."""
    _gate(principal, "listing_health_scans_fix")
    keys = None if body is None else body.issue_keys
    try:
        out = await fixes.accept_fix(principal, idempotency_key, request.url.path, scan_id, keys)
    except BudgetExceededError as exc:
        raise ApiError(
            429,
            ErrorCode.BUDGET_EXCEEDED,
            exc.message,
            headers={"Retry-After": str(exc.retry_after_s)},
        ) from None
    except CreditPausedError as exc:
        raise ApiError(503, exc.code, exc.message) from None
    except fixes.FixesUnavailableError as exc:
        raise ApiError(409, exc.code, exc.message) from None
    except fixes.NothingToFixError as exc:
        details = [{"loc": ["body", exc.field], "msg": exc.message}]
        raise ApiError(422, exc.code, exc.message, details=details) from None
    return HealthFixAcceptedOut.model_validate(out)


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
async def listing_health_fixes_get(fix_id: UUID, principal: CurrentPrincipal) -> HealthFixOut:
    """One fix: its state (`proposed`, `approved`, `rejected`, `published`, `verified_live` or
    `verify_failed`), its versions, and its before, after and verify scores (v2-5)."""
    _gate(principal, "listing_health_fixes_get")
    return HealthFixOut.model_validate(await fixes.get_fix(principal, fix_id))


@route(router, OPS["listing_health_fixes_list"])
async def listing_health_fixes_list(
    principal: CurrentPrincipal,
    page: Annotated[PageParams, Depends()],
    listing_id: Annotated[UUID | None, Query()] = None,
    state: Annotated[HealthFixState | None, Query()] = None,
) -> HealthFixPage:
    """Fixes, newest first, of one listing (`listing_id`) and in one state (`state`) when
    given (v2-5)."""
    _gate(principal, "listing_health_fixes_list")
    rows, more = await fixes.page_fixes(
        principal, listing_id=listing_id, state=state, after=page.after, limit=page.limit
    )
    data = [HealthFixOut.model_validate(r) for r in rows]
    cursor = encode_cursor(data[-1].proposed_at, data[-1].id) if more and data else None
    return HealthFixPage(
        data=data, page=PageInfo(next_cursor=cursor, has_more=more, limit=page.limit)
    )


@route(router, OPS["listing_health_fix_history"])
async def listing_health_fix_history(
    fix_id: UUID, principal: CurrentPrincipal
) -> HealthFixHistoryOut:
    """One fix's history, oldest first: every state move, the request, each safety-check round
    (its four checks and why one failed), seller edits and rejection feedback."""
    _gate(principal, "listing_health_fix_history")
    return HealthFixHistoryOut.model_validate(await fixes.fix_history(principal, fix_id))


@route(router, OPS["listing_health_listing_fix_history"])
async def listing_health_listing_fix_history(
    listing_id: UUID, principal: CurrentPrincipal
) -> HealthFixHistoryOut:
    """Every fix event of one listing, oldest first (the newest 500)."""
    _gate(principal, "listing_health_listing_fix_history")
    return HealthFixHistoryOut.model_validate(
        await fixes.listing_fix_history(principal, listing_id)
    )


@route(router, OPS["listing_health_listings_refresh_snapshot"])
async def listing_health_listings_refresh_snapshot(
    listing_id: UUID,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    response: Response,
) -> HealthScanSummaryOut:
    """Staff: read a published listing again from the marketplace now. Queues one manual scan of
    its latest snapshot; the scan reads the live listing first and stores what it read when it
    changed. 202 names the scan (one already queued or running is returned, not queued again).
    Poll `GET /listing-health/scans/{scan_id}`."""
    _gate(principal, "listing_health_listings_refresh_snapshot")
    if not get_settings().health_scan_fresh_read_enabled:
        raise NotImplementedYet("listing_health_listings_refresh_snapshot")
    try:
        status, out = await scans.refresh(principal, listing_id, idempotency_key, request.url.path)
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
    return HealthScanSummaryOut.model_validate(out)
