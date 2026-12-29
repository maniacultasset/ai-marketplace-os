"""The body of a listing-health fix (v2-5 T19, T20; CD1-CD3, B4, B5, D12; tech-lead doc v1.1
2.13 fix safety).

A `listing_generate` job with payload `HealthFixPayload` (`mode health_fix`), routed here by
`run_listing_generate` before any reservation. Two shapes:

- **the check job** (no `checked_event_id`): proposes the fix and runs the four safety checks
  (`fix_checks`), in rounds;
- **the apply job** (`checked_event_id` set): drafts the changes of a fix that passed, with no
  model call (a deferred fix only, below).

The check job, in order:

0. **Switch**: `v2_feature_on("LISTING_HEALTH_ENABLED", <the job's tenant>)` or
   `v2_feature_on("LISTING_HEALTH_FIXES_ENABLED", <the job's tenant>)` false ->
   `GENERATION_FAILED` "Fixes are not available yet." (no reservation, no model call), so a fix
   queued before the fixes switch went off fails closed.
1. **Load** (one read transaction): the job, the listing, the fix row (`proposed`, not drafted,
   of this listing, built on `base_version_id`), the base still valid, the scan's stored report,
   the locks, the rules, the product projection (`for_prompt`, invariant 6), the health
   definitions and the claim vocabulary of the critical facts. The base scan must still hold
   (`_scan_truth`): the installed engine is the one that scored it, and the request built again
   from its target has the stored `input_digest`, so the re-score is judged on the same seller
   facts, brand voice, rules findings, definitions and pack version. Otherwise ->
   `GENERATION_FAILED` "Scan it again, then fix." (`STALE_SCAN`). The listing is either
   `generating` on this job (a `blocked` or `failed` listing: the V1 regenerate move at request)
   or, for a **deferred** fix (`health_fix_requests.DEFERRED_STATUSES`), still exactly as the
   fix's `request` row recorded it (status, reason, approval pointer; not paused or archived),
   with this job its newest generate job. Any mismatch -> `GENERATION_FAILED` "The listing
   changed. Try again." before any reservation.
   A fix of a keyword list whose other list, which it may not change, already fills more than the
   byte limit of the one value both are sent as -> `GENERATION_FAILED` with that list's size
   (`_no_room`), before any reservation: no proposal could pass the deterministic check.
2. **Reserve** the generation amount (V1 refusals and messages).
3. **Rounds** (at most `MAX_FIX_ROUNDS`): the seam `propose_fix` under a timeout (timeout ->
   `JOB_TIMEOUT`, keeping the reservation as spend because no run record came back; raise ->
   `INTERNAL_ERROR`: an exception that carries `agent_runs` (run records) has them stored and
   metered like an answer's and the reservation zeroed, otherwise the reservation stays as
   spend; none installed -> `GENERATION_FAILED` "Fixes are not available yet."), its run records
   committed first (CD3, invariant 7). An answer with no changes at all ends the rounds at once:
   its round is recorded and the fix fails with `NO_CHANGE` (no retry is
   paid for). Otherwise the four checks in order (DOC 2.13):
   deterministic (trust, merge, the fix without AI on the keyword lists the answer changed
   (`_fitted`: whole terms dropped, the lists it did not change and the seller's locks kept), the
   Rules Engine re-check on the changed paths, critical facts, unbacked claims),
   marketplace (`fix_market.marketplace_validate`, on the fix version against its base: only a blocking marketplace item the fix adds fails it; one already on the base is
   noted and the check is `not_validated`), re-score (the unsaved merged
   draft through `evaluate_listing`, trusted by `check_report`, with the findings a draft scan
   of it would send: the rules report and the marketplace check, `market_findings`) and
   regression. Every failed round
   is one `validation` event in its own transaction (its changes, its re-score report, its
   cost). A re-score (or a marketplace check) that cannot run ends the rounds at once: the fix
   fails closed with "Kuinn could not check this fix, so it was not saved." Otherwise, after the
   last round, the fix is dropped with "Kuinn couldn't fix this safely: <why>". Two rules keep
   the retries' spend in check:
   - a retry whose proposed changes are the same as an earlier failed round's (`changes_digest`,
     the change list in any order) runs no check: its `validation` event records the repeat
     (`REPEATED`) and the fix is dropped at once with the earlier round's reasons;
   - before each retry the reservation is taken again (`_extend_reservation`: released, then
     reserved under the V1 refusals against today's spend, which by then holds the earlier
     rounds' run records), so a retry starts only while the day's real spend plus a fresh
     reservation fits every cap; a refusal ends the rounds with the V1 budget message (or the
     AI-pause code and message). The reservation is the flat V1 floor
     (`GENERATION_RESERVATION_USD`), not the round's cost, so a round that costs more than the
     floor can still pass the cap by up to its own overrun, as a V1 generation can.
4. **Passed**:
   - listing `generating` (blocked/failed request): the persist drafts the version (the V1
     generation persist, the after-scan, `set_after`), then the passing `validation` event of
     that version and the fix `proposed -> validated`, all in the wrapper's fenced terminal
     transaction;
   - deferred: the persist re-reads the listing under its lock; unchanged since the request, it
     writes the passing `validation` event (no version yet). Then the outcome's `after`, which
     the wrapper runs after the terminal write in the same transaction (while this job is
     `running`, `ux_job_runs_live` refuses a second `listing_generate` job on the listing, and
     the `auto_fix` move needs that job queued), enqueues the apply job and moves the listing
     `-> generating` (`auto_fix`, this job as actor; the approval is voided because a changed
     version will need a new one). A raise there rolls the whole terminal write back, so the
     job fails and the listing keeps its status. Changed, the fix is rejected and nothing else
     moves.

So a fix that fails never moves a deferred listing: an approved or published listing keeps its
status, reason and approval. A blocked or failed listing that this check job holds in
`generating` gets its recorded status and reason back (`fix_restore`, 0052). Its model calls stay metered: every run record that comes back (an
answer's or re-score's, an untrusted one's that validates, or one a raised exception carries) is
stored before the job fails; a timeout, or a raise or untrusted answer with no stored records,
keeps the reservation as the spend.

The apply job loads the passing event, merges its changes on the base again and persists
exactly as above (version, after-scan from the event's report, passing event bound to the
version, `validated`). It reserves nothing and calls no model. By then the check job has already
moved the listing to `generating`, and there is no edge back to its old status (0052 restores
only the request-time move of a blocked or failed listing; an approved listing would need its
approval back), so the apply job refuses as little as it can:

- it does not compare the base scan's inputs again (the re-score it stores was judged on them in
  the check job);
- it does not re-read the Listing Health or fixes switch (the check job passed them; a person
  still decides);
- it re-runs the deterministic check on today's rules and facts. A check that no longer passes
  (the rules, the critical facts or the claim vocabulary changed since the check) does not fail
  the job: the version is drafted `blocked`, so a person sees it and nobody can approve it as it
  is;
- it still fails closed on what would put an unchecked version in front of a person: no passing
  event of this fix, an event that does not merge on the base, a base that moved.

What is left of the window (accepted, design 0046 2.8 removed): a worker crash, a cancel or a
dead-letter of the apply job, a rules set that cannot be loaded, or the product gone between the
two jobs end the apply job, and the terminal hook moves the listing `generating ->
failed/generation_failed` like any V1 generation; the fix is rejected and its spend stays
metered. The second passing `validation` event (bound to the version, cost 0, reason code
`APPLIED`) repeats the check job's verdict of the same round: the guard needs a passing event of
the after-version.

A rollback (`payload.rollback_of`: a person asked for the text an earlier fix replaced) runs the
same two jobs with no proposal: `_load` reads its changes from the stored versions
(`fix_rollback.earlier_text`), and one round checks them. Only the re-score is paid. Its last two
checks are `fix_checks.rollback_checks`: the earlier text may score lower.

Every failure ends the job; its terminal hook rejects the fix (`on_fix_job_failed`). AI never
approves or publishes: the version waits for a person under maker-checker, and the database lets
a checked fix reach `approved` only from `validated`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, cast

from mkos_schemas.agent import AgentRunRecord
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind, Marketplace, Severity
from mkos_schemas.health import (
    EvaluateRequest,
    FixChange,
    FixCheck,
    FixValidation,
    HealthReport,
    ProposeFixRequest,
    ProposeFixResult,
)
from mkos_schemas.listing import CanonicalListing
from mkos_schemas.rules import MaxLength
from pydantic import ValidationError

from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.logging import get_logger
from app.core.resolved_facts import for_prompt, for_rules, listing_facts_digest
from app.core.run_tags import FIX, RunTags
from app.repositories.jobs import EnqueueSpec
from app.repositories.listings import JobActor, SourceVersion
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services import category_pack_index as packs
from app.services.ai_credit import REASON_CODE
from app.services.auto_fix.apply import auto_fix
from app.services.auto_fix.fixers import FixContext, FixRecord
from app.services.auto_fix.text import field_label
from app.services.budget import CREDIT_MESSAGES
from app.services.generation_context import previous_listing
from app.services.generation_persist import PersistPlan, Pins, make_persist
from app.services.generation_result import BLOCKED, NEEDS_REVIEW
from app.services.health_fix_requests import DEFERRED_STATUSES
from app.services.listing_health import fix_checks as fc
from app.services.listing_health import report_fields as rf
from app.services.listing_health.adopt import is_adopted
from app.services.listing_health.base_scan import StaleScanError, base_truth
from app.services.listing_health.builder import build_draft_health_listing
from app.services.listing_health.findings import FindingSet, draft_findings, for_health
from app.services.listing_health.fix_apply import apply_changes, changed_paths, content_digest
from app.services.listing_health.fix_reasons import seller_reasons
from app.services.listing_health.fix_rollback import (
    RollbackRefusedError,
    drafted_report,
    earlier_report,
    earlier_text,
    undone_fix,
)
from app.services.listing_health.fix_routes import backed_keys, unbacked_claims
from app.services.listing_health.fix_trust import check_fix, touches, value_at
from app.services.listing_health.fixes import reject_superseded
from app.services.listing_health.inputs import (
    draft_market_report,
)
from app.services.listing_health.scans import live_is_base
from app.services.listing_health.seller_truth import (
    NO_TRUTH,
    SellerTruth,
    brand_name_of,
    varies_by_of,
    with_seller_truth,
)
from app.services.listing_health.store import ScanTarget, input_digest, store_report
from app.services.listing_health.trust import check_report, stamp_health_record
from app.services.listings import rules_report as run_rules
from app.services.publish_rules import adopted_removed_paths, keep_published_text
from app.services.rules_engine.text import (
    KEYWORD_FIELDS,
    limits_sent_keywords,
    sent_keyword_bytes,
)
from app.services.rules_loader import RuleLoadError, load_rules
from app.services.run_tagging import product_sku
from app.services.sections import covered, edited_paths
from app.workers import budget, fix_market, fix_seam, health_seam
from app.workers.errors import JobFailed
from app.workers.payloads import HealthFixPayload, dump
from app.workers.registry import JobContext, Outcome

log = get_logger(__name__)

GENERATING: Final = "generating"
SEAM_GRACE_S: Final = 15
RUN_REASON: Final = "health_fix"
MAX_SALVAGED_RUNS: Final = 20  # run records taken from an untrusted answer or a raise
FLAG: Final = "LISTING_HEALTH_ENABLED"
FIXES_FLAG: Final = "LISTING_HEALTH_FIXES_ENABLED"
CHANGED: Final = "The listing changed. Try again."
# the scan the fix answers no longer matches the listing, its product, the rules or the engine
STALE_SCAN: Final = "Something changed since this health check. Scan it again, then fix."
UNAVAILABLE: Final = "Fixes are not available yet."
# said in both cases: the writer had nothing to change, or every text it wrote was held back
NO_CHANGE: Final = (
    "Kuinn had no safe change to offer. Edit the text yourself in Review, or add the missing"
    " product details and scan again."
)
UNTRUSTED: Final = "Kuinn could not fix it."
UNSCORED: Final = "Kuinn could not check this fix, so it was not saved."
# the deterministic check's reasons for an answer the backend refused before any rule ran
OFF_CONTRACT: Final = "Kuinn's rewrite did not keep to the fields and text it was asked to fix."
OVER_CAP: Final = "Kuinn's rewrite is over a field's length or count limit."
# `_no_room`: the one list this fix may not change is over the limit alone
NO_ROOM: Final = (
    "The {field} alone are {size} bytes and this fix may not change them. The limit is {limit}"
    " bytes for both keyword lists together. Shorten them in Review, then scan and fix again."
)
REPEATED: Final = "Kuinn proposed the same changes as a round that already failed."
MAX_EVENT_JSON: Final = 900 * 1024  # a margin under the 0046 CHECKs (1 MiB)
# the reason code of the apply job's passing event: it repeats the check job's verdict
APPLIED: Final = "fix_applied"


def _fail(
    ctx: JobContext, code: ErrorCode, message: str, *, zero_reservation: bool = True
) -> JobFailed:
    from app.workers.generation import job_report

    log.info("health_fix.failed", job_run_id=str(ctx.job_run_id), code=code.value)
    return JobFailed(job_report(code, message, ctx=ctx), zero_reservation=zero_reservation)


@dataclass(frozen=True)
class _Undone:
    """What a rollback puts back: the changes to the earlier text and that text's own report."""

    changes: tuple[FixChange, ...]
    report: HealthReport
    # the report of the draft the undone fix wrote (`fix_rollback.drafted_report`)
    drafted: HealthReport | None


@dataclass(frozen=True)
class _Loaded:
    listing: Any
    base_version_id: uuid.UUID
    base: CanonicalListing
    report: HealthReport
    locked: tuple[str, ...]
    rules: Any
    family: Any
    rejections: Any
    product: dict[str, Any]
    defs: Any
    created_by: uuid.UUID
    started: datetime
    # 0046: the cost tags of every record this fix stores (its proposal and its re-score)
    tags: RunTags
    deferred: bool = False
    critical: frozenset[str] = frozenset()
    vocabulary: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    backed: frozenset[str] = frozenset()
    # the facts and brand voice the base scan sent (`_scan_truth`), so the re-score reads the same,
    # and the product's brand name
    truth: SellerTruth = NO_TRUTH
    # the published version of an adopted listing (`_merged`), else None
    published: CanonicalListing | None = None
    undone: _Undone | None = None  # a rollback's check job: what it puts back


async def _published(uow: TenantUnitOfWork, listing: Any) -> CanonicalListing | None:
    if listing.published_version_id is None or not await is_adopted(uow, listing.id):
        return None
    row = await uow.listing_versions.get(listing.id, listing.published_version_id)
    return previous_listing(listing, row)


async def _base_ok(uow: TenantUnitOfWork, listing: Any, base_id: uuid.UUID) -> bool:
    """CD11 at load: the base is the current version, or the published one while a fix still
    starts from what is live (`live_is_base`, the rule of the scan and the request)."""
    if listing.current_version_id == base_id:
        return True
    return listing.published_version_id == base_id and await live_is_base(uow, listing)


def move_for(blocking_fields: Sequence[str], paths: Sequence[str]) -> Any:
    """D15: `blocked` only when a blocking rules item lies on a changed path (an item of a
    changed list, or a list one of whose items changed, counts), else `needs_review`."""
    return BLOCKED if any(touches(f, paths) for f in blocking_fields) else NEEDS_REVIEW


def drifted(listing: Any, request: Any) -> bool:
    """A deferred fix's listing is no longer as its `request` row recorded it (or may not be
    fixed now): any change of status, reason or approval pointer, a pause or an archive."""
    return (
        listing.status not in DEFERRED_STATUSES
        or listing.status != request.prior_status
        or listing.status_reason != request.prior_status_reason
        or listing.approved_version_id != request.prior_approved_version_id
        or listing.paused_at is not None
        or listing.archived_at is not None
    )


async def _claim_parts(
    uow: TenantUnitOfWork, listing: Any
) -> tuple[frozenset[str], dict[str, tuple[str, ...]], frozenset[str]]:
    """The critical fact keys, their claim vocabulary (the template's allowed values) and the keys
    the product backs: `health_fix_requests._claims`'s inputs, for the deterministic check."""
    critical = frozenset(await uow.product_facts.critical_keys())
    current = await uow.templates.current(listing.marketplace, listing.category)
    if current is None or not critical:
        return critical, {}, frozenset()
    specs = current.template.specs
    vocabulary = {
        key: tuple(specs[key].allowed_values or ()) for key in sorted(critical) if key in specs
    }
    facts = await uow.product_facts.resolve(listing.product_id)
    backed = frozenset() if facts is None else frozenset(backed_keys(for_rules(facts)))
    return critical, vocabulary, backed


async def _scan_truth(
    ctx: JobContext, uow: TenantUnitOfWork, scan: Any, engine: str | None
) -> SellerTruth:
    """What the base scan was judged on (`base_scan.base_truth`); a scan that no longer holds
    fails the job with `STALE_SCAN`. The request asked the same (`health_fix_requests`), so this
    catches what changed while the job waited."""
    try:
        return await base_truth(
            uow, scan, engine, request_id=ctx.request_id, tenant_id=ctx.tenant_id
        )
    except StaleScanError as stale:
        log.info("health_fix.stale_scan", job_run_id=str(ctx.job_run_id), cause=stale.cause)
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, STALE_SCAN) from None
    except RuleLoadError:
        raise _fail(ctx, ErrorCode.INTERNAL_ERROR, "The rules could not be loaded.") from None


async def _load(ctx: JobContext, payload: HealthFixPayload) -> _Loaded:
    tenant, job_id = ctx.tenant_id, ctx.job_run_id
    # the apply job re-scores nothing, so it never compares the base scan (module docstring); the
    # version is read before the transaction (the first import of the real pipeline is heavy)
    checking = payload.checked_event_id is None
    engine = health_seam.engine_version() if checking else None
    async with tenant_uow(tenant) as uow:
        job = await uow.job_runs.get_by_id(job_id)
        listing = await uow.listings.get(payload.listing_id)
        if job is None or listing is None or job.listing_id != listing.id:
            raise _fail(ctx, ErrorCode.INTERNAL_ERROR, "health fix failed")
        fix = await uow.optimization_versions.get(payload.fix_id)
        deferred = listing.status != GENERATING
        if deferred:
            request = await uow.fix_events.request_of(payload.fix_id)
            moved = request is None or drifted(listing, request)
        else:
            moved = False
        if (
            fix is None
            or fix.listing_id != listing.id
            or fix.state != "proposed"
            or fix.after_version_id is not None
            or fix.before_version_id != payload.base_version_id
            or moved
            or (deferred and payload.checked_event_id is not None)
            or await uow.listings.latest_generate_job_id(listing.id) != job_id
            or not await _base_ok(uow, listing, payload.base_version_id)
            or job.created_by is None
        ):
            raise _fail(ctx, ErrorCode.GENERATION_FAILED, CHANGED)
        row = await uow.listing_versions.get(listing.id, payload.base_version_id)
        base = previous_listing(listing, row)
        scan = await uow.health_scans.get(payload.scan_id)
        if base is None or scan is None or scan.status != "succeeded" or scan.report is None:
            raise _fail(ctx, ErrorCode.GENERATION_FAILED, CHANGED)
        try:
            report = HealthReport.model_validate(scan.report)
            rules = await load_rules(
                uow, tenant_id=tenant, marketplace=listing.marketplace, category=listing.category
            )
        except ValidationError:
            raise _fail(ctx, ErrorCode.GENERATION_FAILED, CHANGED) from None
        except RuleLoadError:
            raise _fail(ctx, ErrorCode.INTERNAL_ERROR, "The rules could not be loaded.") from None
        family = await uow.product_facts.resolve_family(listing.product_id)
        if family is None:
            raise _fail(ctx, ErrorCode.NOT_FOUND, "The product is gone.")
        critical, vocabulary, backed = await _claim_parts(uow, listing)
        defs = await uow.evaluation_defs.current(listing.marketplace, listing.category)
        # no definitions: the job ends "could not check" before it reads the truth
        truth = NO_TRUTH
        if checking and defs is not None:
            truth = await _scan_truth(ctx, uow, scan, engine)
            # the product's brand name, whatever the base was: the after-scan is a draft's, and the
            # next fix builds it again as a draft scan does (`base_scan.base_truth`)
            truth = replace(
                truth, brand_name=brand_name_of(family[0]), varies_by=varies_by_of(family[0])
            )
        return _Loaded(
            listing=listing,
            base_version_id=payload.base_version_id,
            base=base,
            report=report,
            locked=tuple(listing.locked_paths or ()),
            rules=rules,
            family=family,
            rejections=await uow.products.photo_rejections(listing.product_id),
            product=for_prompt(family[0]),
            defs=defs,
            created_by=job.created_by,
            started=job.started_at or datetime.now(UTC),
            tags=RunTags.of(FIX, listing.marketplace, await product_sku(uow, listing.product_id)),
            deferred=deferred,
            critical=critical,
            vocabulary=vocabulary,
            backed=backed,
            truth=truth,
            published=await _published(uow, listing),
            undone=await _undone(ctx, uow, payload, listing, base),
        )


async def _undone(
    ctx: JobContext,
    uow: TenantUnitOfWork,
    payload: HealthFixPayload,
    listing: Any,
    base: CanonicalListing,
) -> _Undone | None:
    """A rollback's changes, read again from the stored versions: what the request refused and
    changed since fails the job with the same sentence. None for any other fix, and for the
    apply job (it drafts the changes that were checked)."""
    if payload.rollback_of is None or payload.checked_event_id is not None:
        return None
    undone = await undone_fix(uow, payload.fix_id)
    if undone is None or undone.id != payload.rollback_of or undone.listing_id != listing.id:
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, CHANGED)
    try:
        return _Undone(
            await earlier_text(uow, listing, undone, base),
            await earlier_report(uow, undone),
            await drafted_report(uow, undone),
        )
    except RollbackRefusedError as refused:
        log.info("health_fix.rollback_stale", job_run_id=str(ctx.job_run_id), cause=refused.cause)
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, refused.message) from None


async def _reserve(ctx: JobContext) -> None:
    try:
        reserved = await budget.reserve(ctx.tenant_id, ctx.job_run_id, ctx.attempt)
    except budget.BudgetRefused as refused:
        if refused.scope == "credit" and refused.reason is not None:
            raise _fail(ctx, REASON_CODE[refused.reason], CREDIT_MESSAGES[refused.reason]) from None
        raise _fail(ctx, ErrorCode.BUDGET_EXCEEDED, "The daily AI budget is used up.") from None
    if not reserved:  # the fence moved: a newer attempt owns the row
        raise _fail(ctx, ErrorCode.INTERNAL_ERROR, "health fix failed")


async def _extend_reservation(ctx: JobContext) -> None:
    """Before a retry round: the reservation taken again against today's spend, which now holds
    the earlier rounds' run records, so the retry needs fresh room under every cap (the V1
    refusals and messages of `_reserve`). Released first, so the job's own old reservation is
    not counted twice. The room asked for is the flat V1 floor, not the round's real cost
    (module docstring, step 3)."""
    if not await budget.release(ctx.tenant_id, ctx.job_run_id, ctx.attempt):
        raise _fail(ctx, ErrorCode.INTERNAL_ERROR, "health fix failed")
    await _reserve(ctx)


def changes_digest(changes: Sequence[FixChange]) -> bytes | None:
    """One proposal's changes as a digest, the same for the same changes in any order; None for
    no changes (an answer the backend refused has nothing to compare)."""
    if not changes:
        return None
    items = sorted(
        json.dumps(c.model_dump(mode="json"), sort_keys=True, default=str) for c in changes
    )
    return hashlib.sha256("\n".join(items).encode()).digest()


async def _store_records(
    ctx: JobContext, loaded: _Loaded, records: list[AgentRunRecord]
) -> Decimal:
    """CD3: the records first, in their own transaction (invariant 7)."""
    if not records:
        return Decimal("0")
    now = datetime.now(UTC)
    stamped = [
        stamp_health_record(
            r,
            tenant_id=ctx.tenant_id,
            job_id=ctx.job_run_id,
            request_id=ctx.request_id,
            listing_id=loaded.listing.id,
            claim_started_at=loaded.started,
            now=now,
            tags=loaded.tags,
        )
        for r in records
    ]
    async with tenant_uow(ctx.tenant_id) as uow:
        for record in stamped:
            await uow.agent_runs.insert(record, reason=RUN_REASON)
    return sum((r.cost_usd for r in stamped), Decimal("0"))


def _salvage(answer: object) -> list[AgentRunRecord]:
    raw = getattr(answer, "agent_runs", None)
    if not isinstance(raw, list | tuple):
        return []
    out: list[AgentRunRecord] = []
    for item in raw[:MAX_SALVAGED_RUNS]:
        try:
            body = item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            out.append(AgentRunRecord.model_validate(body))
        except (ValidationError, ValueError, TypeError):
            return []
    return out


async def _store_raised(ctx: JobContext, loaded: _Loaded, error: object) -> Decimal | None:
    """The run records a raised `propose_fix` exception carries (`agent_runs`, the engine's way
    to report the calls it paid for before it failed), stored and metered as an answer's are.
    The re-score uses it too, for a raise and for an untrusted report's records.
    The stored records' total cost when records were stored; None when it carries none (or none
    that validate), more than `MAX_SALVAGED_RUNS` (the extra calls would go unmetered, so none are
    stored) or the store failed, so the caller keeps the reservation as the spend."""
    raw = getattr(error, "agent_runs", None)
    if isinstance(raw, list | tuple) and len(raw) > MAX_SALVAGED_RUNS:
        log.info("health_fix.raised_records_capped", job_run_id=str(ctx.job_run_id))
        return None
    records = _salvage(error)
    if not records:
        return None
    try:
        cost = await _store_records(ctx, loaded, records)
    except Exception as failure:  # never mask the seam's failure; the reservation stays
        log.error(
            "health_fix.records_not_stored",
            job_run_id=str(ctx.job_run_id),
            error=type(failure).__name__,
        )
        return None
    log.info("health_fix.raised_records", job_run_id=str(ctx.job_run_id), records=len(records))
    return cost


async def _meter_untrusted(ctx: JobContext, loaded: _Loaded, report: object) -> Decimal | None:
    """An untrusted re-score's run records, stored and metered (never as a score). Their total
    cost when they stand for the spend: stored, or an empty list (it paid for no call, so 0);
    None when it carries none that could be stored, so the reservation stays as the spend."""
    raw = getattr(report, "agent_runs", None)
    if isinstance(raw, list | tuple) and not raw:
        return Decimal("0")
    return await _store_raised(ctx, loaded, report)


@dataclass(frozen=True)
class _Proposal:
    """The engine's answer: `result` None when the backend refused it (`reason`)."""

    result: ProposeFixResult | None
    cost: Decimal
    reason: str | None = None


async def _propose(
    ctx: JobContext, loaded: _Loaded, request: ProposeFixRequest, credentials: Any
) -> _Proposal:
    try:
        answer = await asyncio.wait_for(
            fix_seam.call_propose_fix(request, credentials),
            timeout=credentials.timeout_seconds + SEAM_GRACE_S,
        )
    except TimeoutError:
        # no run record came back: the reservation stays as the spend (design 0046 2.8, metering)
        log.info("health_fix.seam_failed", job_run_id=str(ctx.job_run_id), error="TimeoutError")
        raise _fail(
            ctx, ErrorCode.JOB_TIMEOUT, "The fix took too long.", zero_reservation=False
        ) from None
    except Exception as error:  # a pipeline bug: the fix's failure, never retried
        log.info(
            "health_fix.seam_failed", job_run_id=str(ctx.job_run_id), error=type(error).__name__
        )
        stored = await _store_raised(ctx, loaded, error)
        # the records stand for the spend when stored; with none, the reservation does
        raise _fail(
            ctx, ErrorCode.INTERNAL_ERROR, "The fix failed.", zero_reservation=stored is not None
        ) from None
    if answer is None:
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, UNAVAILABLE)
    try:
        result = ProposeFixResult.model_validate(answer.model_dump(mode="json"))
    except (ValidationError, AttributeError):
        log.info("health_fix.untrusted", job_run_id=str(ctx.job_run_id), check="schema")
        cost = await _store_records(ctx, loaded, _salvage(answer))
        return _Proposal(None, cost, "schema")
    verdict = check_fix(result, request)
    cost = await _store_records(ctx, loaded, list(result.agent_runs))
    if not verdict.ok:
        log.info("health_fix.untrusted", job_run_id=str(ctx.job_run_id), check=verdict.reason)
        return _Proposal(None, cost, verdict.reason)
    return _Proposal(result, cost)


@dataclass(frozen=True)
class _Score:
    target: ScanTarget
    report: HealthReport
    digest: bytes
    cost: Decimal
    found: FindingSet
    pack_version: int | None = None


def round_request_id(request_id: str, number: int) -> str:
    """The request id a round sends: the job's for round 1, a distinct one for each retry, so an
    engine that keys its run records on the request id gives every round its own records and
    every round's spend is metered (the backend stamps the job's own request id on them)."""
    return request_id if number == 1 else f"{request_id[:120]}:r{number}"


def fix_version(loaded: _Loaded, merged: CanonicalListing, version_id: uuid.UUID) -> SourceVersion:
    """The unsaved fix version as the marketplace check and the re-score read it: the number it
    will take (CanonicalListing needs >= 1) and the template the persist pins."""
    return SourceVersion(
        version_id,
        loaded.base.version + 1,
        merged.model_dump(mode="json"),
        loaded.rules.template_id,
    )


def base_version(loaded: _Loaded) -> SourceVersion:
    """The fix's base as the marketplace check reads it next to the fix version: the same
    template pin, so the two checks differ only by the fix's changes."""
    return SourceVersion(
        loaded.base_version_id,
        loaded.base.version,
        loaded.base.model_dump(mode="json"),
        loaded.rules.template_id,
    )


async def market_findings(
    ctx: JobContext,
    loaded: _Loaded,
    merged: CanonicalListing,
    version_id: uuid.UUID,
    rules_report: Any,
) -> FindingSet:
    """The findings of the merged draft exactly as a draft scan computes them: the rules report
    and the marketplace check of the unsaved version (`draft_market_report`, with the stored PTD
    flag), so a fix's after-score reads the same A08/C05 inputs as the scan it fixes. A read
    that fails gives the check `no_data` ("could not run"), never a pass."""
    defs = set() if loaded.defs is None else {c.check_id for c in loaded.defs.checks}
    schema_report, stored = None, True
    try:
        async with tenant_uow(ctx.tenant_id) as uow:
            source = await uow.listings.preview_source(
                loaded.listing.id, version=fix_version(loaded, merged, version_id)
            )
            if source is not None:
                schema_report, stored = await draft_market_report(uow, source)
    except Exception as exc:  # no verdict: C05 no_data below, never a pass
        log.info(
            "health_fix.market_report_failed",
            job_run_id=str(ctx.job_run_id),
            error=type(exc).__name__,
        )
        schema_report, stored = None, True
    scored = for_health(rules_report, loaded.rules.ruleset)
    return draft_findings(scored, schema_report, defs=defs, schema_stored=stored)


class _Unscored(JobFailed):
    """`_unscored`'s failure. `cost`: the run records stored for the failed re-score, so its
    round's event counts them."""

    def __init__(self, failed: JobFailed, cost: Decimal) -> None:
        super().__init__(failed.report, zero_reservation=failed.zero_reservation)
        self.cost = cost


def _unscored(
    ctx: JobContext, *, zero_reservation: bool = True, cost: Decimal = Decimal("0")
) -> JobFailed:
    """`zero_reservation=False` when the re-score may have paid for calls no stored record
    stands for (it raised or timed out, or its untrusted report's records were not stored): the
    reservation stays as that spend (module docstring, metering). `cost`: the records stored."""
    log.info("health_fix.unscored", job_run_id=str(ctx.job_run_id))
    failed = _fail(ctx, ErrorCode.GENERATION_FAILED, UNSCORED, zero_reservation=zero_reservation)
    return _Unscored(failed, cost)


async def _rescore(
    ctx: JobContext,
    loaded: _Loaded,
    merged: CanonicalListing,
    version_id: uuid.UUID,
    rules_report: Any,
    credentials: Any,
    request_id: str | None = None,
) -> _Score:
    """The merged draft scored as the version it will be. With no trusted score the fix fails
    closed (`_unscored`): it never drafts a version a person could approve."""
    defs = loaded.defs
    if defs is None:
        log.info("health_fix.rescore_unavailable", job_run_id=str(ctx.job_run_id), cause="defs")
        raise _unscored(ctx)
    listing = loaded.listing
    found = await market_findings(ctx, loaded, merged, version_id, rules_report)
    now = datetime.now(UTC)  # one clock: the pack version and the request's `as_of` (W3C-14)
    health, ref = build_draft_health_listing(
        merged,
        listing_id=listing.id,
        listing_version_id=version_id,
        category=listing.category,
        pack_version=packs.pack_version(listing.category, now),
    )
    request = EvaluateRequest(
        request_id=request_id or ctx.request_id,
        tenant_id=ctx.tenant_id,
        as_of=now,
        listing=with_seller_truth(health, loaded.truth),
        ref=ref,
        checks_version=defs.checks_version,
        dimensions=list(defs.dimensions),
        checks=list(defs.checks),
        deterministic_findings=list(found.findings),
    )
    try:
        report = await asyncio.wait_for(
            health_seam.call_evaluate_listing(request, credentials),
            timeout=credentials.timeout_seconds + SEAM_GRACE_S,
        )
    except Exception as error:  # a failed or timed-out score: the fix fails closed
        log.info(
            "health_fix.rescore_unavailable",
            job_run_id=str(ctx.job_run_id),
            cause=type(error).__name__,
        )
        # the judge calls it may have paid for: the records a raise carries stand for them when
        # stored; a timeout, or a raise with none, keeps the reservation as the spend
        stored = (
            None if isinstance(error, TimeoutError) else await _store_raised(ctx, loaded, error)
        )
        raise _unscored(
            ctx, zero_reservation=stored is not None, cost=stored or Decimal("0")
        ) from None
    if report is None:
        log.info("health_fix.rescore_unavailable", job_run_id=str(ctx.job_run_id), cause="seam")
        raise _unscored(ctx)
    gates = frozenset(c.check_id for c in request.checks if c.hard_gate)
    checked = check_report(report, request, defs_hard_gates=gates)
    if isinstance(checked, str):
        log.info("health_fix.rescore_untrusted", job_run_id=str(ctx.job_run_id), check=checked)
        # never stored as a score, but its run records are metered (as the scan job salvages
        # an untrusted report's); with none stored, the reservation stays as the spend
        metered = await _meter_untrusted(ctx, loaded, report)
        raise _unscored(ctx, zero_reservation=metered is not None, cost=metered or Decimal("0"))
    cost = await _store_records(ctx, loaded, list(rf.agent_runs(checked)))
    target = ScanTarget(
        scan_id=uuid.uuid4(),
        job_id=ctx.job_run_id,
        reason="fix_verify",
        listing_id=listing.id,
        listing_version_id=version_id,
    )
    return _Score(target, checked, input_digest(request), cost, found, health.category_pack_version)


# ---- the four checks, in rounds (DOC 2.13) ----


@dataclass(frozen=True)
class _Round:
    """One round's outcome: its `FixValidation` and what the round made."""

    validation: FixValidation
    version_id: uuid.UUID
    cost: Decimal = Decimal("0")
    changes: tuple[FixChange, ...] = ()
    merged: CanonicalListing | None = None
    paths: tuple[str, ...] = ()
    fixes: tuple[FixRecord, ...] = ()  # what the fix without AI dropped to fit (`_fitted`)
    rules_report: Any = None
    score: _Score | None = None
    final: bool = False  # no retry: the re-score or the marketplace check cannot run
    repeated: bool = False  # the same changes as an earlier failed round: no check ran
    empty: bool = False  # the engine proposed no change at all: no retry, NO_CHANGE
    # a final round whose failed re-score may have paid for calls no stored record stands for
    keep_reservation: bool = False


def _claims(loaded: _Loaded, listing: CanonicalListing) -> Callable[[str], str | None]:
    if not loaded.vocabulary:
        return lambda _path: None
    return unbacked_claims(
        lambda path: value_at(listing, path),
        loaded.vocabulary,
        loaded.backed,
        fields=loaded.critical,
    )


def _merged(loaded: _Loaded, changes: Sequence[FixChange]) -> CanonicalListing:
    """The base with the changes, as the persist will store it: on an adopted listing the text a
    change blanked keeps its published value (`adopted_generated`). So the text that is checked and
    scored is the text that is saved, and the after-scan can be built again from it."""
    merged = apply_changes(loaded.base, list(changes), loaded.locked)
    if loaded.published is None:
        return merged
    return keep_published_text(loaded.published, merged)


def _fitted(
    loaded: _Loaded, changes: Sequence[FixChange]
) -> tuple[CanonicalListing, tuple[FixRecord, ...]]:
    """`_merged` with the keyword lists the changes wrote fitted by the fix a generation runs
    (`auto_fix`), and its records. A list they did not write or the seller locked stays as it is.
    On an adopted listing a list the fix would empty is held too: the save gives it its published
    text back (`keep_published_text`), so the text checked here stays the text that is saved. The
    check job and the apply job both read it, a rollback's too, so both have the same text."""
    merged = _merged(loaded, changes)
    written = [c.field_path for c in changes if c.field_path in KEYWORD_FIELDS]
    if not written:
        return merged, ()
    from app.workers.generation import held_by_scope  # an import cycle at module level

    held = held_by_scope(written, loaded.locked)
    for _ in KEYWORD_FIELDS:  # at most one pass more for each list held back
        out = auto_fix(
            merged,
            lambda one: _rules(loaded, one),
            FixContext(
                ruleset=loaded.rules.ruleset,
                template=loaded.rules.template,
                critical_keys=loaded.critical,
                locked=held,
            ),
        )
        emptied = adopted_removed_paths(loaded.published, out.listing)
        if not emptied:
            return out.listing, out.records
        held = held | set(emptied)
    return merged, ()


def _no_room(loaded: _Loaded, targets: Sequence[str]) -> str | None:
    """What the seller reads when the keyword list this fix may not change (locked, or not asked
    for) is over the limit alone: whatever is written in the other one, the value stays too long.
    A fix with other targets as well is refused too: every targeted issue must be solved, and no
    change of its keyword list can be."""
    kept = [p for p in KEYWORD_FIELDS if not touches(p, targets)]
    if len(kept) != 1:  # no keyword target, or both lists may change
        return None
    limits = [
        cast("MaxLength", rule.rule_def).limit
        for rule in loaded.rules.ruleset.rules
        if rule.enabled and rule.severity is Severity.ERROR and limits_sent_keywords(rule)
    ]
    others: dict[str, list[str]] = {
        p.removeprefix("keywords."): [] for p in KEYWORD_FIELDS if p not in kept
    }
    size = sent_keyword_bytes(loaded.base.keywords.model_copy(update=others))
    if not limits or size <= min(limits):
        return None
    return NO_ROOM.format(field=field_label(kept[0]), size=size, limit=min(limits))


def _rules(loaded: _Loaded, merged: CanonicalListing) -> Any:
    """The Rules Engine on the merged draft exactly as a draft scan of it runs it."""
    return run_rules(merged, loaded.family[0], loaded.rules, rejections=loaded.rejections)


def deterministic(
    loaded: _Loaded, merged: CanonicalListing, rules_report: Any, paths: Any
) -> FixCheck:
    """Step 1 on a merged listing (`fix_checks.deterministic_check`)."""
    return fc.deterministic_check(
        rules_report,
        paths,
        critical=loaded.critical,
        claim_before=_claims(loaded, loaded.base),
        claim_after=_claims(loaded, merged),
    )


async def _round(
    ctx: JobContext,
    loaded: _Loaded,
    request: ProposeFixRequest,
    credentials: Any,
    number: int = 1,
    seen: Collection[bytes] = (),
) -> _Round:
    """One round. `seen`: the change digests of the earlier failed rounds; a proposal with one
    of them runs no check (`repeated`)."""
    version_id = uuid.uuid4()
    rid = round_request_id(request.request_id, number)
    if rid != request.request_id:
        request = request.model_copy(update={"request_id": rid})
    proposal = await _propose(ctx, loaded, request, credentials)
    cost = proposal.cost

    def stop(check: FixCheck, **kw: Any) -> _Round:
        return _Round(fc.validation_of([check]), version_id, cost, **kw)

    result = proposal.result
    if result is None:
        return stop(fc.failed("deterministic", [OFF_CONTRACT]))
    changes = tuple(result.changes)
    if not changes:  # nothing proposed: a retry would pay for the same answer
        log.info("health_fix.no_change", job_run_id=str(ctx.job_run_id), round=number)
        return stop(fc.failed("deterministic", [NO_CHANGE]), empty=True)
    if seen and changes_digest(changes) in seen:
        log.info("health_fix.repeated", job_run_id=str(ctx.job_run_id), round=number)
        return stop(fc.failed("deterministic", [REPEATED]), changes=changes, repeated=True)
    issue_keys = list(request.issue_keys)

    def compare(
        score: HealthReport, merged: CanonicalListing, paths: Sequence[str]
    ) -> list[FixCheck]:
        rescored = fc.rescore_check(loaded.report, score, issue_keys)
        if rescored.outcome != "passed":
            return [rescored]
        regression = fc.regression_check(
            loaded.report,
            score,
            issue_keys,
            paths,
            list(request.target_fields),
            judges=_judge_inputs(loaded.defs),
            restored=_restored(loaded, merged),
        )
        return [rescored, regression]

    return await _check_changes(ctx, loaded, changes, credentials, version_id, rid, cost, compare)


# steps 3 and 4 on the re-score: (its report, the merged draft, the changed paths) -> the checks
_Compare = Callable[[HealthReport, CanonicalListing, Sequence[str]], list[FixCheck]]


async def _check_changes(
    ctx: JobContext,
    loaded: _Loaded,
    changes: tuple[FixChange, ...],
    credentials: Any,
    version_id: uuid.UUID,
    rid: str,
    cost: Decimal,
    compare: _Compare,
) -> _Round:
    """The four checks on `changes`, in order; `cost`: what the round spent before them."""

    def stop(check: FixCheck, **kw: Any) -> _Round:
        return _Round(fc.validation_of([check]), version_id, cost, **kw)

    try:
        merged, fixes = _fitted(loaded, changes)
    except (ValidationError, ValueError):
        log.info("health_fix.untrusted", job_run_id=str(ctx.job_run_id), check="caps")
        return stop(fc.failed("deterministic", [OVER_CAP]), changes=changes)
    paths = tuple(changed_paths(loaded.base, merged, [c.field_path for c in changes]))
    if not paths:
        log.info("health_fix.no_change", job_run_id=str(ctx.job_run_id))
        # an answer that only added terms past the limit: a retry would pay for the same
        return stop(fc.failed("deterministic", [NO_CHANGE]), changes=changes, empty=bool(fixes))
    rules_report = _rules(loaded, merged)
    made: dict[str, Any] = {
        "changes": changes,
        "merged": merged,
        "paths": paths,
        "fixes": fixes,
        "rules_report": rules_report,
    }
    det = deterministic(loaded, merged, rules_report, paths)
    if det.outcome != "passed":
        return stop(det, **made)
    market = await fix_market.marketplace_validate(
        ctx.tenant_id,
        loaded.listing,
        fix_version(loaded, merged, version_id),
        base_version(loaded),
    )
    if market.outcome not in ("passed", "not_validated"):
        final = fix_market.could_not_run(market)  # no verdict on the version: no retry
        return _Round(fc.validation_of([det, market]), version_id, cost, final=final, **made)
    try:
        score = await _rescore(ctx, loaded, merged, version_id, rules_report, credentials, rid)
    except JobFailed as failed:  # the re-score could not run or was not trusted: fail closed
        checks = [det, market, fc.unavailable_rescore()]
        keep = not failed.zero_reservation
        if isinstance(failed, _Unscored):  # the records it stored count in the round's event
            cost += failed.cost
        return _Round(
            fc.validation_of(checks), version_id, cost, final=True, keep_reservation=keep, **made
        )
    cost += score.cost
    checks = [det, market, *compare(score.report, merged, paths)]
    return _Round(fc.validation_of(checks), version_id, cost, score=score, **made)


def _restored(loaded: _Loaded, merged: CanonicalListing) -> list[str]:
    """On an adopted listing, every field of the merged draft that differs from the base, the
    published text `_merged` put back included. A Kuinn listing has none."""
    if loaded.published is None:
        return []
    return sorted(edited_paths(loaded.base, merged))


def _judge_inputs(defs: Any) -> dict[str, tuple[str, ...]]:
    """The declared inputs of each check only a model scores (`fix_checks._judge_noise`)."""
    if defs is None:
        return {}
    return {c.check_id: tuple(c.required_inputs) for c in defs.checks if c.check_type == "judge"}


def _code_checks(defs: Any) -> frozenset[str]:
    """The checks code alone scores, with no model part."""
    if defs is None:
        return frozenset()
    return frozenset(c.check_id for c in defs.checks if c.check_type == "code")


def _json_or_none(value: Any) -> Any:
    """A jsonb value that fits its CHECK, else None (the event keeps the verdict either way)."""
    if value is None:
        return None
    return value if len(json.dumps(value, default=str)) <= MAX_EVENT_JSON else None


def _event(
    ctx: JobContext,
    rnd: _Round,
    number: int,
    *,
    version_id: uuid.UUID | None,
    with_report: bool,
    cost: Decimal | None = None,
    reason_code: str | None = None,
) -> dict[str, Any]:
    """The columns of one `validation` event (0046/05: the verdict is the FixValidation's)."""
    changes = [c.model_dump(mode="json") for c in rnd.changes]
    report = rf.stored_report(rnd.score.report) if with_report and rnd.score else None
    extra = {} if reason_code is None else {"reason_code": reason_code}
    return {
        **extra,
        "round": number,
        "validation": rnd.validation.model_dump(mode="json"),
        "passed": rnd.validation.passed,
        "changes": _json_or_none(changes) if changes else None,
        "report": _json_or_none(report),
        "version_id": version_id,
        "cost_usd": rnd.cost if cost is None else cost,
        "job_run_id": ctx.job_run_id,
    }


async def _record_failed(
    ctx: JobContext, loaded: _Loaded, fix_id: uuid.UUID, rnd: _Round, number: int
) -> None:
    """A failed round's event, in its own transaction (like the CD3 records), so the job's
    failure keeps it."""
    async with tenant_uow(ctx.tenant_id) as uow:
        await uow.fix_events.add_event(
            fix_id,
            loaded.listing.id,
            "validation",
            id=uuid.uuid4(),
            **_event(ctx, rnd, number, version_id=None, with_report=True),
        )
    log.info(
        "health_fix.round_failed",
        job_run_id=str(ctx.job_run_id),
        fix_id=str(fix_id),
        round=number,
        check=next(
            (c.check for c in rnd.validation.checks if c.outcome in ("failed", "unavailable")),
            None,
        ),
    )


def unsafe_message(rnd: _Round, head: str = fc.UNSAFE) -> str:
    """What the seller reads when the fix is dropped (DOC 2.13): the first reason of the check that
    stopped `rnd`, in the words the fix history uses (`fix_reasons`). `rnd.validation` keeps the
    reasons the engine reads."""
    try:
        report = rf.stored_report(rnd.score.report) if rnd.score else None
        checks = rnd.validation.checks
        said = seller_reasons([c.model_dump(mode="json") for c in checks], report)
        worded = [
            check.model_copy(update={"reasons": one["reasons"]})
            for check, one in zip(checks, said, strict=True)
        ]
        reasons = fc.failure_reasons(rnd.validation.model_copy(update={"checks": worded}))
    except Exception as exc:  # the wording must never turn a clean drop into a crashed job
        log.warning("health_fix.reason_unworded", error_class=type(exc).__name__)
        return f"{head}."
    return f"{head}: {reasons[0]}" if reasons else f"{head}."


async def _checked(
    ctx: JobContext,
    loaded: _Loaded,
    payload: HealthFixPayload,
    request: ProposeFixRequest,
    credentials: Any,
) -> tuple[_Round, int]:
    """Rounds until one passes (`fix_checks.MAX_FIX_ROUNDS`); the passing round and its number.
    A retry takes its reservation again first; a retry that repeats an earlier failed round's
    changes ends the rounds with that round's reasons, and an answer with no changes ends them
    with `NO_CHANGE` (module docstring, step 3). Each retry's request carries the verdicts of the
    rounds before it (`failed_rounds`), so the engine knows what stopped them."""
    rnd: _Round | None = None
    verdicts: list[FixValidation] = []
    failed: dict[bytes, _Round] = {}
    for number in range(1, fc.MAX_FIX_ROUNDS + 1):
        if number > 1:
            await _extend_reservation(ctx)
            request = request.model_copy(update={"failed_rounds": list(verdicts)})
        rnd = await _round(ctx, loaded, request, credentials, number, seen=frozenset(failed))
        if rnd.validation.passed:
            return rnd, number
        await _record_failed(ctx, loaded, payload.fix_id, rnd, number)
        if rnd.final:
            raise _unscored(ctx, zero_reservation=not rnd.keep_reservation)
        if rnd.empty:
            raise _fail(ctx, ErrorCode.GENERATION_FAILED, NO_CHANGE)
        digest = changes_digest(rnd.changes)
        if rnd.repeated and digest is not None:
            log.info(
                "health_fix.dropped", job_run_id=str(ctx.job_run_id), fix_id=str(payload.fix_id)
            )
            raise _fail(ctx, ErrorCode.GENERATION_FAILED, unsafe_message(failed[digest]))
        if digest is not None:
            failed.setdefault(digest, rnd)
        verdicts.append(rnd.validation)
    if rnd is None:  # MAX_FIX_ROUNDS >= 1: never
        raise _unscored(ctx)
    log.info("health_fix.dropped", job_run_id=str(ctx.job_run_id), fix_id=str(payload.fix_id))
    raise _fail(ctx, ErrorCode.GENERATION_FAILED, unsafe_message(rnd))


async def _checked_rollback(
    ctx: JobContext,
    loaded: _Loaded,
    undone: _Undone,
    payload: HealthFixPayload,
    credentials: Any,
) -> _Round:
    """A rollback's only round: its changes are known, so there is nothing to propose or to try
    again. The first two checks are any fix's; the last two are `fix_checks.rollback_checks`."""

    def compare(
        score: HealthReport, merged: CanonicalListing, paths: Sequence[str]
    ) -> list[FixCheck]:
        return fc.rollback_checks(
            undone.report,
            loaded.report,
            score,
            paths,
            payload.target_fields,
            judges=_judge_inputs(loaded.defs),
            restored=_restored(loaded, merged),
            unscorable=fc.draft_unscorable(undone.drafted, _code_checks(loaded.defs)),
        )

    rnd = await _check_changes(
        ctx,
        loaded,
        undone.changes,
        credentials,
        uuid.uuid4(),
        ctx.request_id,
        Decimal("0"),
        compare,
    )
    if rnd.validation.passed:
        return rnd
    await _record_failed(ctx, loaded, payload.fix_id, rnd, 1)
    if rnd.final:
        raise _unscored(ctx, zero_reservation=not rnd.keep_reservation)
    log.info("health_fix.dropped", job_run_id=str(ctx.job_run_id), fix_id=str(payload.fix_id))
    raise _fail(ctx, ErrorCode.GENERATION_FAILED, unsafe_message(rnd, fc.UNSAFE_ROLLBACK))


# ---- passed: draft the version, or hand a deferred fix to its apply job ----


@dataclass(frozen=True)
class _Draft:
    merged: CanonicalListing
    paths: tuple[str, ...]
    rules_report: Any
    version_id: uuid.UUID
    score: _Score
    validation: FixValidation
    number: int
    changes: tuple[FixChange, ...]
    event_cost: Decimal  # the passing event's cost: the round's, or 0 when the check job kept it
    blocked: bool = False  # the apply job's deterministic re-check no longer passes
    reason_code: str | None = None  # `APPLIED` on the apply job's event
    fixes: tuple[FixRecord, ...] = ()


def _draft(ctx: JobContext, loaded: _Loaded, payload: HealthFixPayload, draft: _Draft) -> Outcome:
    """The version, the after-scan, `set_after`, the passing event of that version and the fix
    `proposed -> validated`, in the wrapper's fenced terminal transaction."""
    listing = loaded.listing
    paths, version_id, score = draft.paths, draft.version_id, draft.score
    move = (
        BLOCKED
        if draft.blocked
        else move_for([item.field for item in draft.rules_report.blocking], paths)
    )
    out: dict[str, Any] = {
        "listing_version_id": str(version_id),
        "status": move.to,
        "mode": "health_fix",
        "fix_id": str(payload.fix_id),
        "changed_paths": list(paths),
        "after_scan_id": str(score.target.scan_id),
        "round": draft.number,
    }
    rules, family = loaded.rules, loaded.family
    plan = PersistPlan(
        tenant_id=ctx.tenant_id,
        job_id=ctx.job_run_id,
        listing_id=listing.id,
        marketplace=Marketplace(listing.marketplace),
        request_id=ctx.request_id,
        created_by=loaded.created_by,
        move=move,
        pins=Pins(
            rules_version=rules.ruleset.rules_version,
            template_id=rules.template_id,
            template_version=rules.template_version,
            facts_digest=listing_facts_digest(*family),
        ),
        listing=draft.merged,
        recheck=draft.rules_report,
        fixes=draft.fixes,  # the trail: the version's review says what was dropped
        version_id=version_id,
        result=out,
        template=rules.template,
        origin="regeneration",
        changed_paths=paths,
        run_reason=RUN_REASON,
        run_scope=paths,
        parent_version_id=loaded.base_version_id,
        firm_block=draft.blocked,
    )
    base_persist = make_persist(plan)
    fix_id = payload.fix_id
    passing = _Round(draft.validation, version_id, changes=draft.changes, score=score)

    async def persist(uow: TenantUnitOfWork) -> None:
        await base_persist(uow)
        if out.get("listing_version_id") is None:  # not the owner any more: no version
            await reject_superseded(uow, fix_id, listing.id, ["proposed"], datetime.now(UTC))
            return
        version = await uow.listing_versions.get(listing.id, version_id)
        if version is None:
            raise RuntimeError("the fix version was not saved")
        await store_report(
            uow,
            score.target,
            score.report,
            digest=score.digest,
            cost_usd=score.cost,
            found=score.found,
            mirror=None,
            category_pack_version=score.pack_version,
        )
        digest = content_digest(dict(version.content_json or {}))
        if not await uow.optimization_versions.set_after(
            fix_id, version_id, digest, score.target.scan_id
        ):
            raise RuntimeError("the fix was drafted already")  # roll the whole write back
        await uow.fix_events.add_event(
            fix_id,
            listing.id,
            "validation",
            id=uuid.uuid4(),
            **_event(
                ctx,
                passing,
                draft.number,
                version_id=version_id,
                with_report=False,
                cost=draft.event_cost,
                reason_code=draft.reason_code,
            ),
        )
        if not await uow.optimization_versions.move(
            fix_id, from_states=["proposed"], to="validated", at=datetime.now(UTC)
        ):
            raise RuntimeError("the fix moved on")
        log.info(
            "health_fix.drafted",
            job_run_id=str(ctx.job_run_id),
            fix_id=str(fix_id),
            listing_version_id=str(version_id),
        )

    return Outcome("succeeded", out, persist=persist, zero_reservation=True)


def apply_job_key(fix_id: uuid.UUID) -> str:
    return hashlib.sha256(f"health_fix_apply:{fix_id}".encode()).hexdigest()


def _hand_over(
    ctx: JobContext, loaded: _Loaded, payload: HealthFixPayload, rnd: _Round, number: int
) -> Outcome:
    """A deferred fix that passed (module docstring, step 4)."""
    score = rnd.score
    if score is None:  # a passing round always has its score
        raise _unscored(ctx)
    listing_id, fix_id = loaded.listing.id, payload.fix_id
    out: dict[str, Any] = {
        "listing_version_id": None,
        "status": GENERATING,
        "mode": "health_fix",
        "fix_id": str(fix_id),
        "changed_paths": list(rnd.paths),
        "round": number,
    }
    handed: list[tuple[Any, HealthFixPayload]] = []  # the locked listing and the apply payload

    async def persist(uow: TenantUnitOfWork) -> None:
        listing = await uow.listings.get_for_update(listing_id)
        request = await uow.fix_events.request_of(fix_id)
        fix = await uow.optimization_versions.get(fix_id)
        event = _event(ctx, rnd, number, version_id=None, with_report=True)
        if (
            listing is None
            or request is None
            or fix is None
            or fix.state != "proposed"
            or fix.after_version_id is not None
            or drifted(listing, request)
            or listing.current_version_id != loaded.listing.current_version_id
            or await uow.listings.latest_generate_job_id(listing_id) != ctx.job_run_id
        ):
            # the listing moved under the check: keep the verdict, drop the fix, move nothing
            if fix is not None:
                await uow.fix_events.add_event(
                    fix_id, listing_id, "validation", id=uuid.uuid4(), **event
                )
                await reject_superseded(uow, fix_id, listing_id, ["proposed"], datetime.now(UTC))
            out.update({"status": None, "discarded": True})
            log.info("health_fix.listing_changed", job_run_id=str(ctx.job_run_id))
            return
        checked = await uow.fix_events.add_event(
            fix_id, listing_id, "validation", id=uuid.uuid4(), **event
        )
        apply = HealthFixPayload(
            listing_id=listing_id,
            base_version_id=payload.base_version_id,
            fix_id=fix_id,
            scan_id=payload.scan_id,
            issue_keys=payload.issue_keys,
            target_fields=payload.target_fields,
            rollback_of=payload.rollback_of,
            checked_event_id=checked.id,
            version_id=rnd.version_id,
            after_scan_id=score.target.scan_id,
            after_digest=score.digest.hex(),
            after_pack_version=score.pack_version,
        )
        handed.append((listing, apply))

    async def after(uow: TenantUnitOfWork) -> None:
        # after the terminal write: while this job is `running`, `ux_job_runs_live` refuses a
        # second `listing_generate` job on the listing, and the `auto_fix` move needs that job
        # queued first (LST01). A raise rolls the persist and the terminal write back too.
        if not handed:
            return  # the listing moved under the check: no apply job, nothing moves
        [(listing, apply)] = handed
        enqueued = await uow.job_runs.enqueue(
            EnqueueSpec(
                kind=JobKind.LISTING_GENERATE,
                entity_type="listing",
                entity_id=listing_id,
                listing_id=listing_id,
                created_by=loaded.created_by,
                job_key=apply_job_key(fix_id),
                payload=dump(apply),
            )
        )
        if not enqueued.created:
            raise RuntimeError("the fix's apply job exists already")  # roll the write back
        await uow.listings.move(  # the persist holds the listing's lock in this transaction
            listing,
            to=GENERATING,
            event="auto_fix",
            actor=JobActor(ctx.job_run_id),
            clear_approval=True,
        )
        log.info(
            "health_fix.validated",
            job_run_id=str(ctx.job_run_id),
            fix_id=str(fix_id),
            apply_job_id=str(enqueued.job.id),
        )

    return Outcome("succeeded", out, persist=persist, zero_reservation=True, after=after)


async def _run_apply(ctx: JobContext, payload: HealthFixPayload) -> Outcome:
    """The apply job of a deferred fix (module docstring)."""
    loaded = await _load(ctx, payload)
    async with tenant_uow(ctx.tenant_id) as uow:
        event = await uow.fix_events.get_by_id(payload.checked_event_id)  # type: ignore[arg-type]
    if (
        event is None
        or event.kind != "validation"
        or not event.passed
        or event.fix_id != payload.fix_id
        or event.version_id is not None
        or event.round is None
        or payload.version_id is None
        or payload.after_scan_id is None
        or payload.after_digest is None
    ):
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, CHANGED)
    try:
        validation = FixValidation.model_validate(event.validation)
        changes = tuple(FixChange.model_validate(c) for c in event.changes or ())
        report = HealthReport.model_validate(event.report)
        merged, fixes = _fitted(loaded, changes)
    except (ValidationError, ValueError, TypeError):
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, CHANGED) from None
    paths = tuple(changed_paths(loaded.base, merged, [c.field_path for c in changes]))
    rules_report = _rules(loaded, merged)
    if not validation.passed or not paths:
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, CHANGED)
    det = deterministic(loaded, merged, rules_report, paths)
    blocked = det.outcome != "passed"
    if blocked:  # the world moved since the check: a person sees it blocked (module docstring)
        log.warning(
            "health_fix.apply_recheck_failed",
            job_run_id=str(ctx.job_run_id),
            fix_id=str(payload.fix_id),
        )
    found = await market_findings(ctx, loaded, merged, payload.version_id, rules_report)
    score = _Score(
        ScanTarget(
            scan_id=payload.after_scan_id,
            job_id=ctx.job_run_id,
            reason="fix_verify",
            listing_id=loaded.listing.id,
            listing_version_id=payload.version_id,
        ),
        report,
        bytes.fromhex(payload.after_digest),
        event.cost_usd,
        found,
        payload.after_pack_version,  # the re-score request's, as the check job had it
    )
    draft = _Draft(
        merged,
        paths,
        rules_report,
        payload.version_id,
        score,
        validation,
        event.round,
        changes,
        Decimal("0"),
        blocked=blocked,
        reason_code=APPLIED,
        fixes=fixes,
    )
    return _draft(ctx, loaded, payload, draft)


async def run_health_fix(ctx: JobContext) -> Outcome:
    try:
        payload = HealthFixPayload.model_validate(ctx.payload)
    except ValidationError:
        raise _fail(ctx, ErrorCode.INTERNAL_ERROR, "health fix failed") from None
    if payload.checked_event_id is not None:  # the apply job: no switch, reservation or model
        return await _run_apply(ctx, payload)
    # 0. the switches, for this job's tenant: either off (or a tenant outside the pilot) drafts
    # nothing, reserves nothing and calls no model; the terminal hook rejects the fix
    settings = get_settings()
    if not v2_feature_on(FLAG, ctx.tenant_id, settings) or not v2_feature_on(
        FIXES_FLAG, ctx.tenant_id, settings
    ):
        log.info("health_fix.unavailable", job_run_id=str(ctx.job_run_id), cause="switch")
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, UNAVAILABLE)
    # 1. load, before any reservation
    loaded = await _load(ctx, payload)
    if loaded.defs is None:  # no checks for the category: the fix could never be re-scored
        log.info("health_fix.rescore_unavailable", job_run_id=str(ctx.job_run_id), cause="defs")
        raise _unscored(ctx)
    from app.services.pipeline_deps import SeamPortError, health_credentials

    try:
        credentials = health_credentials(settings)
    except SeamPortError:
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, UNAVAILABLE) from None
    if loaded.undone is not None:  # a rollback: no proposal, one round
        await _reserve(ctx)
        rnd = await _checked_rollback(ctx, loaded, loaded.undone, payload, credentials)
        return _passed(ctx, loaded, payload, rnd, 1)
    targets = [t for t in payload.target_fields if not covered(t, loaded.locked)]
    try:
        request = ProposeFixRequest(
            request_id=ctx.request_id,
            tenant_id=ctx.tenant_id,
            listing=loaded.base,
            product=loaded.product,
            report=loaded.report,
            issue_keys=list(payload.issue_keys),
            target_fields=targets,
            locked_paths=list(loaded.locked),
            checks_version=rf.checks_version(loaded.report),
        )
    except ValidationError:  # every target locked since the request, or an issue gone
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, CHANGED) from None
    full = _no_room(loaded, targets)
    if full is not None:
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, full)
    # 2. reserve, 3. the rounds of proposal and checks
    await _reserve(ctx)
    rnd, number = await _checked(ctx, loaded, payload, request, credentials)
    return _passed(ctx, loaded, payload, rnd, number)


def _passed(
    ctx: JobContext, loaded: _Loaded, payload: HealthFixPayload, rnd: _Round, number: int
) -> Outcome:
    """Step 4: hand a deferred fix to its apply job, else draft it here."""
    if loaded.deferred:
        return _hand_over(ctx, loaded, payload, rnd, number)
    if rnd.score is None or rnd.merged is None:
        raise _unscored(ctx)
    draft = _Draft(
        rnd.merged,
        rnd.paths,
        rnd.rules_report,
        rnd.version_id,
        rnd.score,
        rnd.validation,
        number,
        rnd.changes,
        rnd.cost,
        fixes=rnd.fixes,
    )
    return _draft(ctx, loaded, payload, draft)
