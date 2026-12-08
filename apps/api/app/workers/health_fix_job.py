"""The body of a listing-health fix (v2-5 T19, T20; CD1-CD3, B4, B5, D12, D15).

A `listing_generate` job with payload `HealthFixPayload` (`mode health_fix`), routed here by
`run_listing_generate` before any reservation. In order:

0. **Switch**: `v2_feature_on("LISTING_HEALTH_ENABLED", <the job's tenant>)` false ->
   `GENERATION_FAILED` "Fixes are not available yet." (no reservation, no model call).
1. **Load** (one read transaction): the job, the listing (`generating`, this job its newest
   generate job), the fix row (`proposed`, not drafted, of this listing, built on
   `base_version_id`), the base still valid (the current version, or under PLAN D23 the
   published version while a rejected fix's version is current), the scan's stored report, the
   locks, the rules, the product projection the generation context uses (`for_prompt`, so no
   credential or contact key reaches the seam, invariant 6) and the health definitions. Any
   mismatch -> `GENERATION_FAILED` "The listing changed. Try again." before any reservation (a
   payload whose fix row is gone is refused the same way: the rollout guard).
2. **Reserve** the generation amount (V1 refusals and messages).
3. **Seam**: `fix_seam.call_propose_fix` under a timeout. Timeout -> `JOB_TIMEOUT`; raise ->
   `INTERNAL_ERROR` (`health_fix.seam_failed`); none installed -> `GENERATION_FAILED` "Fixes
   are not available yet.".
4. **Trust** (`fix_trust.check_fix`): untrusted -> `GENERATION_FAILED`
   (`health_fix.untrusted`, ids only). The run records are stamped from the job and committed
   first in their own transaction either way (CD3, invariant 7), with run reason `health_fix`.
5. **Merge** (`fix_apply.apply_changes`: target paths only, locks kept); a merged listing over a
   cap is untrusted; no changed path -> `GENERATION_FAILED` "Kuinn found nothing to change."
   (`health_fix.no_change`, B4: no version).
6. **Re-check** with the V1 rules; the move is `needs_review`, or `blocked` only when a blocking
   item is on a changed path (D15).
7. **Re-score** the unsaved merged listing as a draft (v2-3's draft findings and the
   `evaluate_listing` seam, trust `check_report`) under the same reservation (CD2). A fix
   fails closed (tech-lead doc v1.1 2.13): an unavailable, failed or untrusted score ->
   `GENERATION_FAILED` "Kuinn could not check this fix, so it was not saved."
   (`health_fix.unscored`): no version, so nothing reaches approval; the base stays current and
   the terminal hook rejects the fix.
8. **Persist** (the wrapper's fenced terminal transaction): the V1 generation persist
   (`regeneration` version, parent the base, `changed_paths`, maker the requester, the issue
   sync and the move), then the after-scan row (reason `fix_verify`, no Inbox mirror) and
   `set_after` on the fix. A replay finds the listing moved on and writes nothing.

Every failure zeroes the reservation; the job's terminal hook rejects the fix (`on_fix_job_failed`).
AI never approves or publishes: the version waits for a person under maker-checker.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

from mkos_schemas.agent import AgentRunRecord
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import Marketplace
from mkos_schemas.health import (
    EvaluateRequest,
    HealthReport,
    ProposeFixRequest,
    ProposeFixResult,
)
from mkos_schemas.listing import CanonicalListing
from pydantic import ValidationError

from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.logging import get_logger
from app.core.resolved_facts import for_prompt, for_rules, listing_facts_digest
from app.core.run_tags import FIX, RunTags
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.ai_credit import REASON_CODE
from app.services.budget import CREDIT_MESSAGES
from app.services.generation_context import previous_listing
from app.services.generation_persist import PersistPlan, Pins, make_persist
from app.services.generation_result import BLOCKED, NEEDS_REVIEW, recheck
from app.services.listing_health import report_fields as rf
from app.services.listing_health.builder import build_draft_health_listing
from app.services.listing_health.findings import FindingSet, draft_findings
from app.services.listing_health.fix_apply import apply_changes, changed_paths, content_digest
from app.services.listing_health.fix_trust import check_fix, touches
from app.services.listing_health.store import ScanTarget, input_digest, store_report
from app.services.listing_health.trust import check_report, stamp_health_record
from app.services.rules_loader import RuleLoadError, load_rules
from app.services.run_tagging import product_sku
from app.services.sections import covered
from app.workers import budget, fix_seam, health_seam
from app.workers.errors import JobFailed
from app.workers.payloads import HealthFixPayload
from app.workers.registry import JobContext, Outcome

log = get_logger(__name__)

GENERATING: Final = "generating"
SEAM_GRACE_S: Final = 15
RUN_REASON: Final = "health_fix"
FLAG: Final = "LISTING_HEALTH_ENABLED"
CHANGED: Final = "The listing changed. Try again."
UNAVAILABLE: Final = "Fixes are not available yet."
NO_CHANGE: Final = "Kuinn found nothing to change."
UNTRUSTED: Final = "Kuinn could not fix it."
UNSCORED: Final = "Kuinn could not check this fix, so it was not saved."


def _fail(ctx: JobContext, code: ErrorCode, message: str) -> JobFailed:
    from app.workers.generation import job_report

    log.info("health_fix.failed", job_run_id=str(ctx.job_run_id), code=code.value)
    return JobFailed(job_report(code, message, ctx=ctx), zero_reservation=True)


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


async def _base_ok(uow: TenantUnitOfWork, listing: Any, base_id: uuid.UUID) -> bool:
    """CD11 at load: the base is the current version, or (D23) the published version while the
    current one is a rejected fix's version."""
    if listing.current_version_id == base_id:
        return True
    if listing.published_version_id != base_id or listing.current_version_id is None:
        return False
    fix = await uow.optimization_versions.by_after_version(listing.current_version_id)
    return fix is not None and fix.state == "rejected"


def move_for(blocking_fields: Sequence[str], paths: Sequence[str]) -> Any:
    """D15: `blocked` only when a blocking rules item lies on a changed path (an item of a
    changed list, or a list one of whose items changed, counts), else `needs_review`."""
    return BLOCKED if any(touches(f, paths) for f in blocking_fields) else NEEDS_REVIEW


async def _load(ctx: JobContext, payload: HealthFixPayload) -> _Loaded:
    tenant, job_id = ctx.tenant_id, ctx.job_run_id
    async with tenant_uow(tenant) as uow:
        job = await uow.job_runs.get_by_id(job_id)
        listing = await uow.listings.get(payload.listing_id)
        if job is None or listing is None or job.listing_id != listing.id:
            raise _fail(ctx, ErrorCode.INTERNAL_ERROR, "health fix failed")
        fix = await uow.optimization_versions.get(payload.fix_id)
        if (
            fix is None
            or fix.listing_id != listing.id
            or fix.state != "proposed"
            or fix.after_version_id is not None
            or fix.before_version_id != payload.base_version_id
            or listing.status != GENERATING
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
            defs=await uow.evaluation_defs.current(listing.marketplace, listing.category),
            created_by=job.created_by,
            started=job.started_at or datetime.now(UTC),
            tags=RunTags.of(FIX, listing.marketplace, await product_sku(uow, listing.product_id)),
        )


async def _reserve(ctx: JobContext) -> None:
    try:
        reserved = await budget.reserve(ctx.tenant_id, ctx.job_run_id, ctx.attempt)
    except budget.BudgetRefused as refused:
        if refused.scope == "credit" and refused.reason is not None:
            raise _fail(ctx, REASON_CODE[refused.reason], CREDIT_MESSAGES[refused.reason]) from None
        raise _fail(ctx, ErrorCode.BUDGET_EXCEEDED, "The daily AI budget is used up.") from None
    if not reserved:  # the fence moved: a newer attempt owns the row
        raise _fail(ctx, ErrorCode.INTERNAL_ERROR, "health fix failed")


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
    for item in raw[:20]:
        try:
            body = item.model_dump(mode="json") if hasattr(item, "model_dump") else item
            out.append(AgentRunRecord.model_validate(body))
        except (ValidationError, ValueError, TypeError):
            return []
    return out


async def _propose(
    ctx: JobContext, loaded: _Loaded, request: ProposeFixRequest, credentials: Any
) -> ProposeFixResult:
    try:
        answer = await asyncio.wait_for(
            fix_seam.call_propose_fix(request, credentials),
            timeout=credentials.timeout_seconds + SEAM_GRACE_S,
        )
    except TimeoutError:
        log.info("health_fix.seam_failed", job_run_id=str(ctx.job_run_id), error="TimeoutError")
        raise _fail(ctx, ErrorCode.JOB_TIMEOUT, "The fix took too long.") from None
    except Exception as error:  # a pipeline bug: the fix's failure, never retried
        log.info(
            "health_fix.seam_failed", job_run_id=str(ctx.job_run_id), error=type(error).__name__
        )
        raise _fail(ctx, ErrorCode.INTERNAL_ERROR, "The fix failed.") from None
    if answer is None:
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, UNAVAILABLE)
    try:
        result = ProposeFixResult.model_validate(answer.model_dump(mode="json"))
    except (ValidationError, AttributeError):
        log.info("health_fix.untrusted", job_run_id=str(ctx.job_run_id), check="schema")
        await _store_records(ctx, loaded, _salvage(answer))
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, UNTRUSTED) from None
    verdict = check_fix(result, request)
    await _store_records(ctx, loaded, list(result.agent_runs))
    if not verdict.ok:
        log.info("health_fix.untrusted", job_run_id=str(ctx.job_run_id), check=verdict.reason)
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, UNTRUSTED)
    return result


@dataclass(frozen=True)
class _Score:
    target: ScanTarget
    report: HealthReport
    digest: bytes
    cost: Decimal
    found: FindingSet
    pack_version: int | None = None


def _unscored(ctx: JobContext) -> JobFailed:
    log.info("health_fix.unscored", job_run_id=str(ctx.job_run_id))
    return _fail(ctx, ErrorCode.GENERATION_FAILED, UNSCORED)


async def _rescore(
    ctx: JobContext,
    loaded: _Loaded,
    merged: CanonicalListing,
    version_id: uuid.UUID,
    rules_report: Any,
    credentials: Any,
) -> _Score:
    """Step 7: the merged draft scored as the version it will be. With no trusted score the
    fix fails closed (`_unscored`): it never drafts a version a person could approve."""
    defs = loaded.defs
    if defs is None:
        log.info("health_fix.rescore_unavailable", job_run_id=str(ctx.job_run_id), cause="defs")
        raise _unscored(ctx)
    listing = loaded.listing
    health, ref = build_draft_health_listing(
        merged, listing_id=listing.id, listing_version_id=version_id, category=listing.category
    )
    found = draft_findings(rules_report, None, defs={c.check_id for c in defs.checks})
    request = EvaluateRequest(
        request_id=ctx.request_id,
        tenant_id=ctx.tenant_id,
        as_of=datetime.now(UTC),
        listing=health,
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
        raise _unscored(ctx) from None
    if report is None:
        log.info("health_fix.rescore_unavailable", job_run_id=str(ctx.job_run_id), cause="seam")
        raise _unscored(ctx)
    gates = frozenset(c.check_id for c in request.checks if c.hard_gate)
    checked = check_report(report, request, defs_hard_gates=gates)
    if isinstance(checked, str):
        log.info("health_fix.rescore_untrusted", job_run_id=str(ctx.job_run_id), check=checked)
        raise _unscored(ctx)
    cost = await _store_records(ctx, loaded, list(rf.agent_runs(checked)))
    target = ScanTarget(
        scan_id=uuid.uuid4(),
        job_id=ctx.job_run_id,
        reason="fix_verify",
        listing_id=listing.id,
        listing_version_id=version_id,
    )
    return _Score(target, checked, input_digest(request), cost, found, health.category_pack_version)


async def run_health_fix(ctx: JobContext) -> Outcome:
    try:
        payload = HealthFixPayload.model_validate(ctx.payload)
    except ValidationError:
        raise _fail(ctx, ErrorCode.INTERNAL_ERROR, "health fix failed") from None
    # 0. the switch, for this job's tenant: off (or a tenant outside the pilot) drafts nothing,
    # reserves nothing and calls no model; the terminal hook rejects the fix
    settings = get_settings()
    if not v2_feature_on(FLAG, ctx.tenant_id, settings):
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
    # 2. reserve, 3. seam, 4. trust
    await _reserve(ctx)
    result = await _propose(ctx, loaded, request, credentials)
    # 5. merge
    try:
        merged = apply_changes(loaded.base, result.changes, loaded.locked)
    except (ValidationError, ValueError):
        log.info("health_fix.untrusted", job_run_id=str(ctx.job_run_id), check="caps")
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, UNTRUSTED) from None
    paths = changed_paths(loaded.base, merged, [c.field_path for c in result.changes])
    if not paths:
        log.info("health_fix.no_change", job_run_id=str(ctx.job_run_id), fix_id=str(payload.fix_id))
        raise _fail(ctx, ErrorCode.GENERATION_FAILED, NO_CHANGE)
    # 6. re-check; blocked only on a changed path (D15)
    family = loaded.family
    rules_report = recheck(merged, loaded.rules, for_rules(family[0]), rejections=loaded.rejections)
    move = move_for([item.field for item in rules_report.blocking], paths)
    version_id = uuid.uuid4()
    # 7. re-score the unsaved version
    score = await _rescore(ctx, loaded, merged, version_id, rules_report, credentials)
    listing = loaded.listing
    out: dict[str, Any] = {
        "listing_version_id": str(version_id),
        "status": move.to,
        "mode": "health_fix",
        "fix_id": str(payload.fix_id),
        "changed_paths": list(paths),
        "after_scan_id": str(score.target.scan_id),
    }
    rules = loaded.rules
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
        listing=merged,
        recheck=rules_report,
        version_id=version_id,
        result=out,
        template=rules.template,
        origin="regeneration",
        changed_paths=paths,
        run_reason=RUN_REASON,
        run_scope=paths,
        parent_version_id=loaded.base_version_id,
    )
    base_persist = make_persist(plan)
    fix_id = payload.fix_id

    async def persist(uow: TenantUnitOfWork) -> None:
        await base_persist(uow)
        if out.get("listing_version_id") is None:  # not the owner any more: nothing written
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
        scan_id = score.target.scan_id
        digest = content_digest(dict(version.content_json or {}))
        if not await uow.optimization_versions.set_after(fix_id, version_id, digest, scan_id):
            raise RuntimeError("the fix was drafted already")  # roll the whole write back
        log.info(
            "health_fix.drafted",
            job_run_id=str(ctx.job_run_id),
            fix_id=str(fix_id),
            listing_version_id=str(version_id),
        )

    return Outcome("succeeded", out, persist=persist, zero_reservation=True)
