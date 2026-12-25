"""The `health_scan` job body (migration 0042; v2-0 CODE-PLAN T19; v2-3 T18); the
`monitor_pass` body is `app.workers.monitor_jobs` (v2-4).

- `run_health_scan(ctx)` (v2-3 T18; AC3, AC5, AC6; D9-D12): a `health_scan` job about a
  `health_scan` entity, whose `entity_id` is the scan id drawn when the scan was asked for.
  Payload `{scan_id, listing_version_id | snapshot_id, reason}`. The scan has no row until this
  body ends: every outcome is exactly one `add_finished` insert, made by the outcome's `persist`
  in the wrapper's fenced terminal transaction (so a reaped attempt writes no scan row; the one
  exception is step 2b's snapshot row, a true observation of the listing written in its own
  transaction, so a reaped attempt may still leave a `scan_refresh` row). In order:
  1. replay: the scan's row already exists -> the same outcome, nothing written;
  2. switch: Listing Health off for the job's tenant (`v2_feature_on`) -> `unavailable`, no
     reservation, no seam call;
  2b. fresh read (P0-3, `scan_refresh`): a `manual` or `bulk` scan of a snapshot of a
     `refreshable` Kuinn listing (no `fix_id`) reads the live listing through `read_snapshot`
     outside any transaction, records it (origin `scan_refresh`, the D5 write rule) and scans the
     row with the newest observation (`scan_refresh` module docstring); a failed read keeps the
     stored row (one `health_scan.snapshot_read` line), and so does one that found no listing,
     which C01 then says. So the finished scan may name a newer snapshot than the one its request
     named, and a second request for that newer snapshot made while this scan runs is not matched
     to it and may start its own scan. Off with `health_scan_fresh_read_enabled`;
  3. target: a snapshot loads through `inputs.snapshot_scan_inputs` (its rules view, schema
     items and findings), a draft version through `inputs.draft_scan_inputs` (its rules report
     and PTD check); gone -> `failed` `NOT_FOUND` (no row when the FK refuses it); a version
     whose content is not a listing -> `failed` `INTERNAL_ERROR`; no category or no loaded
     definitions -> `failed` `CATEGORY_NOT_MAPPED`;
  4. reuse: a `succeeded` scan of the same input digest, definitions and engine version
     (`health_seam.engine_version`, the installed engine's `ENGINE_VERSION`) in the last 24 h is
     copied at no cost (`health_scan.reused`), no reservation, no seam call; an engine that names
     no version reuses nothing, and a scan with a keyword target never reuses a creation scan
     nor, when the listing's category has a pack, a scan that never looked for keywords
     (`keyword_store`);
  5. reserve `HEALTH_SCAN_RESERVATION_USD` under the brand's scan cap (`HealthScanLimits`, lowered
     to the brand's own cap override when that is less), the platform scan cap and the platform
     cap, never the brand's drafting cap (Week 1 item 7); refused -> `failed` `BUDGET_EXCEEDED`
     (or the credit code);
  6. the seam (`health_seam.call_evaluate_listing`) under a timeout: timeout -> `failed`
     `JOB_TIMEOUT`; raise -> `failed` `INTERNAL_ERROR` (`health_scan.seam_failed`); no
     `evaluate_listing` in the installed pipeline -> `unavailable`;
  7. trust (`trust.check_report`): untrusted -> `failed` (`health_scan.untrusted`); its records
     are still kept when they validate. A trusted report's records are stamped from the job and
     committed first in their own transaction (invariant 7), then the store
     (`store.store_report`) writes the row, results, issues and the Inbox mirror.
  Every terminal path zeroes the reservation. (v2-6) When `KEYWORDS_ENABLED` is on for the
  job's tenant, a scan of a Kuinn listing (not the creation gate) also stores the
  report's trusted keyword part, or a reused scan its source's set, against the version it read:
  a draft target's own version, a snapshot target's listing's current version read with the
  inputs (`keyword_store`). The mirror target (CD8): a snapshot scan of a
  Kuinn listing whose snapshot is still the listing's latest, or a draft scan of the listing's
  current version while the listing has no snapshot. When monitoring is on for the job's tenant
  (`monitoring_on`), both store paths run the score-drop hook (`monitoring.score_drop.
  on_scan_stored`, in its own SAVEPOINT) in the same terminal transaction.

A missing or malformed scan id, an id other than the job's entity, both or neither target, an
unknown reason, or a draft scan whose job names no listing fails the job (`INTERNAL_ERROR`,
never retried): it is a caller bug, and a retry would only repeat it.
"""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from mkos_schemas.agent import AgentRunRecord
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind
from mkos_schemas.health import MAX_AGENT_RUNS, EvaluateRequest, HealthReport
from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.logging import get_logger
from app.core.run_tags import RunTags, scan_feature
from app.repositories.listing_health import SCAN_REASONS
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.ai_credit import REASON_CODE
from app.services.listing_health import report_fields as rf
from app.services.listing_health.inputs import (
    ScanInputs,
    UnreadableDraftError,
    draft_scan_inputs,
    evaluate_request,
    snapshot_scan_inputs,
)
from app.services.listing_health.keyword_store import (
    KEYWORDS_FLAG,
    NO_SET_REASONS,
    KeywordTarget,
    copied_answer,
    keyword_answer,
    keyword_target,
)
from app.services.listing_health.store import (
    DIGEST_REUSE_S,
    MirrorTarget,
    ScanTarget,
    StoreHook,
    copy_reused,
    input_digest,
    is_rated,
    mirror_target,
    store_report,
)
from app.services.listing_health.trust import check_report, stamp_health_record
from app.services.monitoring.gate import monitoring_on
from app.services.monitoring.score_drop import on_scan_stored
from app.services.run_tagging import scan_sku
from app.workers import health_seam
from app.workers.errors import JobFailed, system_report
from app.workers.policy import POLICIES
from app.workers.registry import JobContext, Outcome, Persist
from app.workers.scan_refresh import plan_refresh, refresh_snapshot

log = get_logger(__name__)

SCAN_ENTITY: Final = "health_scan"
UNAVAILABLE: Final = "unavailable"
SUCCEEDED: Final = "succeeded"
FAILED: Final = "failed"
SEAM_GRACE_S: Final = 15
FLAG: Final = "LISTING_HEALTH_ENABLED"
CATEGORY_CHECK: Final = "A06"  # "Right category and product type"


def _report(ctx: JobContext, code: ErrorCode, message: str) -> Any:
    return system_report(
        code,
        message,
        attempt=ctx.attempt,
        max_attempts=POLICIES[JobKind.HEALTH_SCAN].max_attempts,
        request_id=ctx.request_id,
    )


def _failed(ctx: JobContext, message: str) -> JobFailed:
    return JobFailed(_report(ctx, ErrorCode.INTERNAL_ERROR, message))


def _uuid(ctx: JobContext, value: Any, what: str) -> UUID:
    try:
        return UUID(str(value))
    except (TypeError, ValueError):
        raise _failed(ctx, f"the health scan job has no valid {what}") from None


def _payload(ctx: JobContext) -> tuple[UUID, UUID | None, UUID | None, str]:
    payload = ctx.payload
    if "scan_id" not in payload or payload["scan_id"] is None:
        raise _failed(ctx, "the health scan job has no scan id")
    scan_id = _uuid(ctx, payload["scan_id"], "scan id")
    version, snapshot = payload.get("listing_version_id"), payload.get("snapshot_id")
    if (version is None) == (snapshot is None):
        raise _failed(ctx, "a health scan is of a draft version or of a snapshot, exactly one")
    reason = payload.get("reason")
    if reason not in SCAN_REASONS:
        raise _failed(ctx, "the health scan job has no known reason")
    return (
        scan_id,
        None if version is None else _uuid(ctx, version, "listing version id"),
        None if snapshot is None else _uuid(ctx, snapshot, "snapshot id"),
        str(reason),
    )


def _row(target: ScanTarget, status: str) -> Persist:
    """The terminal row of a scan that stored no report, in a savepoint: a target deleted since
    the scan was asked for (the version or snapshot FK) leaves no row and `health_scan.no_row`;
    the job's own status and code are then the record."""

    async def persist(uow: TenantUnitOfWork) -> None:
        if await uow.health_scans.get(target.scan_id) is not None:
            return
        try:
            async with uow.session.begin_nested():
                await uow.health_scans.add_finished(
                    target.scan_id, status=status, **target.columns()
                )
        except IntegrityError:
            log.info(
                "health_scan.no_row",
                scan_id=str(target.scan_id),
                job_run_id=str(target.job_id),
                cause="target_gone",
            )

    return persist


def _settled(target: ScanTarget, status: str, **extra: Any) -> Outcome:
    return Outcome(
        "succeeded",
        {"status": status, "scan_id": str(target.scan_id), **extra},
        zero_reservation=True,
        persist=_row(target, status) if status != SUCCEEDED else None,
    )


def _fail(ctx: JobContext, target: ScanTarget, code: ErrorCode, message: str) -> JobFailed:
    return JobFailed(
        _report(ctx, code, message),
        persist=_row(target, FAILED),
        zero_reservation=True,
        result={"status": FAILED, "scan_id": str(target.scan_id)},
    )


async def _salvage(
    ctx: JobContext, target: ScanTarget, report: object, started: datetime, tags: RunTags
) -> None:
    """Keep an untrusted report's records when each validates (invariant 7), stamped."""
    raw = getattr(report, "agent_runs", None)
    if not isinstance(raw, list | tuple) or not raw or len(raw) > MAX_AGENT_RUNS:
        return
    records: list[AgentRunRecord] = []
    for item in raw:
        try:
            body = item.model_dump(mode="json") if isinstance(item, BaseModel) else item
            records.append(AgentRunRecord.model_validate(body))
        except (ValidationError, ValueError, TypeError):
            return
    await _insert_records(ctx, target, records, started, tags)


async def _insert_records(
    ctx: JobContext,
    target: ScanTarget,
    records: list[AgentRunRecord],
    started: datetime,
    tags: RunTags,
) -> Decimal:
    if not records:
        return Decimal("0")
    now = datetime.now(UTC)
    stamped = [
        stamp_health_record(
            r,
            tenant_id=ctx.tenant_id,
            job_id=ctx.job_run_id,
            request_id=ctx.request_id,
            listing_id=target.listing_id,
            claim_started_at=started,
            now=now,
            tags=tags,
        )
        for r in records
    ]
    async with tenant_uow(ctx.tenant_id) as uow:  # invariant 7: the records first
        for record in stamped:
            await uow.agent_runs.insert(record)
    return sum((r.cost_usd for r in stamped), Decimal("0"))


async def _keyword_target(
    uow: TenantUnitOfWork, ctx: JobContext, reason: str, inputs: ScanInputs, settings: Any
) -> KeywordTarget | None:
    """v2-6 CD7: the set's target. A draft target's set names the version scanned; a snapshot
    target's the listing's current version, read now, at input time."""
    enabled = v2_feature_on(KEYWORDS_FLAG, ctx.tenant_id, settings)
    listing_id = inputs.ref.listing_id
    listing = await uow.listings.get(listing_id) if enabled and listing_id is not None else None
    scanned = inputs.listing
    return keyword_target(
        enabled=enabled,
        reason=reason,
        listing_id=None if listing is None else listing.id,
        current_version_id=None if listing is None else listing.current_version_id,
        snapshot_id=inputs.ref.snapshot_id,
        scanned_version_id=(
            inputs.ref.listing_version_id if inputs.ref.source == "kuinn_draft" else None
        ),
        copy_read=bool(scanned.title or scanned.bullets or scanned.description),
    )


async def _mirror_target(uow: TenantUnitOfWork, inputs: ScanInputs) -> MirrorTarget | None:
    """CD8 at read time (`store.mirror_target`): only an early skip; the store asks again in
    its terminal transaction, as the listing may move on while the engine runs."""
    ref = inputs.ref
    if ref.listing_id is None or inputs.defs is None:
        return None
    return await mirror_target(
        uow,
        ref.listing_id,
        version_id=ref.listing_version_id,
        snapshot_id=ref.snapshot_id,
    )


def _store_hook(ctx: JobContext, settings: Any) -> StoreHook | None:
    """V2-W2 design 6.5: the score-drop hook, only while monitoring is on for the tenant."""
    return on_scan_stored if monitoring_on(ctx.tenant_id, settings) else None


def _with_verify(ctx: JobContext, persist: Persist | None) -> Persist:
    """v2-5 CR5c: a fix's verify scan (payload `fix_id`) tells the fix how it ended, in the same
    terminal transaction, right after its row is (or is not) written."""
    fix_id = UUID(str(ctx.payload["fix_id"]))
    scan_id = UUID(str(ctx.payload["scan_id"]))

    async def verified(uow: TenantUnitOfWork) -> None:
        from app.services.listing_health.verify import on_verify_scan_terminal

        if persist is not None:
            await persist(uow)
        scan = await uow.health_scans.get(scan_id)
        await on_verify_scan_terminal(uow, fix_id, scan, datetime.now(UTC))

    return verified


async def run_health_scan(ctx: JobContext) -> Outcome:
    if ctx.payload.get("fix_id") is None:
        return await _run_health_scan(ctx)
    _payload(ctx)  # a malformed verify scan fails as any scan does
    _uuid(ctx, ctx.payload["fix_id"], "fix id")
    try:
        outcome = await _run_health_scan(ctx)
    except JobFailed as failed:
        failed.persist = _with_verify(ctx, failed.persist)
        raise
    return dataclasses.replace(outcome, persist=_with_verify(ctx, outcome.persist))


async def _run_health_scan(ctx: JobContext) -> Outcome:
    scan_id, version, snapshot, reason = _payload(ctx)
    async with tenant_uow(ctx.tenant_id) as uow:
        job = await uow.job_runs.get_by_id(ctx.job_run_id)
        if job is None or job.entity_type != SCAN_ENTITY or job.entity_id != scan_id:
            raise _failed(ctx, "the health scan id is not the job's entity")
        listing_id = None
        if version is not None:
            if job.listing_id is None:
                raise _failed(ctx, "a draft health scan job names no listing")
            listing_id = job.listing_id
        started = job.started_at or datetime.now(UTC)
        target = ScanTarget(
            scan_id=scan_id,
            job_id=ctx.job_run_id,
            reason=reason,
            listing_id=listing_id,
            listing_version_id=version,
            snapshot_id=snapshot,
        )
        # 1. replay: the row is the outcome
        existing = await uow.health_scans.get(scan_id)
        if existing is not None:
            return Outcome(
                "succeeded",
                {"status": existing.status, "scan_id": str(scan_id)},
                zero_reservation=True,
            )
        # 2. the switch, for this job's tenant
        settings = get_settings()
        if not v2_feature_on(FLAG, ctx.tenant_id, settings):
            log.info("health_scan.unavailable", scan_id=str(scan_id), cause="switch")
            return _settled(target, UNAVAILABLE)
        # 2b. P0-3: a refreshable Kuinn listing's snapshot scan reads the live listing first
        plan = (
            None
            if snapshot is None
            or ctx.payload.get("fix_id") is not None
            or not settings.health_scan_fresh_read_enabled
            else await plan_refresh(uow, snapshot, reason=reason)
        )
    missing = None
    if plan is not None:  # the read runs outside any transaction, then writes in its own
        refreshed = await refresh_snapshot(ctx.tenant_id, scan_id, plan)
        missing = refreshed.missing
        if refreshed.snapshot_id != snapshot:
            snapshot = refreshed.snapshot_id
            target = dataclasses.replace(target, snapshot_id=snapshot)
    # the installed engine's version for step 4, read before any transaction (the first import
    # of the real pipeline is heavy)
    engine = health_seam.engine_version()
    async with tenant_uow(ctx.tenant_id) as uow:
        # 3. the target
        inputs: ScanInputs | None
        if snapshot is not None:
            inputs = await snapshot_scan_inputs(uow, snapshot, missing=missing)
        elif listing_id is not None and version is not None:
            try:
                inputs = await draft_scan_inputs(uow, listing_id, version)
            except UnreadableDraftError:
                raise _fail(
                    ctx, target, ErrorCode.INTERNAL_ERROR, "The draft could not be read."
                ) from None
        else:  # `_payload` and the draft check above leave no other case
            raise _failed(ctx, "a health scan names no target")
        if inputs is None:
            raise _fail(ctx, target, ErrorCode.NOT_FOUND, "The listing to scan is gone.")
        if inputs.category is None or inputs.defs is None:
            raise _fail(
                ctx, target, ErrorCode.CATEGORY_NOT_MAPPED, "The listing's category is not known."
            )
        mirror = await _mirror_target(uow, inputs)
        keywords = await _keyword_target(uow, ctx, reason, inputs, settings)
        # 0046 cost tags, read before the seam so a salvaged record carries them too; the
        # feature follows the scan's reason (`SCAN_REASON_FEATURE`)
        tags = RunTags.of(
            scan_feature(reason),
            inputs.ref.marketplace,
            await scan_sku(uow, listing_id=inputs.ref.listing_id, snapshot_id=snapshot),
        )
        defs = inputs.defs
        now = datetime.now(UTC)
        request = evaluate_request(
            inputs, request_id=ctx.request_id, tenant_id=ctx.tenant_id, as_of=now
        )
        digest = input_digest(request)
        # 4. reuse, only of a scan the installed engine scored (an unknown version: none), and
        # with keywords on never of a creation scan, which stores no set to copy, nor, for a
        # category with a pack, of a scan that never looked for keywords (`keyword_store`)
        reused = (
            None
            if engine is None
            else await uow.health_scans.reusable(
                digest,
                defs.checks_version,
                engine,
                now - timedelta(seconds=DIGEST_REUSE_S),
                () if keywords is None else NO_SET_REASONS,
                keywords is not None and request.listing.category_pack_version is not None,
            )
        )
        # a reusable scan with no set says in its job why it has none: its copy says the same
        answer: dict[str, dict[str, str]] = {}
        if reused is not None and keywords is not None:
            has_set = await uow.keyword_sets.for_scan(reused.id) is not None
            source_job = (
                None
                if has_set or reused.job_run_id is None
                else await uow.job_runs.get_by_id(reused.job_run_id)
            )
            said = None if source_job is None else source_job.result_json
            answer = copied_answer(keywords, has_set=has_set, source_result=said)
    found = inputs.finding_set
    if reused is not None:
        log.info("health_scan.reused", scan_id=str(scan_id), reused_scan_id=str(reused.id))
        source = reused

        hook = _store_hook(ctx, settings)

        async def persist_copy(terminal: TenantUnitOfWork) -> None:
            await copy_reused(
                terminal,
                target,
                source,
                found=found,
                mirror=mirror,
                on_stored=hook,
                keywords=keywords,
            )

        return Outcome(
            "succeeded",
            {
                "status": SUCCEEDED,
                "scan_id": str(scan_id),
                "reused_scan_id": str(source.id),
                **answer,
            },
            zero_reservation=True,
            persist=persist_copy,
        )
    return await _evaluate(
        ctx, target, request, digest, found, mirror, started, settings, tags, keywords
    )


async def _evaluate(
    ctx: JobContext,
    target: ScanTarget,
    request: EvaluateRequest,
    digest: bytes,
    found: Any,
    mirror: MirrorTarget | None,
    started: datetime,
    settings: Any,
    tags: RunTags,
    keywords: KeywordTarget | None = None,
) -> Outcome:
    from app.services.pipeline_deps import SeamPortError, health_scan_credentials
    from app.workers.budget import (
        HEALTH_SCAN_RESERVATION_USD,
        BudgetRefused,
        HealthScanLimits,
        reserve,
    )

    try:
        credentials = health_scan_credentials(settings)
    except SeamPortError:
        log.info("health_scan.unavailable", scan_id=str(target.scan_id), cause="credentials")
        return _settled(target, UNAVAILABLE)
    # 5. reserve under the scan caps
    try:
        reserved = await reserve(
            ctx.tenant_id,
            ctx.job_run_id,
            ctx.attempt,
            amount=HEALTH_SCAN_RESERVATION_USD,
            health_scan=HealthScanLimits.from_settings(settings),
        )
    except BudgetRefused as refused:
        code = (
            REASON_CODE[refused.reason]
            if refused.scope == "credit" and refused.reason is not None
            else ErrorCode.BUDGET_EXCEEDED
        )
        raise _fail(ctx, target, code, "The daily scan budget is used up.") from None
    if not reserved:  # the fence moved: a newer attempt owns the row; the wrapper drops the write
        raise _failed(ctx, "the health scan job lost its claim")
    # 6. the seam
    try:
        report = await asyncio.wait_for(
            health_seam.call_evaluate_listing(request, credentials),
            timeout=credentials.timeout_seconds + SEAM_GRACE_S,
        )
    except TimeoutError:
        log.info("health_scan.seam_failed", scan_id=str(target.scan_id), error="TimeoutError")
        raise _fail(ctx, target, ErrorCode.JOB_TIMEOUT, "The health check took too long.") from None
    except Exception as error:  # a pipeline bug: recorded as the scan's failure, never retried
        log.info("health_scan.seam_failed", scan_id=str(target.scan_id), error=type(error).__name__)
        raise _fail(ctx, target, ErrorCode.INTERNAL_ERROR, "The health check failed.") from None
    if report is None:
        log.info("health_scan.unavailable", scan_id=str(target.scan_id), cause="no_entry")
        return _settled(target, UNAVAILABLE)
    # 7. trust, records first, then the store
    hard_gates = frozenset(c.check_id for c in request.checks if c.hard_gate)
    # the keyword part is checked (trimmed, logged) only when this scan stores a set
    checked = check_report(
        report, request, defs_hard_gates=hard_gates, keywords=keywords is not None
    )
    if isinstance(checked, str):
        log.info("health_scan.untrusted", scan_id=str(target.scan_id), check=checked)
        await _salvage(ctx, target, report, started, tags)
        raise _fail(ctx, target, ErrorCode.INTERNAL_ERROR, "The health report was not trusted.")
    cost = await _insert_records(ctx, target, list(checked.agent_runs), started, tags)
    trusted: HealthReport = checked
    sent = getattr(report, "keywords", None) is not None
    if keywords is not None and request.listing.category_pack_version is not None and not sent:
        # the category has a pack, so this scan should have found keywords. A failing A06 (filed
        # under the wrong category) explains it; anything else is the engine's own fault
        category = rf.check_results(trusted).get(CATEGORY_CHECK)
        log.info(
            "health_scan.keywords_missing",
            scan_id=str(target.scan_id),
            listing_id=str(keywords.listing_id),
            engine_version=trusted.engine_version,
            category_pack_version=request.listing.category_pack_version,
            category_check=None if category is None else rf.result_status(category),
        )
    hook = _store_hook(ctx, settings)

    async def persist(terminal: TenantUnitOfWork) -> None:
        stored = await store_report(
            terminal,
            target,
            trusted,
            digest=digest,
            cost_usd=cost,
            found=found,
            mirror=mirror,
            category_pack_version=request.listing.category_pack_version,
            on_stored=hook,
            keywords=keywords,
        )
        log.info(
            "health_scan.stored",
            scan_id=str(target.scan_id),
            job_run_id=str(ctx.job_run_id),
            overall=trusted.overall,
            written=stored,
        )

    return Outcome(
        "succeeded",
        {
            "status": SUCCEEDED,
            "scan_id": str(target.scan_id),
            **keyword_answer(keywords, sent=trusted.keywords is not None, rated=is_rated(trusted)),
        },
        zero_reservation=True,
        persist=persist,
    )
