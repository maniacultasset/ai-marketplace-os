"""`POST /listing-health/scans/{scan_id}/fix` and the fix reads (v2-5 T15, T16, T32; PLAN AC6,
AC15, AC16; D11, D16, D22, D23, CD11, B11, B14).

`accept_fix` first asks whether the installed pipeline has `propose_fix`
(`fix_seam.propose_fix_available`, the job's own lookup, once per process and off the event
loop). When it has none, the request skips admission, and inside the idempotency transaction it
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
   version (D23: the base is then the published version) -> else 409 `STALE_VERSION`;
6. named issue keys not in the report -> 422 `VALIDATION_FAILED` (`issue_keys`);
7. `plan_fix`; nothing to write and nothing to ask -> 422 `VALIDATION_FAILED` (`issue_keys`)
   with the message "Nothing in this report can be fixed." (`NothingToFixError`);
8. the asks open or reuse their questions; no target -> the 202 names the asks, no job;
9. else the `proposed` fix row, a `listing_generate` job (`HealthFixPayload`, waiting for the
   generate slot) and the fix's `request` event (`record_request`: the listing's status, reason
   and approval pointer as they are now, the issue keys, the targets and the job). A listing in
   `DEFERRED_STATUSES` stays exactly as it is: the job checks the fix first and moves the listing
   only once every safety check passed (tech-lead doc v1.1 2.13), so a failed fix never changes
   an approved or published listing. A `blocked` or `failed` listing takes the V1 regenerate
   sequence now (the `regenerate_requested` decision, `-> generating`, approval cleared). Either
   way one `listing.fix_requested` audit row.

The Listing Health switch is read by the router through `v2_feature_on`. AI never approves or
publishes: the version the job drafts waits for a second person (maker-checker).
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.health import HealthReport
from pydantic import ValidationError

from app.core.errors import ConflictError, DomainError, InputError, NotFoundError
from app.core.rbac import Principal
from app.repositories.listings import UserActor
from app.repositories.uow import TenantUnitOfWork, repositories_on, tenant_uow
from app.services.generation import ItemAccepted, enqueue_generate, take_slot
from app.services.listing_health import report_fields as rf
from app.services.listing_health.fix_apply import content_digest
from app.services.listing_health.fix_routes import backed_keys, plan_fix, unbacked_claims
from app.services.listing_health.fixes import deliver_asks, fix_view, list_fixes, reconcile
from app.workers.payloads import HealthFixPayload, dump

__all__ = [
    "DEFERRED_STATUSES",
    "FIXES_UNAVAILABLE",
    "NOTHING_TO_FIX",
    "FixesUnavailableError",
    "NothingToFixError",
    "accept_fix",
    "fix_history",
    "get_fix",
    "listing_fix_history",
    "page_fixes",
    "record_request",
    "request_fix",
]

GENERATING: Final = "generating"
CREATED: Final = "created"
METHOD: Final = "POST"
# DOC 2.13: a fix on a listing in one of these is checked while the listing stays as it is; the
# listing moves (`auto_fix`) only once every check passed, so a failed fix never changes an
# approved or published listing. `blocked` and `failed` keep the V1 regenerate move at request.
DEFERRED_STATUSES: Final = frozenset({"validated", "needs_review", "approved", "published"})
_ISSUE_KEY: Final = re.compile(r"[a-z0-9_.:-]{1,120}")
_STATUS: Final = re.compile(r"[a-z][a-z_]{0,31}")
_REASON: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
FIXES_UNAVAILABLE: Final = "Fixes are not available yet."  # the fix job's own text
NOTHING_TO_FIX: Final = "Nothing in this report can be fixed."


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
    latest = await uow.listing_snapshots.latest_for_listing(listing.id)
    if latest is None or latest.content_digest != snapshot.content_digest:
        raise _stale()
    published = listing.published_version_id
    if published is None:
        raise _stale()
    if listing.current_version_id == published:
        return published  # type: ignore[no-any-return]
    rejected = await uow.optimization_versions.by_after_version(listing.current_version_id)
    if rejected is not None and rejected.state == "rejected":  # D23
        return published  # type: ignore[no-any-return]
    raise _stale()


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


async def request_fix(
    uow: TenantUnitOfWork,
    principal: Principal,
    http_key: str,
    scan_id: uuid.UUID,
    issue_keys: Sequence[str] | None,
    *,
    available: bool,
) -> tuple[dict[str, Any], ItemAccepted | None]:
    """The 202 body and the accepted job (None when only questions were asked). `available`:
    the installed pipeline has `propose_fix` (`accept_fix` looks it up)."""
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
    asks = await deliver_asks(uow, listing, plan.asks)
    skipped = [{"issue_key": s.issue_key, "reason": s.reason} for s in plan.skipped]
    if not plan.targets:
        return {"fix": None, "asks": asks, "skipped": skipped}, None
    fix_id = await uow.optimization_versions.add_proposed(
        listing.id, base_id, content_digest(dict(base.content_json or {})), scan.id
    )
    payload = HealthFixPayload(
        listing_id=listing.id,
        base_version_id=base_id,
        fix_id=fix_id,
        scan_id=scan.id,
        issue_keys=plan.issue_keys,
        target_fields=plan.targets,
    )
    job_id = await enqueue_generate(
        uow, principal, http_key, listing.id, None, dump(payload), wait=True
    )
    await record_request(uow, listing, fix_id, payload, job_id, principal.user_id)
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
    return {"fix": view, "asks": asks, "skipped": skipped}, ItemAccepted(
        job_id=job_id, listing_id=listing.id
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
) -> None:
    """The fix's `request` row (DOC 2.13, 0046/05): the listing's status, reason and approval
    pointer as they were when the fix was asked for, before anything moves. Recording only:
    nothing reads them back into the listing; the deferred job compares them to the listing to
    see that nothing moved under it (`health_fix_job`)."""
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
    )


async def accept_fix(
    principal: Principal,
    key: str,
    path: str,
    scan_id: uuid.UUID,
    issue_keys: Sequence[str] | None,
) -> dict[str, Any]:
    """Idempotent 202 (the `accept_regenerate` pattern): the `propose_fix` lookup (off the event
    loop, once per process) and admission before any connection, then the request under the
    generate lock, then the generate slot when a job was written. With no `propose_fix` there is
    no admission and no lock: only the scan read (404 first), then the 409 refusal (module
    docstring)."""
    from app.services.budget import admit, refuse
    from app.services.idempotency import idempotent
    from app.workers.fix_seam import propose_fix_available

    payload = json.dumps(
        {"issue_keys": None if issue_keys is None else list(issue_keys)}, sort_keys=True
    ).encode()
    now = datetime.now(UTC)
    available = await asyncio.to_thread(propose_fix_available)
    refusal = await admit(principal.tenant_id, now) if available else None

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        if not available:
            await _visible_scan(uow, scan_id)
            raise FixesUnavailableError
        refuse(refusal, now)
        await uow.job_runs.lock_generate_enqueue()
        body, accepted = await request_fix(
            uow, principal, key, scan_id, issue_keys, available=available
        )
        if accepted is not None:
            await take_slot(uow, accepted)
        return 202, json.loads(json.dumps(body, default=_json))

    _status, stored = await idempotent(principal, key, METHOD, path, payload, handler)
    return stored


async def get_fix(principal: Principal, fix_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        fix = await uow.optimization_versions.get(fix_id)
        if fix is None:
            raise NotFoundError("fix_id")
        return await fix_view(uow, fix)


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


def _event_view(event: Any) -> dict[str, Any]:
    """One `fix_events` row as `HealthFixEventOut` reads it (the round's checks from its
    `FixValidation`; its changes and report stay out of the read)."""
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
        "checks": list(checks or ()),
        "changed_paths": list(event.changed_paths or ()),
        "reason_code": event.reason_code,
        "note": event.note,
        "cost_usd": event.cost_usd,
        "actor_user_id": event.actor_user_id,
        "job_run_id": event.job_run_id,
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
        return {
            "listing_id": fix.listing_id,
            "fix_id": fix.id,
            "events": [_event_view(e) for e in events],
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
        return {
            "listing_id": listing.id,
            "fix_id": None,
            "events": [_event_view(e) for e in kept],
            "truncated": truncated,
        }
