"""The creation gate of a whole generation (M4-03, M5-01; DOC 2.8): the finished draft is scored
by the health engine before it is saved, and the scan is stored with it.

`run_gate(ctx, draft, started=...)` runs in the `listing_generate` body once the draft and its
status are final, with no transaction open. `CREATION_GATE_MODE` turns it on, for a tenant with
Listing Health (`fix` is `score` until the rewrite is built). It never blocks a draft and never changes its status: whatever goes wrong here
gives a result with no scan and its `cause`, and the job saves the draft it already had.

- **What is scored**: exactly what a scan of the saved version would send
  (`inputs.unsaved_draft_inputs`, with the facts the save itself writes from the photos), so the
  stored scan has the digest of a later scan of the same draft. A listing brought into Kuinn is
  skipped: its save changes the text.
- **Time**: the gate ends `SAVE_RESERVE_S` before the job's own limit, so the engine call starts
  only while its whole budget (`HEALTH_SCAN_TIMEOUT_SECONDS` plus the seam's grace) still fits.
- **Money**: the gate spends inside the `GENERATION_RESERVATION_USD` its job holds, and only
  while every queued draft of the brand and the platform still fits its cap
  (`bulk_draft.budget.gate_has_room`): a bulk run near a cap loses scores, not drafts. It never
  draws on the scan budget.
- **Metering**: the engine's run records are committed in their own transaction as soon as they
  are back (invariant 7), whatever becomes of the draft; records that write could not store are
  tried once more with the scan. A call that was cut off (time, a raise, a worker shutdown)
  brings no record back, so one record of `SCORE_USD` stands for it.
- **Store** (`with_scan`): the scan is written in the job's terminal transaction, after the
  version, in a savepoint, so a failed write never loses the draft. Its id is derived from the
  job's and `health_scans` holds one row per job, so a repeated job stores no second scan. It
  writes no Inbox row, no keyword set and no score-drop alert. A report without enough data for
  a score is not stored: it would be reused for a day in place of a real scan.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final, Literal

from mkos_schemas.agent import AgentRunRecord
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind
from mkos_schemas.health import (
    INSUFFICIENT_DATA,
    MAX_AGENT_RUNS,
    EvaluateRequest,
    HealthReport,
)
from mkos_schemas.jobs import ModelCredentials
from mkos_schemas.listing import CanonicalListing
from pydantic import BaseModel, ValidationError

from app.core.config import Settings, get_settings
from app.core.flags import v2_feature_on
from app.core.logging import get_logger
from app.core.run_tags import RunTags
from app.repositories.listings import SourceVersion
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.bulk_draft.budget import gate_has_room
from app.services.listing_health import report_fields as rf
from app.services.listing_health.adopt import is_adopted
from app.services.listing_health.findings import FindingSet
from app.services.listing_health.inputs import evaluate_request, unsaved_draft_inputs
from app.services.listing_health.store import ScanTarget, input_digest, store_report
from app.services.listing_health.trust import check_report, stamp_health_record
from app.services.photo_facts import PhotoDecision, family_with_photo_writes
from app.services.pipeline_deps import SeamPortError, health_scan_credentials
from app.workers import health_seam
from app.workers.budget import GENERATION_RESERVATION_USD
from app.workers.errors import system_report
from app.workers.policy import POLICIES
from app.workers.registry import JobContext, Persist

log = get_logger(__name__)

GATE_REASON: Final = "creation_gate"
RESULT_KEY: Final = "health_gate"
FLAG: Final = "LISTING_HEALTH_ENABLED"
SEAM_GRACE_S: Final = 15
# what the terminal transaction keeps of the job's own limit
SAVE_RESERVE_S: Final = 30
# one score, rounded up from the dearest of 37 prod-model listings (23 Dec 2026: USD 0.00087)
SCORE_USD: Final = Decimal("0.001")
# the `prompt_version` of a record that stands for a call that brought none back
ESTIMATE: Final = "creation_gate/estimate"

Cause = Literal[
    "adopted",
    "credentials",
    "discarded",
    "error",
    "gone",
    "job_budget",
    "no_definitions",
    "no_engine",
    "no_room",
    "no_time",
    "not_enough_data",
    "raised",
    "timeout",
    "untrusted",
]


@dataclass(frozen=True, slots=True)
class Draft:
    """The version the job is about to save, and what its gate runs are stamped with."""

    listing_id: uuid.UUID
    content: CanonicalListing
    version_id: uuid.UUID
    template_id: uuid.UUID | None
    claim_started_at: datetime
    tags: RunTags
    run_reason: str
    spent: Decimal
    photo: PhotoDecision | None = None


@dataclass(frozen=True, slots=True)
class GateScan:
    """A trusted score of the draft, ready for `with_scan`."""

    target: ScanTarget
    report: HealthReport
    digest: bytes
    cost: Decimal
    found: FindingSet
    pack_version: int | None


@dataclass(frozen=True, slots=True)
class GateResult:
    """`scan` None: the draft is saved unscored. `unsaved`: paid runs still to be stored (with
    `run_reason`). `summary`: the job's internal `result_json` part."""

    scan: GateScan | None
    unsaved: tuple[AgentRunRecord, ...]
    summary: dict[str, Any]
    run_reason: str


class _Skipped(Exception):  # noqa: N818 - a signal, not an error
    def __init__(self, cause: Cause) -> None:
        super().__init__(cause)
        self.cause: Cause = cause


def gate_mode(tenant_id: uuid.UUID, settings: Settings) -> Literal["off", "score"]:
    if settings.creation_gate_mode == "off" or not v2_feature_on(FLAG, tenant_id, settings):
        return "off"
    return "score"


# ---- metering ----


@dataclass(slots=True)
class _Meter:
    """The gate's paid calls (module docstring)."""

    ctx: JobContext
    draft: Draft
    cost: Decimal = Decimal("0")
    unsaved: list[AgentRunRecord] = field(default_factory=list)

    def fits(self, amount: Decimal) -> None:
        if self.draft.spent + self.cost + amount > GENERATION_RESERVATION_USD:
            raise _Skipped("job_budget")

    async def store(self, records: Sequence[AgentRunRecord]) -> Decimal:
        if not records:
            return Decimal("0")
        ctx, now = self.ctx, datetime.now(UTC)
        stamped = [
            stamp_health_record(
                record,
                tenant_id=ctx.tenant_id,
                job_id=ctx.job_run_id,
                request_id=ctx.request_id,
                listing_id=self.draft.listing_id,
                claim_started_at=self.draft.claim_started_at,
                now=now,
                tags=self.draft.tags,
            )
            for record in records
        ]
        cost = sum((r.cost_usd for r in stamped), Decimal("0"))
        self.cost += cost
        await asyncio.shield(self._write(stamped))  # a worker shutdown never drops a paid run
        return cost

    async def _write(self, stamped: Sequence[AgentRunRecord]) -> None:
        try:
            async with tenant_uow(self.ctx.tenant_id) as uow:
                await _insert(uow, stamped, self.draft.run_reason)
        except Exception as error:
            log.warning(
                "creation_gate.records_not_stored",
                job_run_id=str(self.ctx.job_run_id),
                error=type(error).__name__,
            )
            self.unsaved.extend(stamped)

    async def cut_off(
        self, amount: Decimal, model: str, began: datetime, status: Literal["failed", "timeout"]
    ) -> None:
        """One record of `amount` for a call to `model` that brought no record back."""
        ctx, now = self.ctx, datetime.now(UTC)
        code = ErrorCode.TIMEOUT if status == "timeout" else ErrorCode.INTERNAL_ERROR
        record = AgentRunRecord(
            id=uuid.uuid4(),
            tenant_id=ctx.tenant_id,
            request_id=ctx.request_id,
            agent_name="health",
            trigger="evaluate",
            model_used=model,
            prompt_version=ESTIMATE,
            cost_usd=amount,
            duration_ms=max(0, int((now - began).total_seconds() * 1000)),
            status=status,
            error_report=system_report(
                code,
                "the health check gave no answer",
                attempt=1,
                max_attempts=1,
                request_id=ctx.request_id,
            ),
            started_at=began,
            created_at=now,
        )
        await self.store([record])


async def _insert(uow: TenantUnitOfWork, records: Sequence[AgentRunRecord], reason: str) -> None:
    for record in records:
        await uow.agent_runs.insert(record, reason=reason)


def _records(source: object) -> list[AgentRunRecord] | None:
    """The run records an untrusted report or a raised exception carries, or None when they
    cannot stand for what it spent (none carried, or one that is not a record)."""
    raw = getattr(source, "agent_runs", None)
    if not isinstance(raw, list | tuple) or len(raw) > MAX_AGENT_RUNS:
        return None
    try:
        return [
            AgentRunRecord.model_validate(
                item.model_dump(mode="json") if isinstance(item, BaseModel) else item
            )
            for item in raw
        ]
    except (ValidationError, ValueError, TypeError):
        return None


# ---- the score ----


@dataclass(frozen=True, slots=True)
class _Prepared:
    request: EvaluateRequest
    found: FindingSet


async def _prepare(ctx: JobContext, draft: Draft) -> _Prepared:
    async with tenant_uow(ctx.tenant_id) as uow:
        listing = await uow.listings.get(draft.listing_id)
        if listing is None:
            raise _Skipped("gone")
        if await is_adopted(uow, listing.id):
            raise _Skipped("adopted")
        family = None
        if draft.photo is not None and draft.photo.writes:
            family = await uow.product_facts.resolve_family(listing.product_id)
            family = None if family is None else family_with_photo_writes(family, draft.photo)
        version = SourceVersion(
            draft.version_id,
            await uow.listing_versions.next_version(listing.id),
            draft.content.model_dump(mode="json"),
            draft.template_id,
        )
        inputs = await unsaved_draft_inputs(uow, listing, version, family=family)
    if inputs is None:
        raise _Skipped("gone")
    if inputs.defs is None:
        raise _Skipped("no_definitions")
    request = evaluate_request(
        inputs, request_id=ctx.request_id, tenant_id=ctx.tenant_id, as_of=datetime.now(UTC)
    )
    if not await gate_has_room(ctx.tenant_id, datetime.now(UTC), SCORE_USD):
        raise _Skipped("no_room")
    return _Prepared(request, inputs.finding_set)


async def _evaluate(
    meter: _Meter, request: EvaluateRequest, credentials: ModelCredentials
) -> tuple[HealthReport, Decimal]:
    """The engine's trusted report and its recorded cost; every way out has metered the call."""
    began = datetime.now(UTC)
    try:
        report = await asyncio.wait_for(
            health_seam.call_evaluate_listing(request, credentials),
            timeout=credentials.timeout_seconds + SEAM_GRACE_S,
        )
    except asyncio.CancelledError:  # the worker is stopping: the job runs again, the calls are paid
        await asyncio.shield(meter.cut_off(SCORE_USD, credentials.model, began, "timeout"))
        raise
    except TimeoutError:
        await meter.cut_off(SCORE_USD, credentials.model, began, "timeout")
        raise _Skipped("timeout") from None
    except Exception as error:
        log.info(
            "creation_gate.seam_failed",
            job_run_id=str(meter.ctx.job_run_id),
            error=type(error).__name__,
        )
        await _salvage(meter, error, credentials.model, began)
        raise _Skipped("raised") from None
    if report is None:
        raise _Skipped("no_engine")
    hard_gates = frozenset(c.check_id for c in request.checks if c.hard_gate)
    checked = check_report(report, request, defs_hard_gates=hard_gates)
    if isinstance(checked, str):
        log.info("creation_gate.untrusted", job_run_id=str(meter.ctx.job_run_id), check=checked)
        await _salvage(meter, report, credentials.model, began)
        raise _Skipped("untrusted")
    return checked, await meter.store(rf.agent_runs(checked))


async def _salvage(meter: _Meter, source: object, model: str, began: datetime) -> None:
    records = _records(source)
    if records is None:
        await meter.cut_off(SCORE_USD, model, began, "failed")
    else:
        await meter.store(records)


async def _score(meter: _Meter, settings: Settings, left: Callable[[], float]) -> GateScan:
    ctx, draft = meter.ctx, meter.draft
    try:
        credentials = health_scan_credentials(settings)
    except SeamPortError:
        raise _Skipped("credentials") from None
    meter.fits(SCORE_USD)
    slack = left() - (credentials.timeout_seconds + SEAM_GRACE_S)
    if slack <= 0:
        raise _Skipped("no_time")
    try:
        async with asyncio.timeout(slack):  # slow reads never push the engine call past its start
            prepared = await _prepare(ctx, draft)
    except TimeoutError:
        raise _Skipped("no_time") from None
    report, cost = await _evaluate(meter, prepared.request, credentials)
    if report.overall == INSUFFICIENT_DATA:
        raise _Skipped("not_enough_data")
    return GateScan(
        target=ScanTarget(
            scan_id=uuid.uuid5(ctx.job_run_id, GATE_REASON),
            job_id=ctx.job_run_id,
            reason=GATE_REASON,
            listing_id=draft.listing_id,
            listing_version_id=draft.version_id,
        ),
        report=report,
        digest=input_digest(prepared.request),
        cost=cost,
        found=prepared.found,
        pack_version=prepared.request.listing.category_pack_version,
    )


async def run_gate(
    ctx: JobContext,
    draft: Draft,
    *,
    started: float,
    clock: Callable[[], float] = time.monotonic,
) -> GateResult | None:
    """The module docstring; None while the gate is off. `started`: the job body's start on
    `clock`. Raises nothing but a cancellation."""
    settings = get_settings()
    mode = gate_mode(ctx.tenant_id, settings)
    if mode == "off":
        return None
    began = clock()
    end = started + POLICIES[JobKind.LISTING_GENERATE].timeout_s - SAVE_RESERVE_S
    meter = _Meter(ctx, draft)
    scan: GateScan | None = None
    cause: Cause | None = None
    try:
        scan = await _score(meter, settings, lambda: end - clock())
    except _Skipped as skipped:
        cause = skipped.cause
    except Exception as error:  # a draft is never lost to its score
        cause = "error"
        log.warning(
            "creation_gate.failed", job_run_id=str(ctx.job_run_id), error=type(error).__name__
        )
    score = None if scan is None else scan.report.content_quality.score
    summary: dict[str, Any] = {
        "mode": mode,
        "cause": cause,
        "score": None if score is None else str(score),
        "cost_usd": str(meter.cost),
    }
    log.info(
        "creation_gate.finished",
        job_run_id=str(ctx.job_run_id),
        **summary,
        seconds=round(clock() - began, 1),
    )
    return GateResult(scan, tuple(meter.unsaved), summary, draft.run_reason)


def with_scan(persist: Persist, gate: GateResult | None, result: dict[str, Any]) -> Persist:
    """`persist` (the generation's), then what the gate leaves to store: its scan of the version
    just saved, and paid runs its own write could not store. Each has its own savepoint, so
    neither can lose the draft. `result` is the job's result dict: a persist that saved nothing
    has emptied its version id."""
    if gate is None:
        return persist
    result[RESULT_KEY] = gate.summary
    if gate.scan is None and not gate.unsaved:
        return persist

    async def persisted(uow: TenantUnitOfWork) -> None:
        await persist(uow)
        if gate.unsaved:
            await _guarded(uow, "runs", _insert(uow, gate.unsaved, gate.run_reason))
        if gate.scan is None:
            return
        cause: Cause | None = None
        if result.get("listing_version_id") is None:
            cause = "discarded"
        elif not await _guarded(uow, "scan", _store(uow, gate.scan)):
            cause = "error"
        result[RESULT_KEY] = {**gate.summary, "cause": cause}

    return persisted


async def _store(uow: TenantUnitOfWork, scan: GateScan) -> None:
    await store_report(
        uow,
        scan.target,
        scan.report,
        digest=scan.digest,
        cost_usd=scan.cost,
        found=scan.found,
        mirror=None,
        category_pack_version=scan.pack_version,
    )


async def _guarded(uow: TenantUnitOfWork, what: str, write: Awaitable[None]) -> bool:
    """`write` in a savepoint; False, with nothing of it written, when it failed."""
    try:
        async with uow.session.begin_nested():
            await write
    except Exception as error:
        log.error("creation_gate.not_stored", what=what, error=type(error).__name__)
        return False
    return True
