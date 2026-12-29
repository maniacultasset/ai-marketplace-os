"""Tech-lead doc v1.1 2.13 (V2-DECISIONS 39): a fix fails closed without a trusted re-score.

An unavailable (no checks, no seam), failed (the seam raises or times out) or untrusted
(`check_report` refuses it) re-score ends the fix job `GENERATION_FAILED` with a sentence the
seller can read and never reaches the persist step, so no version a
person could approve is drafted; the job's terminal hook then rejects the fix. Proved over the DB
in `tests/integration/test_health_fix_api.py::test_an_unscored_fix_drafts_no_version`.

Metering: a re-score that may have paid for judge calls stays metered. An untrusted report's run
records are stored before the job fails; a raise stores the records it carries; a timeout, or a
failure with no stored records, keeps the reservation as the spend (`zero_reservation=False`).
"""

from __future__ import annotations

import types
import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.services import pipeline_deps
from app.services.listing_health import fix_checks as fc
from app.services.listing_health import report_fields as rf
from app.services.listing_health.seller_truth import NO_TRUTH, SellerTruth
from app.workers import fix_market, health_seam
from app.workers import health_fix_job as job
from app.workers.errors import JobFailed
from app.workers.registry import JobContext
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

TENANT = uuid.uuid4()


def _ctx() -> JobContext:
    payload = {
        "mode": "health_fix",
        "listing_id": str(uuid.uuid4()),
        "fix_id": str(uuid.uuid4()),
        "scan_id": str(uuid.uuid4()),
        "base_version_id": str(uuid.uuid4()),
        "issue_keys": ["t03:title_missing_fit"],
        "target_fields": ["content.title"],
    }
    return JobContext(uuid.uuid4(), TENANT, JobKind.LISTING_GENERATE, "req-fix", payload)


def _check(hard_gate: bool = False) -> Any:
    return types.SimpleNamespace(check_id="T03", hard_gate=hard_gate)


def _loaded(defs: Any = "default") -> Any:
    if defs == "default":
        defs = types.SimpleNamespace(checks=[_check()], checks_version="v1", dimensions=[])
    listing = types.SimpleNamespace(
        id=uuid.uuid4(), category="kurta", marketplace="amazon", locked_paths=[]
    )
    return types.SimpleNamespace(listing=listing, defs=defs, truth=NO_TRUTH, undone=None)


CREDS = types.SimpleNamespace(timeout_seconds=1)
RAISED_COST = Decimal("0.0042")  # what the stubbed `_store_raised` reports it stored


@pytest.fixture
def seams(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The re-score's pure helpers stubbed; `state["answer"]` is what the evaluator does."""
    state: dict[str, Any] = {"answer": None, "trusted": True, "stored": 0, "raised": []}
    report = types.SimpleNamespace(name="report")
    health = types.SimpleNamespace(category_pack_version=None)  # the score keeps the pack
    monkeypatch.setattr(job, "build_draft_health_listing", lambda *_a, **_k: (health, object()))
    monkeypatch.setattr(job, "draft_findings", lambda *_a, **_k: types.SimpleNamespace(findings=[]))

    async def market(*_a: Any) -> Any:
        return types.SimpleNamespace(findings=[])

    monkeypatch.setattr(job, "market_findings", market)
    monkeypatch.setattr(job, "EvaluateRequest", lambda **kw: types.SimpleNamespace(**kw))
    monkeypatch.setattr(job, "input_digest", lambda _r: b"d" * 32)
    monkeypatch.setattr(
        job, "check_report", lambda r, *_a, **_k: r if state["trusted"] else "hard_gates"
    )
    monkeypatch.setattr(rf, "agent_runs", lambda _r: [])

    async def store(*_a: Any) -> Decimal:
        state["stored"] += 1
        return Decimal("0")

    monkeypatch.setattr(job, "_store_records", store)

    async def store_raised(_ctx: Any, _loaded: Any, carrier: Any) -> Decimal | None:
        state["raised"].append(carrier)
        return RAISED_COST if getattr(carrier, "agent_runs", None) else None

    monkeypatch.setattr(job, "_store_raised", store_raised)

    async def evaluate(*_a: Any) -> Any:
        answer = state["answer"]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(health_seam, "call_evaluate_listing", evaluate)
    state["report"] = report
    return state


def _assert_unscored(
    failed: JobFailed, *, zero_reservation: bool = True, cost: Decimal = Decimal("0")
) -> None:
    assert failed.zero_reservation is zero_reservation and failed.persist is None
    assert isinstance(failed, job._Unscored) and failed.cost == cost  # the round's event cost
    assert failed.report.error_code == ErrorCode.GENERATION_FAILED
    assert [e.message for e in failed.report.errors] == [job.UNSCORED]


async def _rescore(loaded: Any) -> Any:
    return await job._rescore(_ctx(), loaded, object(), uuid.uuid4(), object(), CREDS)  # type: ignore[arg-type]


async def test_no_checks_for_the_category_fails_closed(seams: dict[str, Any]) -> None:
    with pytest.raises(JobFailed) as caught:
        await _rescore(_loaded(defs=None))
    _assert_unscored(caught.value)


async def test_no_evaluator_fails_closed(seams: dict[str, Any]) -> None:
    seams["answer"] = None  # prod today: PIPELINE_REF 3ed2bf6 has no evaluate_listing
    with pytest.raises(JobFailed) as caught:
        await _rescore(_loaded())
    _assert_unscored(caught.value)
    assert seams["stored"] == 0


@pytest.mark.parametrize("error", [RuntimeError("evaluator down"), TimeoutError()])
async def test_a_failed_or_timed_out_score_fails_closed(
    seams: dict[str, Any], error: BaseException
) -> None:
    """No record stands for the calls it may have paid for: the reservation stays as the spend."""
    seams["answer"] = error
    with pytest.raises(JobFailed) as caught:
        await _rescore(_loaded())
    _assert_unscored(caught.value, zero_reservation=False)
    # a raise is offered to the records store; a timeout carries nothing to store
    assert seams["raised"] == ([] if isinstance(error, TimeoutError) else [error])


async def test_a_raised_score_with_records_meters_them(seams: dict[str, Any]) -> None:
    error = RuntimeError("judge failed")
    error.agent_runs = [object()]  # type: ignore[attr-defined]
    seams["answer"] = error
    with pytest.raises(JobFailed) as caught:
        await _rescore(_loaded())
    _assert_unscored(caught.value, cost=RAISED_COST)  # the stored records stand for the spend
    assert seams["raised"] == [error]


async def test_an_untrusted_score_fails_closed_and_meters_its_records(
    seams: dict[str, Any],
) -> None:
    report = types.SimpleNamespace(name="report", agent_runs=[object()])
    seams["answer"], seams["trusted"] = report, False
    with pytest.raises(JobFailed) as caught:
        await _rescore(_loaded())
    _assert_unscored(caught.value, cost=RAISED_COST)  # its stored records stand for the spend
    assert seams["raised"] == [report]  # metered, never stored as a score


async def test_an_untrusted_score_with_no_records_keeps_the_reservation(
    seams: dict[str, Any],
) -> None:
    seams["answer"], seams["trusted"] = seams["report"], False  # carries no agent_runs
    with pytest.raises(JobFailed) as caught:
        await _rescore(_loaded())
    _assert_unscored(caught.value, zero_reservation=False)
    assert seams["raised"] == [seams["report"]]


async def test_an_untrusted_score_that_paid_for_nothing_zeroes_the_reservation(
    seams: dict[str, Any],
) -> None:
    report = types.SimpleNamespace(name="report", agent_runs=[])  # no model call made
    seams["answer"], seams["trusted"] = report, False
    with pytest.raises(JobFailed) as caught:
        await _rescore(_loaded())
    _assert_unscored(caught.value)
    assert seams["raised"] == []


async def test_a_trusted_score_is_returned(seams: dict[str, Any]) -> None:
    """Guard-must-fail for the four above: the same stubs with a trusted answer score the fix."""
    seams["answer"] = seams["report"]
    score = await _rescore(_loaded())
    assert score.report is seams["report"] and score.target.reason == "fix_verify"


async def test_a_trusted_score_keeps_the_request_pack_version(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """0046: the re-score carries the request's category pack version to its stored scan."""
    health = types.SimpleNamespace(category_pack_version=4)
    monkeypatch.setattr(job, "build_draft_health_listing", lambda *_a, **_k: (health, object()))
    seams["answer"] = seams["report"]
    score = await _rescore(_loaded())
    assert score.pack_version == 4


async def test_the_rescore_reads_the_facts_the_first_scan_read(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    truth, sent = SellerTruth({"color": "Navy"}, None), []
    monkeypatch.setattr(job, "with_seller_truth", lambda _health, given: given)

    async def evaluate(request: Any, *_a: Any) -> Any:
        sent.append(request.listing)
        return seams["report"]

    monkeypatch.setattr(health_seam, "call_evaluate_listing", evaluate)
    loaded = _loaded()
    loaded.truth = truth
    await _rescore(loaded)
    assert sent == [truth]


@pytest.mark.parametrize(("answer", "zero"), [(None, True), (TimeoutError(), False)])
async def test_an_unscored_fix_never_reaches_persist(
    seams: dict[str, Any], monkeypatch: pytest.MonkeyPatch, answer: Any, zero: bool
) -> None:
    """The whole job: past the proposal, merge and re-check, an unavailable re-score raises before
    `make_persist`, so no version, after-scan or `set_after` is written. A timed-out re-score's
    kept reservation reaches the job's failure through the final round."""
    loaded = types.SimpleNamespace(
        **vars(_loaded()),
        # the base version number (the dry run sends +1) and its content (the market check's base)
        base=types.SimpleNamespace(version=1, model_dump=lambda **_k: {}),
        base_version_id=uuid.uuid4(),
        locked=(),
        published=None,
        product={},
        report=object(),
        rules=types.SimpleNamespace(template_id=None, ruleset=types.SimpleNamespace(rules=[])),
        family=(object(), object()),
        rejections=(),
    )

    async def load(*_a: Any) -> Any:
        return loaded

    async def nothing(*_a: Any) -> None:
        return None

    async def propose(*_a: Any) -> Any:
        result = types.SimpleNamespace(changes=[types.SimpleNamespace(field_path="content.title")])
        return job._Proposal(result, Decimal("0"))  # type: ignore[arg-type]

    async def market(*_a: Any) -> Any:
        return fc.passed("marketplace")

    recorded: list[Any] = []

    async def record(*args: Any) -> None:
        recorded.append(args[3])

    def no_persist(*_a: Any) -> Any:
        raise AssertionError("an unscored fix reached persist")

    monkeypatch.setattr(job, "v2_feature_on", lambda *_a: True)
    monkeypatch.setattr(job, "_load", load)
    monkeypatch.setattr(pipeline_deps, "health_credentials", lambda _s: CREDS)
    monkeypatch.setattr(job, "ProposeFixRequest", lambda **kw: types.SimpleNamespace(**kw))
    monkeypatch.setattr(rf, "checks_version", lambda _r: "v1")
    monkeypatch.setattr(job, "_reserve", nothing)
    monkeypatch.setattr(job, "_propose", propose)
    monkeypatch.setattr(job, "apply_changes", lambda *_a: types.SimpleNamespace(model_dump=dict))
    monkeypatch.setattr(job, "changed_paths", lambda *_a: ("content.title",))
    monkeypatch.setattr(job, "_rules", lambda *_a, **_k: types.SimpleNamespace(blocking=[]))
    monkeypatch.setattr(job, "make_persist", no_persist)
    monkeypatch.setattr(job, "deterministic", lambda *_a: fc.passed("deterministic"))
    monkeypatch.setattr(fix_market, "marketplace_validate", market)
    monkeypatch.setattr(job, "_record_failed", record)
    seams["answer"] = answer
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx())
    _assert_unscored(caught.value, zero_reservation=zero)
    # one round only (no retry), recorded as a failed validation with the re-score unavailable
    [round_] = recorded
    assert not round_.validation.passed and round_.final
    assert [c.outcome for c in round_.validation.checks] == [
        "passed",
        "passed",
        "unavailable",
        "not_run",
    ]


async def test_no_checks_fails_before_the_reservation_and_the_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A category with no current checks (say, recategorized since the scan) can never be
    re-scored, so the job fails right after the load: no reservation, no paid proposal."""
    loaded = _loaded(defs=None)

    async def load(*_a: Any) -> Any:
        return loaded

    async def never(*_a: Any) -> Any:
        raise AssertionError("reached the reservation or the proposal")

    def no_credentials(_s: Any) -> Any:
        raise AssertionError("read the seam credentials")

    monkeypatch.setattr(job, "v2_feature_on", lambda *_a: True)
    monkeypatch.setattr(job, "_load", load)
    monkeypatch.setattr(pipeline_deps, "health_credentials", no_credentials)
    monkeypatch.setattr(job, "_reserve", never)
    monkeypatch.setattr(job, "_propose", never)
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx())
    _assert_unscored(caught.value)


def _record(cost: str) -> Any:
    from datetime import UTC, datetime

    from mkos_schemas.agent import AgentRunRecord

    now = datetime.now(UTC)
    return AgentRunRecord(
        id=uuid.uuid4(),
        tenant_id=TENANT,
        request_id="req-fix",
        agent_name="health",
        trigger="evaluate",
        model_used="judge-model",
        cost_usd=Decimal(cost),
        status="completed",
        started_at=now,
        created_at=now,
    )


@pytest.mark.parametrize(
    ("runs", "stored"),
    [
        ([_record("0.001"), _record("0.002")], Decimal("0.003")),
        ([object()], None),  # none that validate: nothing stored, the reservation stays
        ([_record("0.001")] * (job.MAX_SALVAGED_RUNS + 1), None),  # over the cap: none stored
    ],
)
async def test_the_real_store_raised_meters_a_report_shaped_answer(
    monkeypatch: pytest.MonkeyPatch, runs: list[Any], stored: Decimal | None
) -> None:
    """The real `_store_raised` / `_salvage` on an untrusted report-shaped answer (no stub): the
    records it carries reach `_store_records` and their total comes back."""
    written: list[Any] = []

    async def store(_ctx: Any, _loaded: Any, records: list[Any]) -> Decimal:
        written.extend(records)
        return sum((r.cost_usd for r in records), Decimal("0"))

    monkeypatch.setattr(job, "_store_records", store)
    report = types.SimpleNamespace(name="report", agent_runs=runs)
    got = await job._meter_untrusted(_ctx(), _loaded(), report)
    assert got == stored
    assert len(written) == (len(runs) if stored is not None else 0)
