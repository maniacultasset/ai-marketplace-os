"""M4-03, M5-01: the creation gate on its own (`app.workers.creation_gate`), over a fake unit of
work and the stub engine, the draft's inputs patched to the contract's golden request.

- Off (the setting, or Listing Health off for the tenant) the engine is never called.
- Every failure gives a result with no scan and its cause, never an exception.
- An engine call starts only while its whole budget fits before the job's save time.
- The job's planned spend never passes its reservation.
- A paid call is recorded once, whatever becomes of its report; one that brought no record back is
  one record of the estimate, also when the worker is stopped.
- Mode `fix` starts its one rewrite only while it and a second score fit the time and the money."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.config import get_settings
from app.core.run_tags import RunTags
from app.services.listing_health.findings import FindingSet
from app.services.pipeline_deps import SeamPortError
from app.workers import creation_gate as gate
from app.workers import creation_gate_rewrite, fix_seam, health_seam
from app.workers.registry import JobContext
from mkos_pipeline.health import evaluate_listing as stub
from mkos_schemas.agent import AgentRunRecord
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind, Marketplace
from mkos_schemas.health import EvaluateRequest

FIXTURES = Path(__file__).resolve().parents[4] / "packages/schemas/fixtures"
REQUEST = EvaluateRequest.model_validate_json(
    (FIXTURES / "EvaluateRequest.json").read_text(encoding="utf-8")
)
NOW = datetime.now(UTC)
TENANT, JOB, LISTING = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
CTX = JobContext(JOB, TENANT, JobKind.LISTING_GENERATE, "req-gate", {}, 1)
CONTENT: Any = object()  # `_prepare` is patched: nothing reads it


def draft(**over: Any) -> gate.Draft:
    fields: dict[str, Any] = {
        "listing_id": LISTING,
        "content": CONTENT,
        "version_id": uuid.uuid4(),
        "template_id": None,
        "claim_started_at": NOW - timedelta(minutes=5),
        "tags": RunTags("bulk", Marketplace.AMAZON, "SKU-1"),
        "run_reason": "generate",
        "spent": Decimal("0.0044"),
    }
    return gate.Draft(**{**fields, **over})


def paid(cost: str = "0.0003") -> AgentRunRecord:
    return AgentRunRecord(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        request_id="engine",
        agent_name="health",
        trigger="evaluate",
        model_used="judge",
        cost_usd=Decimal(cost),
        status="completed",
        started_at=NOW,
        created_at=NOW,
    )


class World:
    """The engine's calls and the stored runs; `engine` is the entry point."""

    def __init__(self) -> None:
        self.calls = 0
        self.stored: list[AgentRunRecord] = []
        self.write_fails = False
        self.room = True
        self.asked: list[Decimal] = []

        async def engine(request: Any, credentials: Any) -> Any:
            report = await stub(request, credentials)
            return report.model_copy(update={"agent_runs": [paid(), paid()]})

        self.engine: Callable[[Any, Any], Any] = engine

    @property
    def cost(self) -> Decimal:
        return sum((r.cost_usd for r in self.stored), Decimal(0))


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    out = World()
    monkeypatch.setenv("CREATION_GATE_MODE", "score")
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()

    async def call(request: Any, credentials: Any) -> Any:
        out.calls += 1
        return await out.engine(request, credentials)

    async def insert(record: AgentRunRecord, *, reason: str) -> None:
        if out.write_fails:
            raise ConnectionError("gone")
        assert reason == "generate"
        out.stored.append(record)

    @asynccontextmanager
    async def uow(_tenant: Any) -> Any:
        yield SimpleNamespace(agent_runs=SimpleNamespace(insert=insert))

    async def prepare(_ctx: Any, _draft: Any) -> Any:
        return gate._Prepared(REQUEST, FindingSet(findings=tuple(REQUEST.deterministic_findings)))

    monkeypatch.setattr(health_seam, "call_evaluate_listing", call)
    monkeypatch.setattr(gate, "tenant_uow", uow)
    monkeypatch.setattr(gate, "_prepare", prepare)
    yield out
    get_settings.cache_clear()


async def run(at: float = 40.0, **over: Any) -> gate.GateResult:
    """The gate `at` seconds into the job."""
    found = await gate.run_gate(CTX, draft(**over), started=0.0, clock=lambda: at)
    assert found is not None
    return found


# ---- on and off ----


@pytest.mark.parametrize(
    "env",
    [
        {"CREATION_GATE_MODE": "off"},
        {"LISTING_HEALTH_ENABLED": "off"},
        {"LISTING_HEALTH_ENABLED": "pilot"},
        {"LISTING_HEALTH_ENABLED": "off", "CREATION_GATE_MODE": "fix"},
    ],
)
async def test_off_never_calls_the_engine(
    world: World, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    assert await gate.run_gate(CTX, draft(), started=0.0, clock=lambda: 1.0) is None
    assert world.calls == 0 and world.stored == []


def test_the_setting_is_off_by_default_and_refuses_another_word(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import Settings

    monkeypatch.delenv("CREATION_GATE_MODE", raising=False)
    assert Settings.model_fields["creation_gate_mode"].default == "off"
    monkeypatch.setenv("CREATION_GATE_MODE", "on")
    get_settings.cache_clear()
    with pytest.raises(SystemExit, match="CREATION_GATE_MODE"):
        get_settings()
    get_settings.cache_clear()


async def test_a_score_is_kept_and_its_runs_recorded_as_the_jobs(world: World) -> None:
    found = await run()
    scan = found.scan
    assert scan is not None and world.calls == 1
    assert (scan.target.reason, scan.target.job_id) == ("creation_gate", JOB)
    assert scan.target.listing_id == LISTING
    assert scan.cost == world.cost == Decimal("0.0006")
    assert found.unsaved == ()
    for record in world.stored:
        assert (record.tenant_id, record.job_id, record.listing_id) == (TENANT, JOB, LISTING)
        assert (record.feature, record.sku, record.request_id) == ("bulk", "SKU-1", "req-gate")
    assert found.summary == {
        "mode": "score",
        "cause": None,
        "score": str(scan.report.content_quality.score),
        "cost_usd": "0.000600",
    }


async def test_the_scan_id_is_the_jobs(world: World) -> None:
    first, again = await run(), await run()
    assert first.scan is not None and again.scan is not None
    assert first.scan.target.scan_id == again.scan.target.scan_id


# ---- every failure saves the draft unscored ----


async def _raises(*_: Any) -> Any:
    raise RuntimeError("boom")


async def _slow(*_: Any) -> Any:
    raise TimeoutError


async def _absent(*_: Any) -> Any:
    return None


async def _untrusted(request: Any, credentials: Any) -> Any:
    report = await stub(request, credentials)
    return report.model_copy(update={"checks_version": 999, "agent_runs": [paid("0.0005")]})


async def _no_calls(request: Any, credentials: Any) -> Any:
    return (await stub(request, credentials)).model_copy(update={"checks_version": 999})


async def _raises_with_runs(*_: Any) -> Any:
    error = RuntimeError("boom")
    error.agent_runs = [paid("0.0002")]  # type: ignore[attr-defined]
    raise error


async def _not_a_report(*_: Any) -> Any:
    return {"score": 100}


async def _thin(request: Any, credentials: Any) -> Any:
    """Healthy as far as it was measured, on too few checks to say so."""
    report = await stub(request, credentials)
    data = json.loads(report.model_dump_json())
    data["content_quality"].update(score="95.0", band="healthy", coverage="0.3")
    data["compliance_status"].update(state="clear")
    data.update(overall="insufficient_data", issues=[])
    data["agent_runs"] = [json.loads(paid("0.0004").model_dump_json())]
    return type(report).model_validate(data)


@pytest.mark.parametrize(
    ("engine", "cause", "cost"),
    [
        (_raises, "raised", "0.001"),
        (_raises_with_runs, "raised", "0.0002"),
        (_slow, "timeout", "0.001"),
        (_absent, "no_engine", "0"),
        (_untrusted, "untrusted", "0.0005"),
        (_no_calls, "untrusted", "0"),
        (_not_a_report, "untrusted", "0.001"),
        (_thin, "not_enough_data", "0.0004"),
    ],
)
async def test_a_failed_score_has_a_cause_and_is_charged_once(
    world: World, engine: Any, cause: str, cost: str
) -> None:
    world.engine = engine
    found = await run()
    assert found.scan is None and found.summary["cause"] == cause
    assert world.cost == Decimal(cost) == Decimal(found.summary["cost_usd"])
    assert len(world.stored) == (0 if cost == "0" else 1)


async def test_a_cut_off_call_is_one_marked_estimate(world: World) -> None:
    world.engine = _slow
    await run()
    [record] = world.stored
    assert (record.status, record.prompt_version) == ("timeout", gate.ESTIMATE)
    assert record.cost_usd == gate.SCORE_USD and record.model_used
    assert record.tokens.input == 0


async def test_the_engine_has_its_own_timeout(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEALTH_SCAN_TIMEOUT_SECONDS", "1")
    monkeypatch.setattr(gate, "SEAM_GRACE_S", -0.95)
    get_settings.cache_clear()

    async def hangs(*_: Any) -> Any:
        await asyncio.sleep(30)

    world.engine = hangs
    found = await run()
    assert found.summary["cause"] == "timeout" and world.cost == gate.SCORE_USD


async def test_a_stopped_worker_keeps_the_charge_and_passes_the_cancel_on(world: World) -> None:
    entered = asyncio.Event()

    async def hangs(*_: Any) -> Any:
        entered.set()
        await asyncio.sleep(30)

    world.engine = hangs
    task = asyncio.create_task(run())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [r.cost_usd for r in world.stored] == [gate.SCORE_USD]


async def test_runs_that_could_not_be_stored_go_with_the_draft(world: World) -> None:
    world.write_fails = True
    found = await run()
    assert found.scan is not None and world.stored == []
    assert [r.cost_usd for r in found.unsaved] == [Decimal("0.0003")] * 2
    assert {(r.tenant_id, r.job_id, r.feature) for r in found.unsaved} == {(TENANT, JOB, "bulk")}


@pytest.mark.parametrize("cause", ["adopted", "gone", "no_definitions", "no_room"])
async def test_a_draft_that_is_not_scored_costs_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, cause: Any
) -> None:
    async def skips(*_: Any) -> Any:
        raise gate._Skipped(cause)

    monkeypatch.setattr(gate, "_prepare", skips)
    found = await run()
    assert (found.scan, found.summary["cause"]) == (None, cause)
    assert world.calls == 0 and world.stored == []


async def test_a_failed_read_or_missing_key_is_a_skip(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(gate, "_prepare", _raises)
        assert (await run()).summary["cause"] == "error"

    def no_key(_settings: Any) -> Any:
        raise SeamPortError(ErrorCode.INTERNAL_ERROR, "no key")

    monkeypatch.setattr(gate, "health_scan_credentials", no_key)
    assert (await run()).summary["cause"] == "credentials"
    assert world.calls == 0


# ---- time and money ----


@pytest.mark.parametrize(
    ("budget_s", "last"),
    [("75", 180), ("120", 135)],  # 300 s job, 30 s to save, the call's budget and 15 s grace
)
async def test_no_score_starts_that_could_outlive_the_job(
    world: World, monkeypatch: pytest.MonkeyPatch, budget_s: str, last: int
) -> None:
    monkeypatch.setenv("HEALTH_SCAN_TIMEOUT_SECONDS", budget_s)
    get_settings.cache_clear()
    assert (await run(at=last - 1)).scan is not None
    for late in (last, last + 1, 299):
        assert (await run(at=late)).summary["cause"] == "no_time"
    assert world.calls == 1


async def test_slow_reads_use_up_the_time_to_start(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def slow(*_: Any) -> Any:
        await asyncio.sleep(30)

    monkeypatch.setattr(gate, "_prepare", slow)
    assert (await run(at=179.95)).summary["cause"] == "no_time"
    assert world.calls == 0


@pytest.mark.parametrize(("spent", "scored"), [("0.019", True), ("0.0191", False), ("1", False)])
async def test_the_jobs_planned_spend_stays_inside_its_reservation(
    world: World, spent: str, scored: bool
) -> None:
    found = await run(spent=Decimal(spent))
    assert (found.scan is not None) is scored
    assert found.summary["cause"] == (None if scored else "job_budget")
    assert world.calls == int(scored)


# ---- the rewrite's time and money (what it keeps: `test_creation_gate_db`) ----


@pytest.fixture
def rewrites(world: World, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Mode `fix` with a draft that fails its gate; the credentials of each `propose_fix` call,
    which then fails."""
    sent: list[Any] = []

    async def propose(_request: Any, credentials: Any) -> Any:
        sent.append(credentials)
        raise TimeoutError

    async def room(*_: Any) -> bool:
        return world.room

    monkeypatch.setenv("CREATION_GATE_MODE", "fix")
    monkeypatch.setenv("LISTING_HEALTH_FIXES_ENABLED", "on")
    get_settings.cache_clear()
    monkeypatch.setattr(health_seam, "gate_issue_keys", lambda _report: ("t02:weak_title",))
    monkeypatch.setattr(creation_gate_rewrite, "fix_request", lambda *_a, **_k: object())
    monkeypatch.setattr(fix_seam, "call_propose_fix", propose)
    monkeypatch.setattr(gate, "gate_has_room", room)
    return sent


FAILING: Any = object()  # the rewrite's rules: `fix_request` is patched, nothing reads them


async def test_no_rewrite_starts_after_125_s(world: World, rewrites: list[Any]) -> None:
    late = await run(at=125, rewrite=FAILING)
    assert late.scan is not None and late.summary["rewrite"]["cause"] == "no_time"
    assert rewrites == []
    cut = await run(at=124, rewrite=FAILING)
    assert cut.scan is not None and cut.rewritten is None
    assert cut.summary["rewrite"]["cause"] == "timeout"
    assert [c.timeout_seconds for c in rewrites] == [gate.REWRITE_S]
    estimate = world.stored[-1]
    assert (estimate.trigger, estimate.cost_usd) == ("correct", gate.REWRITE_USD)


async def test_a_rewrite_needs_room_for_itself_and_the_second_score(
    world: World, rewrites: list[Any]
) -> None:
    # the first score costs 0.0006, the round is planned at 0.002, the job holds 0.02
    spent = await run(spent=Decimal("0.0175"), rewrite=FAILING)
    assert spent.scan is not None and spent.summary["rewrite"]["cause"] == "job_budget"
    world.room = False
    full = await run(rewrite=FAILING)
    assert full.scan is not None and full.summary["rewrite"]["cause"] == "no_room"
    assert rewrites == []


@pytest.mark.parametrize("fixes", ["off", "pilot"])
async def test_fix_only_scores_while_the_fixes_switch_is_off(
    world: World, rewrites: list[Any], monkeypatch: pytest.MonkeyPatch, fixes: str
) -> None:
    monkeypatch.setenv("LISTING_HEALTH_FIXES_ENABLED", fixes)
    get_settings.cache_clear()
    found = await run(rewrite=FAILING)
    assert found.scan is not None and found.summary["mode"] == "score"
    assert "rewrite" not in found.summary and rewrites == []
