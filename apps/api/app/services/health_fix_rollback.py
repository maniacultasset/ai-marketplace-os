"""`POST /listing-health/fixes/{fix_id}/rollback`: put back the text a sent fix replaced (DOC
2.13). It writes a new fix, a rollback (`listing_health.fix_rollback`), that passes the four
safety checks in its job and then waits for a person's approval; nothing is sent by itself.

`accept_rollback` has the shape of `health_fix_requests.accept_fix`: the fixes switch, admission
(the re-score is paid) and the newest health check that still holds, before the lock; then
`request_rollback` in the idempotency transaction, under the generate lock. No model writes text,
so it never asks for the engine's `propose_fix`. In order:

1. the fix, tenant-scoped (missing or foreign -> 404); the fixes switch off -> 409
   `NOT_IMPLEMENTED`; the fix not sent -> refused (`not_sent`);
2. the listing locked; paused, archived, `generating` or `created` -> the V1 codes;
3. another open fix of the listing, a rollback that waits included -> 409 `LISTING_BUSY`. The fix
   itself still `published` -> refused (`still_checking`): Kuinn waits to see it live, at most
   `verify.VERIFY_WINDOW_S` after it was sent. A listing holds one open fix
   (`uq_optimization_versions_open` counts `published`), so a rollback beside it could only start
   by ending that wait, and a rollback that is then turned down must leave the fix as it was. No
   rollback ever moves the fix it names;
4. the changes, from the stored versions (`fix_rollback.earlier_text`): already back, changed
   since, nothing there before, or locked -> refused, each with its own sentence;
5. an edit of another field that is not published yet, waiting or turned down -> 409
   `INVALID_STATUS_TRANSITION` with `EditNotPublishedError`, for any listing: a rollback on top of
   it would send that edit too, and one from the live text would drop it. A new scan never helps;
6. a health check of the live text that still holds -> else 409 `STALE_VERSION` ("scan again"):
   the re-score is compared with it. `find_scan` looks at the newest `MAX_SCANS`;
7. the rows and the job of any fix (`health_fix_requests.start_fix`)."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import UTC, datetime
from typing import Any, Final

from mkos_schemas.codes import ErrorCode

from app.core.errors import ConflictError, NotFoundError
from app.core.logging import get_logger
from app.core.rbac import Principal
from app.repositories.listing_health import SENT_FIX_STATES
from app.repositories.uow import TenantUnitOfWork, repositories_on, tenant_uow
from app.services.generation import ItemAccepted, take_slot
from app.services.health_fix_requests import (
    METHOD,
    STALE_CHECK_S,
    EditNotPublishedError,
    FixesUnavailableError,
    _base,
    _gate,
    _json,
    _listing_of,
    fixes_switch_on,
    start_fix,
)
from app.services.listing_health import report_fields as rf
from app.services.listing_health.fix_rollback import (
    RollbackRefusedError,
    earlier_report,
    earlier_text,
    unreadable,
)
from app.services.listing_health.fixes import reconcile
from app.services.listing_health.scans import live_is_base

log = get_logger(__name__)

__all__ = ["MAX_SCANS", "accept_rollback", "find_scan", "request_rollback"]

MAX_SCANS: Final = 20
STILL_CHECKING: Final = (
    "Kuinn is still checking that the marketplace shows this fix. You can put the earlier text"
    " back once that check is done."
)


async def _starts_from(uow: TenantUnitOfWork, listing: Any) -> uuid.UUID:
    """The version whose text a rollback replaces: what is live. With an edit that is not published
    it is that edit, so a field the seller changed there still reads as changed before the edit
    itself refuses the rollback. A rejected fix's version stays the current one (`live_is_base`);
    after a rejected rollback it holds the earlier text, which would read as already back."""
    live = await live_is_base(uow, listing)
    return listing.published_version_id if live else listing.current_version_id  # type: ignore[no-any-return]


async def _live_copy_read(uow: TenantUnitOfWork, listing: Any) -> bool:
    """Whether what is live is the start and Kuinn has read it: a check of our own draft then says
    nothing about a change made on the marketplace since, so a new scan is asked for instead."""
    if not await live_is_base(uow, listing):
        return False
    return await uow.listing_snapshots.latest_for_listing(listing.id) is not None


async def _fits(uow: TenantUnitOfWork, listing: Any, scan: Any) -> uuid.UUID | None:
    """The version a rollback starts from when `scan` is a finished check of its text, else None."""
    if scan.status != "succeeded" or not rf.readable_stored(scan.report):
        return None
    try:
        _listing_id, snapshot = await _listing_of(uow, scan)
        base_id = await _base(uow, listing, scan, snapshot)
    except ConflictError:
        return None
    if snapshot is None and await _live_copy_read(uow, listing):
        return None
    return base_id if base_id == await _starts_from(uow, listing) else None


async def find_scan(tenant_id: uuid.UUID, fix_id: uuid.UUID) -> uuid.UUID | None:
    """The listing's newest health check a rollback can start from (`base_scan.base_truth`, as
    the job asks again). An unknown engine version, or rules that do not load, leave the check to
    the job."""
    from app.services.listing_health.base_scan import StaleScanError, base_truth
    from app.services.rules_loader import RuleLoadError
    from app.workers.health_seam import engine_version

    engine = await asyncio.to_thread(engine_version)
    until = time.monotonic() + STALE_CHECK_S
    async with tenant_uow(tenant_id) as uow:
        fix = await uow.optimization_versions.get(fix_id)
        listing = None if fix is None else await uow.listings.get(fix.listing_id)
        if listing is None:
            return None
        scans, _more = await uow.health_scans.page(listing_id=listing.id, limit=MAX_SCANS)
        for scan in scans:
            if await _fits(uow, listing, scan) is None:
                continue
            if engine is None:
                return scan.id
            try:
                await base_truth(uow, scan, engine, request_id="fix-rollback", tenant_id=tenant_id)
            except StaleScanError as exc:
                log.info("health_fix.rollback_stale_scan", scan_id=str(scan.id), cause=exc.cause)
            except RuleLoadError:
                return scan.id
            else:
                return scan.id
            if time.monotonic() >= until:
                break
    return None


async def _start(
    uow: TenantUnitOfWork, listing: Any, scan_id: uuid.UUID | None
) -> tuple[uuid.UUID, uuid.UUID | None]:
    """(the version the rollback starts from, its health check or None)."""
    scan = None if scan_id is None else await uow.health_scans.get(scan_id)
    base_id = None if scan is None else await _fits(uow, listing, scan)
    if base_id is not None:
        return base_id, scan_id
    return await _starts_from(uow, listing), None


async def request_rollback(
    uow: TenantUnitOfWork,
    principal: Principal,
    http_key: str,
    fix_id: uuid.UUID,
    scan_id: uuid.UUID | None,
    *,
    available: bool,
) -> tuple[dict[str, Any], ItemAccepted]:
    """The 202 body and the accepted job (module docstring). `scan_id`: what `find_scan` found."""
    from app.services.generation_context import previous_listing

    fix = await uow.optimization_versions.get(fix_id)
    if fix is None:
        raise NotFoundError("fix_id")
    if not available:
        raise FixesUnavailableError
    if fix.state not in SENT_FIX_STATES:
        raise RollbackRefusedError(
            "not_sent", "This fix was not sent, so there is no earlier text to put back."
        )
    listing = await uow.listings.get_for_update(fix.listing_id)
    if listing is None:
        raise NotFoundError("fix_id")
    _gate(listing)
    await reconcile(uow, listing)
    held = await uow.optimization_versions.open_for_listing(listing.id, for_update=True)
    if held is not None and held.id == fix.id:  # read under the lock: `fix` may be older
        raise RollbackRefusedError("still_checking", STILL_CHECKING)
    if held is not None:
        raise ConflictError(ErrorCode.LISTING_BUSY, "listings")
    base_id, scan_id = await _start(uow, listing, scan_id)
    base = await uow.listing_versions.get(listing.id, base_id)
    canonical = previous_listing(listing, base)
    if base is None or canonical is None:
        raise unreadable()
    changes = await earlier_text(uow, listing, fix, canonical)
    await earlier_report(uow, fix)
    if not await live_is_base(uow, listing):
        raise EditNotPublishedError
    if scan_id is None:
        raise ConflictError(ErrorCode.STALE_VERSION, "fix_id")
    view, accepted = await start_fix(
        uow,
        principal,
        http_key,
        listing,
        base,
        scan_id,
        targets=[c.field_path for c in changes],
        undone=fix,
    )
    log.info("health_fix.rollback_requested", fix_id=str(view["id"]), undone_fix_id=str(fix.id))
    return {"fix": view, "asks": [], "skipped": []}, accepted


async def accept_rollback(
    principal: Principal, key: str, path: str, fix_id: uuid.UUID
) -> dict[str, Any]:
    """Idempotent 202 (module docstring)."""
    from app.services.budget import admit, refuse
    from app.services.idempotency import idempotent

    now = datetime.now(UTC)
    available = fixes_switch_on(principal.tenant_id)
    refusal = await admit(principal.tenant_id, now) if available else None
    scan_id = None
    if available and refusal is None:
        scan_id = await find_scan(principal.tenant_id, fix_id)

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        if available:
            refuse(refusal, now)
            await uow.job_runs.lock_generate_enqueue()
        body, accepted = await request_rollback(
            uow, principal, key, fix_id, scan_id, available=available
        )
        await take_slot(uow, accepted)
        return 202, json.loads(json.dumps(body, default=_json))

    _status, stored = await idempotent(principal, key, METHOD, path, b"", handler)
    return stored
