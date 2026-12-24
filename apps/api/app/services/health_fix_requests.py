"""`POST /listing-health/scans/{scan_id}/fix` and the fix reads (v2-5 T15, T16, T32; PLAN AC6,
AC15, AC16; D11, D16, D22, D23, CD11, B11, B14).

`accept_fix` first asks whether a fix can run for the caller's tenant (`fixes_available`): the
switch `LISTING_HEALTH_FIXES_ENABLED` for the tenant (`v2_feature_on`, its pilot scope; off skips
the engine lookup), then whether the installed pipeline has `propose_fix`
(`fix_seam.propose_fix_available`, the job's own lookup, once per process and off the event
loop). When either is missing, the request skips admission, and inside the idempotency transaction it
reads only the scan, tenant-scoped (missing -> 404, on any pipeline, so a foreign scan reads as
missing whatever is installed), then refuses with 409 `NOT_IMPLEMENTED` "Fixes are not available
yet." (`FixesUnavailableError`): before the AI admission refusal and before the tenant generate
lock is taken, and before the listing is read, locked or written. The transaction rolls back, so
no idempotency key, question, fix row, job or audit row is kept, and the listing keeps its
status, reason and approval.

Otherwise `request_fix` runs in that transaction, after the admission refusal (429/503) and
under `lock_generate_enqueue` (the V1 regenerate lock):

1. the scan, tenant-scoped (missing -> 404); `available` False -> the refusal above (a direct
   caller states it); the scan not `succeeded` -> 409 `STALE_VERSION`;
2. its listing: a draft scan's own; a snapshot scan's Kuinn listing (`listing_id`, else the
   SKU's listing on the account), on the same seller account (B14); none -> 409
   `LISTING_NOT_IN_KUINN`;
3. the listing locked; paused, archived, `generating` or `created` -> the V1 codes;
4. `reconcile`, then an open fix -> 409 `LISTING_BUSY` (D16, B11);
5. the scan is still current (CD11): a draft scan of the current version; a snapshot scan of the
   SKU's latest read while the current version is the published one, or a rejected fix's
   version built on it (D23: the base is then the published version) -> else 409
   `STALE_VERSION`. A listing brought in from the marketplace is always scanned live, so while an
   edit of it waits to be published a new scan would be refused too: 409
   `INVALID_STATUS_TRANSITION` with the message `EDIT_NOT_PUBLISHED` (`EditNotPublishedError`);
6. named issue keys not in the report -> 422 `VALIDATION_FAILED` (`issue_keys`);
7. `plan_fix`; nothing to write and nothing to ask -> 422 `VALIDATION_FAILED` (`issue_keys`)
   with the message "Nothing in this report can be fixed." (`NothingToFixError`);
8. a fix to write, and the scan no longer matches what a scan would read now (`stale_scans`: a
   fact, the brand voice, the rules or the engine changed) -> 409 `STALE_VERSION`: scan again;
9. the asks open or reuse their questions, each with a `product.health_question_asked` audit row
   naming its task, scan, issue and checks (an answer can be tied to its check); no target -> the 202 names the asks, no job;
10. else the `proposed` fix row, a `listing_generate` job (`HealthFixPayload`, waiting for the
   generate slot) and the fix's `request` event (`record_request`: the listing's status, reason
   and approval pointer as they are now, the issue keys, the targets and the job). A listing in
   `DEFERRED_STATUSES` stays exactly as it is: the job checks the fix first and moves the listing
   only once every safety check passed (tech-lead doc v1.1 2.13), so a failed fix never changes
   an approved or published listing. A `blocked` or `failed` listing takes the V1 regenerate
   sequence now (the `regenerate_requested` decision, `-> generating`, approval cleared); if
   that fix is rejected, the terminal hook puts the status and reason back (`fix_restore`,
   0052). Either way one `listing.fix_requested` audit row.

`request_fixes` (v2-5 W2-C T17, AC14; CD8) is bulk "fix selected": up to `MAX_FIX_ITEMS` scans in
one request. More -> 422 `BATCH_TOO_LARGE` before any read or admission. Each scan is resolved
tenant-scoped (missing or foreign -> that item `NOT_FOUND`), the items run in listing-id order,
each in its own SAVEPOINT around `request_fix` (a refusal rolls back that item alone and answers
its code, with the message of an `EditNotPublishedError`), and a second item on a listing an earlier item of this request already took (a fix
written, or questions only; a refused item takes nothing) -> that item `LISTING_BUSY`. Bulk fix is off whenever the single fix is: the same router switch (501), and
with no `propose_fix` the whole request is 409 `NOT_IMPLEMENTED` before admission, nothing
written (the switch off for the tenant answers the same). `accept_fixes` peeks the Idempotency-Key replay first, then admits n x the
generation reservation (the worker claim's rule, no connection held), then runs everything under
one `lock_generate_enqueue` and gives each written job the generate slot (`take_slot`, one per
job). The answer is in request order.

`stale_scans` asks what the fix job asks before it spends (`base_scan.base_truth`), so the seller
reads "scan again" at once and not a fix that stops later. It reads on its own connection before
the lock, for at most `STALE_CHECK_S`; a scan it did not reach, or a change after it, is the job's
to refuse.

The Listing Health switch is read by the router through `v2_feature_on`; the fixes switch here
(`fixes_switch_on`), and again by the fix check job for the job's tenant. AI never approves or
publishes: the version the job drafts waits for a person's approval (maker-checker; an owner of
a self-approve brand may approve their own, ADR-0031).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
import uuid
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.health import HealthReport
from pydantic import ValidationError

from app.core.config import get_settings
from app.core.errors import ConflictError, DomainError, InputError, NotFoundError
from app.core.flags import v2_feature_on
from app.core.logging import get_logger
from app.core.rbac import Principal
from app.repositories.fix_events import ROLLBACK
from app.repositories.listings import UserActor
from app.repositories.uow import TenantUnitOfWork, repositories_on, tenant_uow
from app.services.generation import ItemAccepted, enqueue_generate, take_slot
from app.services.listing_health import report_fields as rf
from app.services.listing_health.adopt import is_adopted
from app.services.listing_health.fix_apply import content_digest
from app.services.listing_health.fix_routes import backed_keys, plan_fix, unbacked_claims
from app.services.listing_health.fixes import (
    deliver_asks,
    fix_changes,
    fix_view,
    list_fixes,
    reconcile,
)
from app.services.listing_health.scans import live_is_base
from app.workers.payloads import HealthFixPayload, dump

log = get_logger(__name__)

__all__ = [
    "DEFERRED_STATUSES",
    "EDIT_NOT_PUBLISHED",
    "FIXES_UNAVAILABLE",
    "MAX_FIX_ITEMS",
    "NOTHING_TO_FIX",
    "EditNotPublishedError",
    "FixItemIn",
    "FixesUnavailableError",
    "NothingToFixError",
    "accept_fix",
    "accept_fixes",
    "fix_engine_available",
    "fix_history",
    "fixes_available",
    "fixes_switch_on",
    "get_fix",
    "listing_fix_history",
    "page_fixes",
    "record_request",
    "request_fix",
    "request_fixes",
    "stale_scans",
    "start_fix",
]

MAX_FIX_ITEMS: Final = 200
STALE_CHECK_S: Final = 5.0  # the time one request may spend on `stale_scans`
GENERATING: Final = "generating"
CREATED: Final = "created"
METHOD: Final = "POST"
FIXES_SWITCH: Final = "LISTING_HEALTH_FIXES_ENABLED"
# DOC 2.13: a fix on a listing in one of these is checked while the listing stays as it is; the
# listing moves (`auto_fix`) only once every check passed, so a failed fix never changes an
# approved or published listing. `blocked` and `failed` keep the V1 regenerate move at request.
DEFERRED_STATUSES: Final = frozenset({"validated", "needs_review", "approved", "published"})
_ISSUE_KEY: Final = re.compile(r"[a-z0-9_.:-]{1,120}")
_STATUS: Final = re.compile(r"[a-z][a-z_]{0,31}")
_REASON: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
FIXES_UNAVAILABLE: Final = "Fixes are not available yet."  # the fix job's own text
NOTHING_TO_FIX: Final = "Nothing in this report can be fixed."
# true for an edit that waits, for one a reviewer sent back, and for any other newest version
# that is not what the marketplace shows
EDIT_NOT_PUBLISHED: Final = (
    "The newest version of this listing is not published yet. Publish it, or edit it again and"
    " publish that. Then scan and fix."
)


class FixesUnavailableError(DomainError):
    """The installed pipeline has no `propose_fix`: 409 `NOT_IMPLEMENTED` with `message` (a
    routine answer once the engine is live, so a 4xx, never a 5xx), refused before anything is
    written."""

    code: Final = ErrorCode.NOT_IMPLEMENTED
    message: Final = FIXES_UNAVAILABLE

    def __init__(self) -> None:
        super().__init__(self.code.value)


class NothingToFixError(InputError):
    """The report has no issue Kuinn can rewrite or ask about (step 7): 422 `VALIDATION_FAILED`
    at `issue_keys`, with `message` as the top-level message too."""

    message: Final = NOTHING_TO_FIX

    def __init__(self) -> None:
        super().__init__(ErrorCode.VALIDATION_FAILED, "issue_keys", NOTHING_TO_FIX)


class EditNotPublishedError(ConflictError):
    """A brought-in listing with an edit that is not published (step 5): 409
    `INVALID_STATUS_TRANSITION` with `message`. Scanning again would not help. The code has other
    causes, so the 409 also names this one in its details (`loc`), and a bulk item carries the
    message (`_refused`)."""

    message: Final = EDIT_NOT_PUBLISHED
    loc: Final = ("listing", "unpublished_edit")

    def __init__(self) -> None:
        super().__init__(ErrorCode.INVALID_STATUS_TRANSITION, "adopted_edit_not_published")


def _json(value: object) -> str:
    """The stored 202 body is JSON: ids as text, times as ISO 8601, decimals as text."""
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _stale() -> ConflictError:
    return ConflictError(ErrorCode.STALE_VERSION, "scan_id")


def _not_in_kuinn() -> ConflictError:
    return ConflictError(ErrorCode.LISTING_NOT_IN_KUINN, "scan_id")


async def _listing_of(uow: TenantUnitOfWork, scan: Any) -> tuple[uuid.UUID, Any | None]:
    """The scan's Kuinn listing id and, for a snapshot scan, its snapshot (step 2)."""
    if scan.listing_version_id is not None:
        if scan.listing_id is None:
            raise _not_in_kuinn()
        return scan.listing_id, None
    snapshot = await uow.listing_snapshots.get(scan.snapshot_id)
    if snapshot is None:
        raise _stale()
    listing_id = snapshot.listing_id
    if listing_id is None:
        found = await uow.listing_items.listing_ids_by_sku(
            snapshot.marketplace_account_id, [snapshot.seller_sku]
        )
        listing_id = found.get(snapshot.seller_sku)
    if listing_id is None:
        raise _not_in_kuinn()
    return listing_id, snapshot


def _gate(listing: Any) -> None:
    """V1 `_status_gate` and the `created` refusal (`services/generation.py`)."""
    if listing.paused_at is not None:
        raise ConflictError(ErrorCode.LISTING_PAUSED, "paused")
    if listing.archived_at is not None:
        raise ConflictError(ErrorCode.LISTING_ARCHIVED, "archived")
    if listing.status == GENERATING:
        raise ConflictError(ErrorCode.LISTING_BUSY, "listings")
    if listing.status == CREATED or listing.current_version_id is None:
        raise ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, "listings")


async def _base(uow: TenantUnitOfWork, listing: Any, scan: Any, snapshot: Any | None) -> uuid.UUID:
    """CD11 (step 5): the version the fix is built on."""
    if snapshot is None:
        if scan.listing_version_id != listing.current_version_id:
            raise _stale()
        return listing.current_version_id  # type: ignore[no-any-return]
    if not await live_is_base(uow, listing):
        raise EditNotPublishedError if await is_adopted(uow, listing.id) else _stale()
    latest = await uow.listing_snapshots.latest_for_listing(listing.id)
    if latest is None or latest.content_digest != snapshot.content_digest:
        raise _stale()
    return listing.published_version_id  # type: ignore[no-any-return]


async def _claims(
    uow: TenantUnitOfWork, listing: Any, base: Any, critical: frozenset[str]
) -> Callable[[str], str | None]:
    """B10: `unbacked_critical` over the base version's text. The claim vocabulary is each
    critical key's allowed values in the listing's current category template; a key is backed
    when the product resolves a value for it, in a column, in `attributes` or as the variant's
    size or colour (`backed_keys`). The critical keys' names are field labels, never values
    ("Net Quantity" is not the fabric "Net"); short values need a claim cue (`unbacked_claims`)."""
    from app.core.resolved_facts import for_rules
    from app.services.generation_context import previous_listing
    from app.services.listing_health.fix_trust import value_at

    canonical = previous_listing(listing, base)
    current = await uow.templates.current(listing.marketplace, listing.category)
    if canonical is None or current is None or not critical:
        return lambda _path: None
    specs = current.template.specs
    vocabulary = {
        key: tuple(specs[key].allowed_values or ()) for key in sorted(critical) if key in specs
    }
    facts = await uow.product_facts.resolve(listing.product_id)
    backed = frozenset() if facts is None else backed_keys(for_rules(facts))
    return unbacked_claims(
        lambda path: value_at(canonical, path), vocabulary, backed, fields=critical
    )


async def _visible_scan(uow: TenantUnitOfWork, scan_id: uuid.UUID) -> Any:
    """The scan, tenant-scoped: a missing or foreign one is 404."""
    scan = await uow.health_scans.get(scan_id)
    if scan is None:
        raise NotFoundError("scan_id")
    return scan


async def stale_scans(tenant_id: uuid.UUID, scan_ids: Sequence[uuid.UUID]) -> frozenset[uuid.UUID]:
    """The scans that no longer match their target (module docstring). An unknown engine version,
    a missing scan or rules that do not load name none: the request or the job answers those."""
    from app.services.listing_health.base_scan import StaleScanError, base_truth
    from app.services.rules_loader import RuleLoadError
    from app.workers.health_seam import engine_version

    engine = await asyncio.to_thread(engine_version)
    if engine is None:
        return frozenset()
    stale: set[uuid.UUID] = set()
    until = time.monotonic() + STALE_CHECK_S
    async with tenant_uow(tenant_id) as uow:
        for checked, scan_id in enumerate(dict.fromkeys(scan_ids)):
            if checked and time.monotonic() >= until:
                log.info("health_fix.stale_check_cut", checked=checked, asked=len(scan_ids))
                break
            scan = await uow.health_scans.get(scan_id)
            if scan is None or scan.status != "succeeded":
                continue
            try:
                await base_truth(uow, scan, engine, request_id="fix-request", tenant_id=tenant_id)
            except StaleScanError as exc:
                log.info("health_fix.stale_request", scan_id=str(scan_id), cause=exc.cause)
                stale.add(scan_id)
            except RuleLoadError:
                continue
    return frozenset(stale)


async def request_fix(
    uow: TenantUnitOfWork,
    principal: Principal,
    http_key: str,
    scan_id: uuid.UUID,
    issue_keys: Sequence[str] | None,
    *,
    available: bool,
    stale: Collection[uuid.UUID] = (),
) -> tuple[dict[str, Any], ItemAccepted | None]:
    """The 202 body and the accepted job (None when only questions were asked). `available`:
    the installed pipeline has `propose_fix` (`accept_fix` looks it up). `stale`: what
    `stale_scans` found."""
    scan = await _visible_scan(uow, scan_id)
    if not available:  # before the listing is read, locked or written
        raise FixesUnavailableError
    if scan.status != "succeeded" or scan.report is None:
        raise _stale()
    listing_id, snapshot = await _listing_of(uow, scan)
    listing = await uow.listings.get_for_update(listing_id)
    if listing is None:
        raise _not_in_kuinn()
    if snapshot is not None and listing.marketplace_account_id != snapshot.marketplace_account_id:
        raise _not_in_kuinn()  # B14: the same SKU on another seller account
    _gate(listing)
    await reconcile(uow, listing)
    if await uow.optimization_versions.open_for_listing(listing.id, for_update=True) is not None:
        raise ConflictError(ErrorCode.LISTING_BUSY, "listings")
    base_id = await _base(uow, listing, scan, snapshot)
    try:
        report = HealthReport.model_validate(scan.report)
    except ValidationError:
        raise _stale() from None
    known = {rf.issue_key(i) for i in rf.issues(report)}
    if issue_keys is not None and not set(issue_keys) <= known:
        raise InputError(ErrorCode.VALIDATION_FAILED, "issue_keys")
    base = await uow.listing_versions.get(listing.id, base_id)
    if base is None:
        raise _stale()
    critical = await uow.product_facts.critical_keys()
    plan = plan_fix(
        report,
        issue_keys,
        locked=tuple(listing.locked_paths or ()),
        factual=dict.fromkeys(critical, True),
        unbacked_critical=await _claims(uow, listing, base, critical),
    )
    if not plan.targets and not plan.asks:
        raise NothingToFixError
    if plan.targets and scan.id in stale:  # the job would refuse it: say so before any write
        raise _stale()
    asks = await deliver_asks(uow, listing, plan.asks)
    await _record_asks(uow, principal, listing.product_id, scan.id, asks)
    skipped = [{"issue_key": s.issue_key, "reason": s.reason} for s in plan.skipped]
    if not plan.targets:
        return {"fix": None, "asks": asks, "skipped": skipped}, None
    view, accepted = await start_fix(
        uow,
        principal,
        http_key,
        listing,
        base,
        scan.id,
        issue_keys=plan.issue_keys,
        targets=plan.targets,
    )
    return {"fix": view, "asks": asks, "skipped": skipped}, accepted


async def start_fix(
    uow: TenantUnitOfWork,
    principal: Principal,
    http_key: str,
    listing: Any,
    base: Any,
    scan_id: uuid.UUID,
    *,
    issue_keys: Sequence[str] = (),
    targets: Sequence[str],
    undone: Any | None = None,
) -> tuple[dict[str, Any], ItemAccepted]:
    """Step 8: the fix row, its job, its `request` event, the move of a `blocked` or `failed`
    listing and the audit row; the fix as the API reads it. `undone`: the fix a rollback takes
    back (`health_fix_rollback`)."""
    fix_id = await uow.optimization_versions.add_proposed(
        listing.id, base.id, content_digest(dict(base.content_json or {})), scan_id
    )
    payload = HealthFixPayload(
        listing_id=listing.id,
        base_version_id=base.id,
        fix_id=fix_id,
        scan_id=scan_id,
        issue_keys=tuple(issue_keys),
        target_fields=tuple(targets),
        rollback_of=None if undone is None else undone.id,
    )
    job_id = await enqueue_generate(
        uow, principal, http_key, listing.id, None, dump(payload), wait=True
    )
    await record_request(uow, listing, fix_id, payload, job_id, principal.user_id, undone=undone)
    from_status = listing.status
    if from_status not in DEFERRED_STATUSES:  # blocked or failed: the V1 regenerate move now
        await uow.review_decisions.insert_regenerate_requested(
            listing.id, listing.current_version_id, None, job_id
        )
        await uow.listings.move(
            listing,
            to=GENERATING,
            event="regenerate",
            actor=UserActor(principal.user_id),
            clear_approval=True,
        )
    await uow.audit.write(
        tenant_id=principal.tenant_id,
        actor_type="user",
        actor_user_id=principal.user_id,
        action="listing.fix_requested",
        entity_type="listing",
        entity_id=listing.id,
        before=json.dumps({"status": from_status}),
        after=json.dumps({"status": listing.status}),
    )
    fix = await uow.optimization_versions.get(fix_id)
    view = await fix_view(uow, fix)
    view["job_id"] = job_id
    return view, ItemAccepted(job_id=job_id, listing_id=listing.id)


async def _record_asks(
    uow: TenantUnitOfWork,
    principal: Principal,
    product_id: uuid.UUID,
    scan_id: uuid.UUID,
    asks: Sequence[dict[str, Any]],
) -> None:
    """One audit row per question asked, naming its scan, issue and checks: the question itself is
    shared by every lane that needs the fact, so it cannot say why Listing Health asked. On the
    product (the fact is its own), never the listing, whose audit rows the seller reads as its
    history. The ids ride in `reason`: the product audit keeps fact columns only."""
    for ask in asks:
        if ask["task_id"] is None:
            continue
        [key] = _keys([ask["issue_key"]]) or ["unknown"]
        checks = ",".join(ask["check_ids"])
        await uow.audit.write(
            tenant_id=principal.tenant_id,
            actor_type="user",
            actor_user_id=principal.user_id,
            action="product.health_question_asked",
            entity_type="product",
            entity_id=product_id,
            reason=f"task={ask['task_id']} scan={scan_id} issue={key} checks={checks}"[:1000],
        )


def _keys(values: Sequence[str]) -> list[str] | None:
    """The values the `fix_events` CHECKs accept (1..50, each `^[a-z0-9_.:-]{1,120}$`), or None:
    a key outside the shape is left out of the record, never a failed request."""
    kept = [v for v in values if _ISSUE_KEY.fullmatch(v)][:50]
    return kept or None


def _fields(values: Sequence[str]) -> list[str] | None:
    kept = [v for v in values if v and len(v) <= 200][:50]
    return kept or None


def _shaped(value: str | None, pattern: re.Pattern[str]) -> str | None:
    return value if value is not None and pattern.fullmatch(value) else None


async def record_request(
    uow: TenantUnitOfWork,
    listing: Any,
    fix_id: uuid.UUID,
    payload: HealthFixPayload,
    job_id: uuid.UUID,
    user_id: uuid.UUID | None,
    *,
    undone: Any | None = None,
) -> None:
    """The fix's `request` row (DOC 2.13, 0046/05): the listing's status, reason and approval
    pointer as they were when the fix was asked for, before anything moves. The deferred job
    compares them to the listing to see that nothing moved under it (`health_fix_job`), and a
    rejected fix of a blocked or failed listing puts its status and reason back
    (`fix_restore`, 0052). The approval pointer is never read back. A rollback's row also names
    the version of the fix it takes back (`undone`), under the reason code `ROLLBACK`."""
    link = (
        {} if undone is None else {"reason_code": ROLLBACK, "version_id": undone.after_version_id}
    )
    await uow.fix_events.add_event(
        fix_id,
        listing.id,
        "request",
        prior_status=_shaped(listing.status, _STATUS) or "unknown",
        prior_status_reason=_shaped(listing.status_reason, _REASON),
        prior_approved_version_id=listing.approved_version_id,
        issue_keys=_keys(payload.issue_keys),
        target_fields=_fields(payload.target_fields),
        actor_user_id=user_id,
        job_run_id=job_id,
        **link,
    )


async def accept_fix(
    principal: Principal,
    key: str,
    path: str,
    scan_id: uuid.UUID,
    issue_keys: Sequence[str] | None,
) -> dict[str, Any]:
    """Idempotent 202 (the `accept_regenerate` pattern): the fixes switch for the tenant and the
    `propose_fix` lookup (`fixes_available`) and admission before any connection, then the
    request under the generate lock, then the generate slot when a job was written. With the
    switch off or no `propose_fix` there is no admission and no lock: only the scan read (404
    first), then the 409 refusal (module docstring)."""
    from app.services.budget import admit, refuse
    from app.services.idempotency import idempotent

    payload = json.dumps(
        {"issue_keys": None if issue_keys is None else list(issue_keys)}, sort_keys=True
    ).encode()
    now = datetime.now(UTC)
    available = await fixes_available(principal.tenant_id)
    refusal = await admit(principal.tenant_id, now) if available else None
    stale: frozenset[uuid.UUID] = frozenset()
    if available and refusal is None:
        stale = await stale_scans(principal.tenant_id, [scan_id])

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        if not available:
            await _visible_scan(uow, scan_id)
            raise FixesUnavailableError
        refuse(refusal, now)
        await uow.job_runs.lock_generate_enqueue()
        body, accepted = await request_fix(
            uow, principal, key, scan_id, issue_keys, available=available, stale=stale
        )
        if accepted is not None:
            await take_slot(uow, accepted)
        return 202, json.loads(json.dumps(body, default=_json))

    _status, stored = await idempotent(principal, key, METHOD, path, payload, handler)
    return stored


@dataclass(frozen=True, slots=True)
class FixItemIn:
    """One item of a bulk fix (`HealthFixBatchItem`)."""

    scan_id: uuid.UUID
    issue_keys: tuple[str, ...] | None = None


def _item_code(exc: DomainError) -> ErrorCode | None:
    if isinstance(exc, NotFoundError):
        return ErrorCode.NOT_FOUND
    if isinstance(exc, ConflictError | InputError):
        return exc.code
    return None


def _refused(scan_id: uuid.UUID, exc: DomainError) -> dict[str, Any]:
    """A refused bulk item: its code, and the seller's sentence where the code alone would send
    them the wrong way. Any other error is raised again."""
    code = _item_code(exc)
    if code is None:
        raise exc
    message = exc.message if isinstance(exc, EditNotPublishedError) else None
    return {"scan_id": scan_id, "error_code": code, "message": message}


async def _listing_for(uow: TenantUnitOfWork, scan_id: uuid.UUID) -> uuid.UUID:
    """The scan's Kuinn listing (tenant-scoped, no lock) for the run order; raises as
    `request_fix` would (missing -> NOT_FOUND, no Kuinn listing -> LISTING_NOT_IN_KUINN)."""
    scan = await uow.health_scans.get(scan_id)
    if scan is None:
        raise NotFoundError("scan_id")
    listing_id, _snapshot = await _listing_of(uow, scan)
    return listing_id


async def request_fixes(
    uow: TenantUnitOfWork,
    principal: Principal,
    http_key: str,
    items: Sequence[FixItemIn],
    *,
    available: bool,
    stale: Collection[uuid.UUID] = (),
) -> tuple[dict[str, Any], list[ItemAccepted]]:
    """The 202 body (one answer per item, request order) and the jobs written (module docstring).
    Runs inside the caller's transaction, under its generate lock. `stale` and `available` as for
    `request_fix`: False refuses the whole request before any item is read."""
    if len(items) > MAX_FIX_ITEMS:
        raise InputError(ErrorCode.BATCH_TOO_LARGE, "items")
    if not available:  # the single fix's gate: off for one item is off for every item
        raise FixesUnavailableError
    answers: dict[int, dict[str, Any]] = {}
    order: list[tuple[uuid.UUID, int]] = []
    for index, item in enumerate(items):
        try:
            async with uow.session.begin_nested():
                order.append((await _listing_for(uow, item.scan_id), index))
        except DomainError as exc:
            answers[index] = _refused(item.scan_id, exc)
    taken: set[uuid.UUID] = set()
    accepted: list[ItemAccepted] = []
    for listing_id, index in sorted(order):
        item = items[index]
        if listing_id in taken:  # CD8: one fix per listing per request
            answers[index] = {"scan_id": item.scan_id, "error_code": ErrorCode.LISTING_BUSY}
            continue
        try:
            async with uow.session.begin_nested():
                body, job = await request_fix(
                    uow,
                    principal,
                    http_key,
                    item.scan_id,
                    item.issue_keys,
                    available=available,
                    stale=stale,
                )
        except DomainError as exc:
            answers[index] = _refused(item.scan_id, exc)
            continue
        # only an item that went through claims the listing (a fix, or questions only): a refused
        # one wrote nothing, so a later scan of the same listing is still tried
        taken.add(listing_id)
        fix = body.get("fix")
        answers[index] = {
            "scan_id": item.scan_id,
            "fix_id": None if fix is None else fix["id"],
            "job_id": None if job is None else job.job_id,
        }
        if job is not None:
            accepted.append(job)
    data = [
        {"fix_id": None, "job_id": None, "error_code": None, "message": None, **answers[i]}
        for i in range(len(items))
    ]
    return {"data": data}, accepted


async def _peek(principal: Principal, key: str, path: str, payload: bytes) -> dict[str, Any] | None:
    """The stored body of a completed replay of the key, else None; another body under the
    key is 409 `IDEMPOTENCY_KEY_REUSED`."""
    from app.repositories.idempotency import IdempotencyKeyRepository, Mismatch, Replay
    from app.services.idempotency import key_reused, request_hash

    digest = request_hash(METHOD, path, payload)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        seen = await IdempotencyKeyRepository(uow.session, principal.tenant_id).peek(
            key, f"{METHOD} {path}", digest, principal.user_id
        )
    if isinstance(seen, Mismatch):
        raise key_reused()
    if isinstance(seen, Replay):
        return seen.body
    return None


async def fix_engine_available() -> bool:
    """The `propose_fix` lookup the fix requests make (`fix_seam.propose_fix_available`, once per
    process, off the event loop), also for the tenant capability `listing_health_fixes_enabled`."""
    from app.workers.fix_seam import propose_fix_available

    return await asyncio.to_thread(propose_fix_available)


def fixes_switch_on(tenant_id: uuid.UUID) -> bool:
    """`LISTING_HEALTH_FIXES_ENABLED` for `tenant_id` (`v2_feature_on`: `pilot` only for a pilot
    tenant)."""
    return v2_feature_on(FIXES_SWITCH, tenant_id, get_settings())


async def fixes_available(tenant_id: uuid.UUID) -> bool:
    """Can a fix run for `tenant_id`: the fixes switch on for it, then the `propose_fix` lookup
    (skipped while the switch is off). False -> the fix requests' 409 "Fixes are not available
    yet.", with no admission and no lock."""
    if not fixes_switch_on(tenant_id):
        return False
    return await fix_engine_available()


def fixes_payload(items: Sequence[FixItemIn]) -> bytes:
    """The canonical request body the idempotency digest covers."""
    body = [
        {
            "scan_id": str(i.scan_id),
            "issue_keys": None if i.issue_keys is None else list(i.issue_keys),
        }
        for i in items
    ]
    return json.dumps({"items": body}, sort_keys=True).encode()


async def accept_fixes(
    principal: Principal, key: str, path: str, items: Sequence[FixItemIn]
) -> dict[str, Any]:
    """Idempotent 202 for a bulk fix (module docstring): the size cap, the replay, the fixes
    switch and the `propose_fix` lookup (`fixes_available`; either missing: 409
    `NOT_IMPLEMENTED` for the whole request, before admission, with nothing written, as the
    single fix answers), the admission for every item, then the requests under one generate lock
    and a slot per written job."""
    from app.services.budget import admit, refuse
    from app.services.idempotency import idempotent
    from app.workers.budget import GENERATION_RESERVATION_USD

    if len(items) > MAX_FIX_ITEMS:
        raise InputError(ErrorCode.BATCH_TOO_LARGE, "items")
    payload = fixes_payload(items)
    replay = await _peek(principal, key, path, payload)
    if replay is not None:  # a replay is answered before any admission (v2-3 pattern)
        return replay
    available = await fixes_available(principal.tenant_id)
    if not available:
        raise FixesUnavailableError
    now = datetime.now(UTC)
    refuse(
        await admit(principal.tenant_id, now, amount=GENERATION_RESERVATION_USD * len(items)), now
    )
    stale = await stale_scans(principal.tenant_id, [i.scan_id for i in items])

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        await uow.job_runs.lock_generate_enqueue()
        body, accepted = await request_fixes(
            uow, principal, key, items, available=available, stale=stale
        )
        for job in accepted:
            await take_slot(uow, job)
        return 202, json.loads(json.dumps(body, default=_json))

    _status, stored = await idempotent(principal, key, METHOD, path, payload, handler)
    return stored


async def get_fix(principal: Principal, fix_id: uuid.UUID) -> dict[str, Any]:
    """One fix with the old and new text of its changed fields (`fixes.fix_changes`)."""
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        fix = await uow.optimization_versions.get(fix_id)
        if fix is None:
            raise NotFoundError("fix_id")
        view = await fix_view(uow, fix)
        return {**view, "changes": await fix_changes(uow, fix, view["changed_paths"])}


async def page_fixes(
    principal: Principal,
    *,
    listing_id: uuid.UUID | None,
    state: str | None,
    after: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        return await list_fixes(uow, listing_id=listing_id, state=state, after=after, limit=limit)


async def _undone_by(uow: TenantUnitOfWork, events: Sequence[Any]) -> dict[uuid.UUID, uuid.UUID]:
    """event id -> the fix it takes back, for the `request` rows of rollbacks."""
    versions = {
        e.id: e.version_id
        for e in events
        if e.kind == "request" and e.reason_code == ROLLBACK and e.version_id is not None
    }
    fixes = await uow.optimization_versions.ids_by_after_version(list(versions.values()))
    return {event: fixes[v] for event, v in versions.items() if v in fixes}


def _event_view(event: Any, rollback_of: uuid.UUID | None = None) -> dict[str, Any]:
    """One `fix_events` row as `HealthFixEventOut` reads it (the round's checks from its
    `FixValidation`, their reasons in the seller's words, `fix_reasons`; its changes and report
    stay out of the read)."""
    from app.services.listing_health.fix_reasons import seller_reasons

    checks = (event.validation or {}).get("checks") if event.kind == "validation" else None
    return {
        "id": event.id,
        "fix_id": event.fix_id,
        "listing_id": event.listing_id,
        "seq": event.seq,
        "kind": event.kind,
        "from_state": event.from_state,
        "to_state": event.to_state,
        "round": event.round,
        "prior_status": event.prior_status,
        "prior_status_reason": event.prior_status_reason,
        "prior_approved_version_id": event.prior_approved_version_id,
        "issue_keys": list(event.issue_keys or ()),
        "target_fields": list(event.target_fields or ()),
        "version_id": event.version_id,
        "passed": event.passed,
        "checks": seller_reasons(checks or (), event.report),
        "changed_paths": list(event.changed_paths or ()),
        "reason_code": event.reason_code,
        "note": event.note,
        "cost_usd": event.cost_usd,
        "actor_user_id": event.actor_user_id,
        "job_run_id": event.job_run_id,
        "rollback_of": rollback_of,
        "created_at": event.created_at,
    }


async def fix_history(principal: Principal, fix_id: uuid.UUID) -> dict[str, Any]:
    """One fix's events, oldest first; 404 an unknown or foreign fix (RLS and the tenant
    filter)."""
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        fix = await uow.optimization_versions.get(fix_id)
        if fix is None:
            raise NotFoundError("fix_id")
        events = await uow.fix_events.for_fix(fix.id)
        undone = await _undone_by(uow, events)
        return {
            "listing_id": fix.listing_id,
            "fix_id": fix.id,
            "events": [_event_view(e, undone.get(e.id)) for e in events],
            "truncated": False,
        }


async def listing_fix_history(principal: Principal, listing_id: uuid.UUID) -> dict[str, Any]:
    """A listing's fix events (every fix), oldest first, the newest `MAX_LISTING_EVENTS`; 404 an
    unknown or foreign listing."""
    from app.repositories.fix_events import MAX_LISTING_EVENTS

    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        listing = await uow.listings.get(listing_id)
        if listing is None:
            raise NotFoundError("listing_id")
        events = await uow.fix_events.for_listing(listing.id, limit=MAX_LISTING_EVENTS + 1)
        truncated = len(events) > MAX_LISTING_EVENTS
        kept = events[1:] if truncated else events
        undone = await _undone_by(uow, kept)
        return {
            "listing_id": listing.id,
            "fix_id": None,
            "events": [_event_view(e, undone.get(e.id)) for e in kept],
            "truncated": truncated,
        }
