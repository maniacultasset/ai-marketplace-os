"""Listing Health routes (V2): the `/listing-health/*` ops with their final shapes.

v2-3 (M4-02) builds the three scan ops. v2-1 Week 2 builds the snapshot list:
- `GET /listing-health/snapshots`: the latest read of each (account, SKU), filtered by
  `marketplace_account_id`, `in_kuinn` and `suppressed` after the latest is picked, keyset on
  (account, SKU); no raw `attributes`, `issues`, `offers` or `changes`.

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
  429/503 the AI admission; 409 `NOT_IMPLEMENTED` "Fixes are not available yet." when
  `LISTING_HEALTH_FIXES_ENABLED` is off for the caller's tenant or the installed pipeline has no
  `propose_fix` (after the scan's 404, before admission; nothing is written): a routine answer,
  so a 4xx, never a 5xx.
- `GET /listing-health/fixes/{fix_id}`: one fix; 404 an unknown or foreign fix.
- `GET /listing-health/fixes`: fixes, newest first, by `listing_id` and `state`.
v2-5 Week 2 (W2-C) adds bulk "fix selected", behind the same switch:
- `POST /listing-health/fixes` (202, Idempotency-Key): up to 200 scans, each answered in the 202
  with its fix and job or its own refusal code (a foreign or missing scan is that item's
  `NOT_FOUND`); more than 200 items 422 `BATCH_TOO_LARGE`; 409 `NOT_IMPLEMENTED` "Fixes are not
  available yet." for the whole request while the fixes switch is off for the tenant or the
  installed pipeline has no `propose_fix` (the single fix's refusal, before admission, nothing
  written); 429/503 the AI admission for every
  item.
DOC 2.13 adds the rollback, behind the same switch:
- `POST /listing-health/fixes/{fix_id}/rollback` (202, Idempotency-Key): a new fix that puts back
  the text a sent fix replaced; 404 an unknown or foreign fix; 409 `INVALID_STATUS_TRANSITION`
  with why it cannot start, `STALE_VERSION`, `LISTING_BUSY`, the V1 listing refusals, and
  `NOT_IMPLEMENTED` while the fixes switch is off for the tenant (it needs no `propose_fix`);
  429/503 the AI admission (the re-score is paid).
Week 1 v1.1 (M5-02, DOC 2.13) adds the fix history, behind the same switch:
- `GET /listing-health/fixes/{fix_id}/history`: one fix's events, oldest first (state moves,
  the request, each safety-check round with its reasons, seller edits, feedback); 404 an unknown
  or foreign fix.
- `GET /listing-health/listings/{listing_id}/fix-history`: every fix event of one listing;
  404 an unknown or foreign listing.
W1 audit P0-3 adds the staff snapshot refresh, behind the same switch:
- `POST /listing-health/listings/{listing_id}/refresh-snapshot` (202, Idempotency-Key; platform
  admins only, in the caller's own tenant): one manual scan of the listing's latest
  snapshot, so the scan job reads the live listing first and records it (origin
  `scan_refresh`); 404 an unknown or foreign listing; 409 `INVALID_STATUS_TRANSITION` a listing
  that is neither published nor blocked because the marketplace removed it (or is paused or
  archived), or has no snapshot yet; 429/503 the scan
  admission; 501 also while `HEALTH_SCAN_FRESH_READ_ENABLED` is off (the read would not run).
v2-5 Week 2 (W2-B) adds Bring into Kuinn, behind `LISTING_HEALTH_ADOPT_ENABLED` **and**
`LISTING_HEALTH_ENABLED` for the caller's tenant (no other path reads the adopt switch):
- `POST /listing-health/snapshots/{snapshot_id}/adopt` (201, Idempotency-Key; `product:import`):
  a standalone marketplace listing becomes a Kuinn product and listing (`AdoptOut`); 200
  `created` false when the SKU is already a Kuinn listing on the account; 404 an unknown or
  foreign snapshot; 409 `STALE_VERSION` (a newer, different read exists), `SKU_CONFLICT`,
  `IDEMPOTENCY_KEY_REUSED`; 422 `VALIDATION_FAILED` (a variation parent or child, an inactive
  seller account, text Kuinn cannot hold) or `CATEGORY_NOT_MAPPED`.
v2-1 Week 2 (BE-05) adds the catalog import, behind `CATALOG_IMPORT_ENABLED` **and**
`LISTING_HEALTH_ENABLED` for the caller's tenant:
- `POST /listing-health/catalog-imports` (202, Idempotency-Key): read the account's existing
  Amazon listings into Listing Health (`JobAccepted`; poll `GET /jobs/{job_id}`); 404 an unknown
  or foreign account; 422 a Flipkart account; 409 `AUTH_EXPIRED` an account that must
  reconnect; an import already queued or running for the account is returned, not queued
  again; 429 `RATE_LIMITED` (with `Retry-After`) within 24 h of the account's last succeeded
  import.
Routes import no `sqlalchemy` or `app.db`; domain errors render through the shared handlers."""

from __future__ import annotations

from typing import Annotated, Final
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from mkos_schemas.codes import ErrorCode
from mkos_schemas.jobs import JobAccepted

from app.api.errors import ApiError, NotImplementedYet
from app.api.pagination import (
    PageInfo,
    PageParams,
    TaggedPageParams,
    decode_sku_cursor,
    encode_cursor,
    encode_sku_cursor,
)
from app.api.v1.deps import IdempotencyKey, get_current_principal
from app.api.v1.schemas.listing_health import (
    AdoptOut,
    CatalogImportIn,
    HealthFixAcceptedOut,
    HealthFixBatchIn,
    HealthFixBatchOut,
    HealthFixDetailOut,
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
    ListingSnapshotOut,
    ListingSnapshotPage,
)
from app.api.v1.surface import OPS, route
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.rbac import Principal
from app.services import catalog_imports
from app.services import health_adopt as adopt
from app.services import health_fix_requests as fixes
from app.services import health_fix_rollback as rollback
from app.services import health_scan_requests as scans
from app.services.budget import BudgetExceededError, CreditPausedError
from app.services.listing_health import snapshot_list
from app.services.listing_health.fix_rollback import RollbackRefusedError
from app.services.listing_health.scans import ScanTargetIn

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
FLAG: Final = "LISTING_HEALTH_ENABLED"
CATALOG_FLAG: Final = "CATALOG_IMPORT_ENABLED"
ADOPT_FLAG: Final = "LISTING_HEALTH_ADOPT_ENABLED"
# Smaller body caps for the two list posts (413 before parsing). Each sits well above the largest
# body the service accepts: 200 scan targets are about 12 KB; 200 fix items with 50 keys of 120
# characters each are about 1.25 MB.
SCANS_PATH: Final = "/listing-health/scans"
SCANS_MAX_BODY_BYTES: Final = 262_144
FIXES_PATH: Final = "/listing-health/fixes"
FIXES_MAX_BODY_BYTES: Final = 2_097_152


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
    body: every critical, high and medium issue) into a new version that waits for a person's
    approval before anything is published (an owner of a self-approve brand may approve their
    own); an issue only the seller can answer becomes a question. 202 names the fix (`proposed`;
    null when only questions were asked), the questions and the skipped issues. Poll
    `GET /listing-health/fixes/{fix_id}`."""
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
    except fixes.EditNotPublishedError as exc:
        details = [{"loc": list(exc.loc), "msg": exc.message}]
        raise ApiError(409, exc.code, exc.message, details=details) from None
    except fixes.NothingToFixError as exc:
        details = [{"loc": ["body", exc.field], "msg": exc.message}]
        raise ApiError(422, exc.code, exc.message, details=details) from None
    return HealthFixAcceptedOut.model_validate(out)


@route(router, OPS["listing_health_fixes_rollback"])
async def listing_health_fixes_rollback(
    fix_id: UUID,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> HealthFixAcceptedOut:
    """Put back the text a sent fix replaced (`verified_live` or `verify_failed`; a `published`
    one is refused until Kuinn's check that it is live ends, at most 72 hours after it was sent).
    It writes a new fix from the stored earlier text, with no AI writing: the same four safety
    checks run, then it waits for a person's approval before anything is published (an owner of
    a self-approve brand may approve their own). A lower score, or a problem the earlier text
    already had, is reported and does not stop it. 202 names the new fix (`rollback_of`); poll
    `GET /listing-health/fixes/{fix_id}`. 409 `INVALID_STATUS_TRANSITION` says why it cannot
    start (`details.loc`: `fix`, then `not_sent`, `still_checking`, `already_back`,
    `text_changed`, `was_empty`, `locked` or `unreadable`; or `listing`, `unpublished_edit`: the
    listing's newest version is not published yet, and a new scan does not help);
    `STALE_VERSION`: scan the listing again first. The fix it names never changes state."""
    _gate(principal, "listing_health_fixes_rollback")
    try:
        out = await rollback.accept_rollback(principal, idempotency_key, request.url.path, fix_id)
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
    except (RollbackRefusedError, fixes.EditNotPublishedError) as exc:
        details = [{"loc": list(exc.loc), "msg": exc.message}]
        raise ApiError(409, exc.code, exc.message, details=details) from None
    return HealthFixAcceptedOut.model_validate(out)


@route(router, OPS["listing_health_fixes_create"])
async def listing_health_fixes_create(
    body: HealthFixBatchIn,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> HealthFixBatchOut:
    """Fix the issues of many scans at once (v2-5, "Fix selected"). Each item is one fix request
    with the single fix's rules, answered in request order with its fix and job, or with the code
    that refused it (`NOT_FOUND`, `LISTING_NOT_IN_KUINN`, `STALE_VERSION`, `LISTING_BUSY`, ...);
    a later scan of a listing an earlier item already took (a fix or questions) is
    `LISTING_BUSY`; a refused item takes nothing. Every drafted version waits for a
    person's approval before anything is published (an owner of a self-approve brand may approve
    their own)."""
    _gate(principal, "listing_health_fixes_create")
    items = [
        fixes.FixItemIn(i.scan_id, None if i.issue_keys is None else tuple(i.issue_keys))
        for i in body.items
    ]
    try:
        out = await fixes.accept_fixes(principal, idempotency_key, request.url.path, items)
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
    return HealthFixBatchOut.model_validate(out)


@route(router, OPS["listing_health_snapshots_list"])
async def listing_health_snapshots_list(
    principal: CurrentPrincipal,
    page: Annotated[TaggedPageParams, Depends()],
    marketplace_account_id: Annotated[UUID | None, Query()] = None,
    in_kuinn: Annotated[bool | None, Query()] = None,
    suppressed: Annotated[bool | None, Query()] = None,
) -> ListingSnapshotPage:
    """The latest read of each live or imported marketplace listing, one per account and SKU,
    ordered by account then SKU. `in_kuinn` keeps the SKUs that are (or are not) items of a
    Kuinn listing; `suppressed` filters on the newest read only, so a listing suppressed once
    and live again is not listed as suppressed. No raw marketplace payload is returned."""
    _gate(principal, "listing_health_snapshots_list")
    after = decode_sku_cursor(page.cursor) if page.cursor is not None else None
    rows, more = await snapshot_list.page(
        principal,
        account_id=marketplace_account_id,
        in_kuinn=in_kuinn,
        suppressed=suppressed,
        after=after,
        limit=page.limit,
    )
    data = [ListingSnapshotOut.model_validate(r) for r in rows]
    last = data[-1] if data else None
    cursor = (
        encode_sku_cursor(last.marketplace_account_id, last.seller_sku) if more and last else None
    )
    return ListingSnapshotPage(
        data=data, page=PageInfo(next_cursor=cursor, has_more=more, limit=page.limit)
    )


@route(router, OPS["listing_health_catalog_imports_create"])
async def listing_health_catalog_imports_create(
    body: CatalogImportIn,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    response: Response,
) -> JobAccepted:
    """Read the account's existing Amazon listings into Listing Health: one job lists the
    seller's catalog and stores the latest read of each listing (a snapshot), including the
    listings Kuinn did not create. Nothing is changed on Amazon. 202 names the job (an import
    already queued or running for the account is returned). Poll `GET /jobs/{job_id}`."""
    settings = get_settings()
    if not (
        v2_feature_on(FLAG, principal.tenant_id, settings)
        and v2_feature_on(CATALOG_FLAG, principal.tenant_id, settings)
    ):
        raise NotImplementedYet("listing_health_catalog_imports_create")
    status, out = await catalog_imports.start_catalog_import(
        principal,
        body.marketplace_account_id,
        idempotency_key,
        request.url.path,
        body.model_dump_json().encode("utf-8"),
    )
    response.status_code = status
    return JobAccepted.model_validate(out)


@route(router, OPS["listing_health_snapshots_adopt"])
async def listing_health_snapshots_adopt(
    snapshot_id: UUID,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    response: Response,
) -> AdoptOut:
    """Bring a marketplace listing into Kuinn (v2-5): a standalone listing Kuinn did not create
    becomes a Kuinn product and listing with its live text as version 1, so Listing Health can
    fix it. Nothing is sent to the marketplace. 201 names the new product, listing and version;
    200 (`created` false) when the SKU is already a Kuinn listing on the same seller account.
    A later fix drafts a version that waits for a person's approval (an owner of a self-approve
    brand may approve their own) and is sent as a text-only update: never images, price or
    seller facts."""
    settings = get_settings()
    if not (
        v2_feature_on(FLAG, principal.tenant_id, settings)
        and v2_feature_on(ADOPT_FLAG, principal.tenant_id, settings)
    ):
        raise NotImplementedYet("listing_health_snapshots_adopt")
    status, out = await adopt.accept_adopt(
        principal, idempotency_key, request.url.path, snapshot_id
    )
    response.status_code = status
    return AdoptOut.model_validate(out)


@route(router, OPS["listing_health_fixes_get"])
async def listing_health_fixes_get(fix_id: UUID, principal: CurrentPrincipal) -> HealthFixDetailOut:
    """One fix: its state (`proposed`, `approved`, `rejected`, `published`, `verified_live` or
    `verify_failed`), its versions, its before, after and verify scores (v2-5), and the old and
    new text of each changed field (`changes`)."""
    _gate(principal, "listing_health_fixes_get")
    return HealthFixDetailOut.model_validate(await fixes.get_fix(principal, fix_id))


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
