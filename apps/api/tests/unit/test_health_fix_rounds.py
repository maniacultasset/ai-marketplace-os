"""Tech-lead doc v1.1 2.13: a fix passes four checks in rounds before a person sees it.

The job's seams are stubbed (load, reservation, proposal, merge, rules, the four checks, the
re-score), so these pin the round logic, what each round records, what the seller reads when the
fix is dropped, and the deferred hand-over: an approved or published listing moves only after a
passing round, and never when it changed under the check. Proved over the DB in
`tests/integration/test_health_fix_safety_db.py`.
"""

from __future__ import annotations

import json
import types
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.services import pipeline_deps
from app.services.ai_credit import REASON_CODE
from app.services.listing_health import fix_checks as fc
from app.services.listing_health import report_fields as rf
from app.workers import fix_market, fix_seam
from app.workers import health_fix_job as job
from app.workers.errors import JobFailed
from app.workers.payloads import HealthFixPayload
from app.workers.registry import JobContext
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind
from mkos_schemas.health import MAX_FIX_FAILED_ROUNDS

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"
TENANT = uuid.uuid4()
CREDS = types.SimpleNamespace(timeout_seconds=1)


def _ctx(**extra: Any) -> JobContext:
    payload = {
        "mode": "health_fix",
        "listing_id": str(uuid.uuid4()),
        "fix_id": str(uuid.uuid4()),
        "scan_id": str(uuid.uuid4()),
        "base_version_id": str(uuid.uuid4()),
        "issue_keys": ["t03:title_missing_fit"],
        "target_fields": ["content.title"],
        **extra,
    }
    return JobContext(uuid.uuid4(), TENANT, JobKind.LISTING_GENERATE, "req-fix", payload)


def _listing(status: str = "published") -> Any:
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        status=status,
        status_reason=None,
        approved_version_id=uuid.uuid4(),
        current_version_id=uuid.uuid4(),
        paused_at=None,
        archived_at=None,
        category="kurta",
        marketplace="amazon",
        locked_paths=[],
    )


def _loaded(deferred: bool, listing: Any = None) -> Any:
    return types.SimpleNamespace(
        listing=listing or _listing("published" if deferred else "generating"),
        defs=types.SimpleNamespace(checks=[], checks_version=1, dimensions=[]),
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
        created_by=uuid.uuid4(),
        deferred=deferred,
        undone=None,  # not a rollback
    )


class _Req(types.SimpleNamespace):
    """`ProposeFixRequest` stand-in: each round's request is recorded by `propose`."""

    def model_copy(self, *, update: dict[str, Any]) -> _Req:
        return _Req(**{**vars(self), **update})


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`state["det"]` / `state["rescore"]`: one outcome per round (the last repeats)."""
    state: dict[str, Any] = {
        "loaded": _loaded(False),
        "det": ["passed"],
        "rescore": ["passed"],
        "recorded": [],
        "proposals": 0,
        "untrusted": False,
        "same": False,  # every round proposes the same changes
        "extended": 0,  # retry reservations taken
    }

    async def load(*_a: Any) -> Any:
        return state["loaded"]

    async def nothing(*_a: Any) -> None:
        return None

    async def propose(_ctx: Any, _loaded: Any, request: Any, _creds: Any) -> Any:
        state["proposals"] += 1
        state.setdefault("request_ids", []).append(request.request_id)
        state.setdefault("failed_rounds", []).append(getattr(request, "failed_rounds", []))
        if state["untrusted"]:
            return job._Proposal(None, Decimal("0.01"), "off_target")
        if state.get("empty"):  # the engine proposed nothing
            nothing: Any = types.SimpleNamespace(changes=[])
            return job._Proposal(nothing, Decimal("0.01"))
        # each round its own rewrite unless `same`: a repeat ends the rounds (`changes_digest`)
        after = "same" if state["same"] else f"title {state['proposals']}"
        body = {"field_path": "content.title", "after": after}
        change = types.SimpleNamespace(field_path="content.title", model_dump=lambda **_k: body)
        result: Any = types.SimpleNamespace(changes=[change])
        return job._Proposal(result, Decimal("0.01"))

    def pick(key: str) -> str:
        outcomes: list[str] = state[key]
        made: int = state["proposals"]
        return str(outcomes[min(made, len(outcomes)) - 1])

    def deterministic(*_a: Any) -> Any:
        outcome = pick("det")
        return (
            fc.passed("deterministic")
            if outcome == "passed"
            else fc.failed("deterministic", ["content.title: Too long."])
        )

    async def market(*args: Any) -> Any:
        state.setdefault("market_args", []).append(args)
        found: Any = state.get("market")
        return found if found is not None else fc.passed("marketplace")

    async def rescore(*_a: Any) -> Any:
        return types.SimpleNamespace(
            report=types.SimpleNamespace(model_dump=lambda **_k: state.get("report", {})),
            cost=Decimal("0.02"),
            target=types.SimpleNamespace(scan_id=uuid.uuid4()),
            digest=b"d" * 32,
        )

    def rescore_check(*_a: Any) -> Any:
        outcome = pick("rescore")
        why = state.get("rescore_why", "t: no")
        return fc.passed("rescore") if outcome == "passed" else fc.failed("rescore", [why])

    async def record(ctx: Any, loaded: Any, fix_id: Any, rnd: Any, number: int) -> None:
        state["recorded"].append((number, rnd))

    async def extend(_ctx: Any) -> None:
        state["extended"] += 1
        refused: JobFailed | None = state.get("refuse_extend")
        if refused is not None:
            raise refused

    monkeypatch.setattr(job, "v2_feature_on", lambda *_a: True)
    monkeypatch.setattr(job, "_load", load)
    monkeypatch.setattr(pipeline_deps, "health_credentials", lambda _s: CREDS)
    monkeypatch.setattr(job, "ProposeFixRequest", _Req)
    monkeypatch.setattr(rf, "checks_version", lambda _r: 1)
    monkeypatch.setattr(job, "_reserve", nothing)
    monkeypatch.setattr(job, "_extend_reservation", extend)
    monkeypatch.setattr(job, "_propose", propose)
    monkeypatch.setattr(job, "apply_changes", lambda *_a: types.SimpleNamespace(model_dump=dict))
    monkeypatch.setattr(job, "changed_paths", lambda *_a: ("content.title",))
    monkeypatch.setattr(job, "_rules", lambda *_a, **_k: types.SimpleNamespace(blocking=[]))
    monkeypatch.setattr(job, "deterministic", deterministic)
    monkeypatch.setattr(fix_market, "marketplace_validate", market)
    monkeypatch.setattr(job, "_rescore", rescore)
    monkeypatch.setattr(fc, "rescore_check", rescore_check)
    monkeypatch.setattr(fc, "regression_check", lambda *_a, **_k: fc.passed("regression"))
    monkeypatch.setattr(job, "_record_failed", record)
    monkeypatch.setattr(job, "make_persist", lambda _plan: nothing)
    monkeypatch.setattr(job, "PersistPlan", lambda **kw: types.SimpleNamespace(**kw))
    monkeypatch.setattr(job, "Pins", lambda **kw: types.SimpleNamespace(**kw))
    monkeypatch.setattr(job, "listing_facts_digest", lambda *_a: b"")
    state["loaded"].rules.ruleset = types.SimpleNamespace(rules_version=1)
    state["loaded"].rules.template_version = 1
    state["loaded"].rules.template = None
    return state


async def test_three_failed_rounds_drop_the_fix_with_why(harness: dict[str, Any]) -> None:
    harness["det"] = ["failed"]
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx())
    failed = caught.value
    assert harness["proposals"] == fc.MAX_FIX_ROUNDS == 3
    # each round its own request id, so an engine's run records never collide across rounds
    assert harness["request_ids"] == ["req-fix", "req-fix:r2", "req-fix:r3"]
    assert [n for n, _r in harness["recorded"]] == [1, 2, 3]
    assert all(not r.validation.passed for _n, r in harness["recorded"])
    assert failed.persist is None and failed.report.error_code == ErrorCode.GENERATION_FAILED
    [message] = [e.message for e in failed.report.errors]
    assert message == "Kuinn couldn't fix this safely: Title: Too long."


async def test_wording_that_breaks_still_drops_the_fix_cleanly(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seller's words are a courtesy: when they cannot be made, the fix is still dropped
    with the fixed sentence, never as a crashed job."""

    def boom(*_a: Any, **_k: Any) -> Any:
        raise ValueError("an odd stored shape")

    monkeypatch.setattr(job, "seller_reasons", boom)
    harness["det"] = ["failed"]
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx())
    assert caught.value.report.error_code == ErrorCode.GENERATION_FAILED
    [message] = [e.message for e in caught.value.report.errors]
    assert message == "Kuinn couldn't fix this safely."


@pytest.mark.parametrize("same", [False, True])  # the last round, or the round a repeat names
async def test_the_dropped_fix_says_why_in_the_seller_s_words(
    harness: dict[str, Any], same: bool
) -> None:
    """The job's message is worded with the round's own report; the round and the engine's
    `failed_rounds` keep the stored reason."""
    key = "t03:title_missing_fit"
    why = f"{key}: the fix did not resolve or improve the issue."
    harness.update(rescore=["failed"], rescore_why=why, same=same)
    harness["report"] = {"issues": [{"issue_key": key, "recommendation": "Add the fit"}]}
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx())
    [message] = [e.message for e in caught.value.report.errors]
    assert message == "Kuinn couldn't fix this safely: The fix did not solve this: Add the fit."
    assert fc.failure_reasons(harness["recorded"][0][1].validation) == [why]
    assert fc.failure_reasons(harness["failed_rounds"][1][0]) == [why]


async def test_each_retry_carries_the_verdicts_of_the_rounds_before_it(
    harness: dict[str, Any],
) -> None:
    """The first try carries none; a retry carries every earlier verdict, oldest first."""
    harness["det"] = ["failed", "passed"]
    harness["rescore"] = ["failed"]
    with pytest.raises(JobFailed):
        await job.run_health_fix(_ctx())
    first, second, third = harness["failed_rounds"]
    recorded = [r.validation for _n, r in harness["recorded"]]
    assert first == [] and second == recorded[:1] and third == recorded[:2]
    assert fc.failure_reasons(third[0]) == ["content.title: Too long."]
    assert fc.failure_reasons(third[1]) == ["t: no"]
    assert fc.MAX_FIX_ROUNDS - 1 == MAX_FIX_FAILED_ROUNDS


async def test_each_retry_takes_its_reservation_again(harness: dict[str, Any]) -> None:
    harness["det"] = ["failed"]
    with pytest.raises(JobFailed):
        await job.run_health_fix(_ctx())
    assert harness["proposals"] == 3
    assert harness["extended"] == 2  # before rounds 2 and 3, never before round 1


async def test_a_retry_the_budget_refuses_ends_the_rounds(harness: dict[str, Any]) -> None:
    """The daily cap has no room for a retry: no second proposal, the V1 budget failure."""
    harness["det"] = ["failed"]
    harness["refuse_extend"] = job._fail(
        _ctx(), ErrorCode.BUDGET_EXCEEDED, "The daily AI budget is used up."
    )
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx())
    assert harness["proposals"] == 1
    assert [n for n, _r in harness["recorded"]] == [1]
    assert caught.value.report.error_code == ErrorCode.BUDGET_EXCEEDED


async def test_a_repeated_proposal_ends_the_rounds_without_its_checks(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 2 proposes round 1's changes: no check runs on it, its event records the repeat, and
    the fix is dropped with round 1's reasons, with no third round."""
    harness["det"] = ["failed"]
    harness["same"] = True
    checked: list[int] = []
    deterministic = job.deterministic

    def counting(*a: Any) -> Any:
        checked.append(harness["proposals"])
        return deterministic(*a)

    monkeypatch.setattr(job, "deterministic", counting)
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx())
    assert harness["proposals"] == 2
    assert checked == [1]  # round 2 ran no check
    (first_n, _first), (second_n, second) = harness["recorded"]
    assert (first_n, second_n) == (1, 2)
    assert second.repeated and second.validation.checks[0].reasons == [job.REPEATED]
    [message] = [e.message for e in caught.value.report.errors]
    assert message == "Kuinn couldn't fix this safely: Title: Too long."
    assert caught.value.report.error_code == ErrorCode.GENERATION_FAILED


def test_the_change_digest_ignores_order_and_sees_any_difference() -> None:
    def change(path: str, after: str) -> Any:
        body = {"field_path": path, "after": after}
        return types.SimpleNamespace(model_dump=lambda **_k: body)

    a, b = change("content.title", "x"), change("content.bullets[0]", "y")
    assert job.changes_digest([a, b]) == job.changes_digest([b, a])
    assert job.changes_digest([a, b]) != job.changes_digest([a, change("content.bullets[0]", "z")])
    assert job.changes_digest([]) is None


async def test_extend_reservation_releases_then_reserves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.workers import budget

    calls: list[str] = []

    async def release(*_a: Any) -> bool:
        calls.append("release")
        return True

    async def reserve(*_a: Any, **_k: Any) -> bool:
        calls.append("reserve")
        return True

    monkeypatch.setattr(budget, "release", release)
    monkeypatch.setattr(budget, "reserve", reserve)
    await job._extend_reservation(_ctx())
    assert calls == ["release", "reserve"]


@pytest.mark.parametrize(
    ("scope", "reason", "code"),
    [
        ("tenant", None, ErrorCode.BUDGET_EXCEEDED),
        ("global", None, ErrorCode.BUDGET_EXCEEDED),
        ("credit", "credit_exhausted", ErrorCode.AI_CREDIT_EXHAUSTED),
        ("credit", "key_invalid", REASON_CODE["key_invalid"]),
    ],
)
async def test_extend_reservation_refused_is_the_budget_failure(
    monkeypatch: pytest.MonkeyPatch, scope: str, reason: str | None, code: ErrorCode
) -> None:
    """A daily cap is the V1 budget failure; the platform AI pause (credit) is its own code and
    message, as on the first reservation."""
    from app.services.budget import CREDIT_MESSAGES
    from app.workers import budget

    async def release(*_a: Any) -> bool:
        return True

    async def reserve(*_a: Any, **_k: Any) -> bool:
        raise budget.BudgetRefused(scope, reason)  # type: ignore[arg-type]

    monkeypatch.setattr(budget, "release", release)
    monkeypatch.setattr(budget, "reserve", reserve)
    with pytest.raises(JobFailed) as caught:
        await job._extend_reservation(_ctx())
    assert caught.value.report.error_code == code
    message = caught.value.report.errors[0].message
    if reason is None:
        assert message == "The daily AI budget is used up."
    else:
        assert message == CREDIT_MESSAGES[reason]  # type: ignore[index]


async def test_extend_reservation_with_a_moved_fence_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.workers import budget

    async def release(*_a: Any) -> bool:
        return False  # a newer attempt owns the row

    monkeypatch.setattr(budget, "release", release)
    with pytest.raises(JobFailed) as caught:
        await job._extend_reservation(_ctx())
    assert caught.value.report.error_code == ErrorCode.INTERNAL_ERROR


async def test_a_retry_that_passes_is_drafted_as_its_round(harness: dict[str, Any]) -> None:
    harness["rescore"] = ["failed", "passed"]
    outcome: Any = await job.run_health_fix(_ctx())
    assert harness["proposals"] == 2
    [(number, first)] = harness["recorded"]
    assert number == 1 and first.validation.checks[2].outcome == "failed"
    assert outcome.persist is not None and outcome.result["round"] == 2


async def test_an_untrusted_answer_is_a_failed_round_not_a_crash(harness: dict[str, Any]) -> None:
    harness["untrusted"] = True
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx())
    assert len(harness["recorded"]) == 3
    assert job.OFF_CONTRACT in caught.value.report.errors[0].message


async def test_a_seam_timeout_keeps_the_reservation_as_spend(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()  # the real `_propose`, the rest stubbed again below
    loaded = _loaded(False)

    async def timeout(*_a: Any, **_k: Any) -> Any:
        raise TimeoutError

    monkeypatch.setattr(fix_seam, "call_propose_fix", timeout)
    with pytest.raises(JobFailed) as caught:
        await job._propose(_ctx(), loaded, object(), CREDS)  # type: ignore[arg-type]
    assert caught.value.report.error_code == ErrorCode.JOB_TIMEOUT
    assert caught.value.zero_reservation is False


async def test_an_empty_proposal_is_final_at_once(harness: dict[str, Any]) -> None:
    """No changes at all: one round (its event recorded), no retry reservation, no further
    paid proposal, and the fix fails with `NO_CHANGE`."""
    harness["empty"] = True
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx())
    assert harness["proposals"] == 1 and harness["extended"] == 0
    [(number, rnd)] = harness["recorded"]
    assert number == 1 and rnd.empty and not rnd.validation.passed
    assert fc.failure_reasons(rnd.validation) == [job.NO_CHANGE]
    assert caught.value.report.error_code == ErrorCode.GENERATION_FAILED
    assert [e.message for e in caught.value.report.errors] == [job.NO_CHANGE]
    assert caught.value.zero_reservation is True  # the round's records are the spend


def _agent_runs() -> list[Any]:
    from pathlib import Path

    from mkos_schemas.agent import AgentRunRecord

    raw = Path(__file__).resolve().parents[4] / "packages/schemas/fixtures/AgentRunRecord.json"
    record = AgentRunRecord.model_validate_json(raw.read_text(encoding="utf-8"))
    return [record, record.model_copy(update={"cost_usd": Decimal("0.0042")})]


class _PaidError(RuntimeError):
    def __init__(self, agent_runs: Any) -> None:
        super().__init__("judge failed")
        self.agent_runs = agent_runs


@pytest.mark.parametrize(
    ("raised", "stored"),
    [
        (_PaidError(_agent_runs()), True),
        (RuntimeError("pipeline bug"), False),  # no records: the reservation is the spend
        (_PaidError([]), False),
        (_PaidError([{"not": "a record"}]), False),  # records that do not validate: none kept
        # more than the cap: the extra calls would go unmetered, so the reservation stays
        (_PaidError(_agent_runs() * 11), False),
    ],
    ids=["with_runs", "without_runs", "empty_runs", "bad_runs", "too_many_runs"],
)
async def test_a_raise_meters_the_records_it_carries(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch, raised: Exception, stored: bool
) -> None:
    """Forward-compatible metering: an exception's `agent_runs` are stored like an answer's and
    replace the reservation as the spend; with none, the reservation stays (`INTERNAL_ERROR`
    either way)."""
    monkeypatch.undo()  # the real `_propose`
    kept: list[Any] = []

    async def raising(*_a: Any, **_k: Any) -> Any:
        raise raised

    async def store(_ctx: Any, _loaded: Any, records: list[Any]) -> Decimal:
        kept.extend(records)
        return sum((r.cost_usd for r in records), Decimal("0"))

    monkeypatch.setattr(fix_seam, "call_propose_fix", raising)
    monkeypatch.setattr(job, "_store_records", store)
    with pytest.raises(JobFailed) as caught:
        await job._propose(_ctx(), _loaded(False), object(), CREDS)  # type: ignore[arg-type]
    assert caught.value.report.error_code == ErrorCode.INTERNAL_ERROR
    assert caught.value.zero_reservation is stored
    want = list(getattr(raised, "agent_runs", [])) if stored else []
    assert [r.model_dump() for r in kept] == [r.model_dump() for r in want]


async def test_a_raise_whose_records_cannot_be_stored_keeps_the_reservation(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()

    async def raising(*_a: Any, **_k: Any) -> Any:
        raise _PaidError(_agent_runs())

    async def broken(*_a: Any) -> Decimal:
        raise RuntimeError("database down")

    monkeypatch.setattr(fix_seam, "call_propose_fix", raising)
    monkeypatch.setattr(job, "_store_records", broken)
    with pytest.raises(JobFailed) as caught:
        await job._propose(_ctx(), _loaded(False), object(), CREDS)  # type: ignore[arg-type]
    assert caught.value.report.error_code == ErrorCode.INTERNAL_ERROR
    assert caught.value.zero_reservation is False


async def test_a_deferred_pass_hands_over_instead_of_drafting(harness: dict[str, Any]) -> None:
    harness["loaded"] = _loaded(True)
    outcome: Any = await job.run_health_fix(_ctx())
    assert outcome.result["status"] == "generating" and outcome.result["listing_version_id"] is None
    assert outcome.persist is not None and harness["recorded"] == []


# ---- a rollback: the same job and checks, with no proposal and no second round ----


@pytest.fixture
def rollback(harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`harness` for a rollback; `state["last"]`: the outcome of its last check."""

    def checks(earlier: Any, current: Any, _after: Any, paths: Any, targets: Any, **_k: Any) -> Any:
        assert earlier is harness["earlier"] and current is harness["loaded"].report
        assert (tuple(paths), tuple(targets)) == (("content.title",), ("content.title",))
        why = "s02:bullets_thin: a new medium issue."
        ok = harness.get("last", "passed") == "passed"
        last = fc.passed("regression") if ok else fc.failed("regression", [why])
        return [fc.passed("rescore"), last]

    body = {"field_path": "content.title", "after": "the earlier title"}
    change = types.SimpleNamespace(field_path="content.title", model_dump=lambda **_k: body)
    harness["earlier"] = object()
    harness["loaded"] = _loaded(True)
    harness["loaded"].undone = types.SimpleNamespace(
        changes=(change,), report=harness["earlier"], drafted=None
    )
    monkeypatch.setattr(fc, "rollback_checks", checks)
    return harness


def _rollback_ctx() -> JobContext:
    return _ctx(issue_keys=[], rollback_of=str(uuid.uuid4()))


async def test_a_rollback_is_checked_once_and_writes_no_text(rollback: dict[str, Any]) -> None:
    outcome: Any = await job.run_health_fix(_rollback_ctx())
    assert rollback["proposals"] == 0 and len(rollback["market_args"]) == 1
    # handed to its apply job, which drafts a version a person approves
    assert outcome.result["listing_version_id"] is None and outcome.persist is not None
    assert rollback["recorded"] == []


@pytest.mark.parametrize("failing", ["det", "last"])
async def test_a_rollback_that_fails_a_check_is_dropped_after_one_round(
    rollback: dict[str, Any], failing: str
) -> None:
    rollback[failing] = ["failed"]
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_rollback_ctx())
    assert rollback["proposals"] == rollback["extended"] == 0
    assert [n for n, _r in rollback["recorded"]] == [1]
    assert caught.value.report.error_code == ErrorCode.GENERATION_FAILED
    [message] = [e.message for e in caught.value.report.errors]
    assert message.startswith(f"{fc.UNSAFE_ROLLBACK}: ")


def _scored(**scores: int | None) -> Any:
    checks = [
        types.SimpleNamespace(
            id=k, score=v, result="no_data" if v is None else "score", evidence=[]
        )
        for k, v in scores.items()
    ]
    return types.SimpleNamespace(
        dimensions=[types.SimpleNamespace(checks=checks)],
        issues=[],
        hard_gates=[],
        content_quality=types.SimpleNamespace(score=None),
        model_dump=lambda **_k: {},
    )


@pytest.mark.parametrize("drafted", [None, 100])
async def test_a_rollback_of_a_live_fix_is_not_stopped_by_what_no_draft_carries(
    harness: dict[str, Any], monkeypatch: pytest.MonkeyPatch, drafted: int | None
) -> None:
    """The real `rollback_checks` on the job's own inputs: A06 scores on the live scans and is
    `no_data` on the re-score. The undone fix's draft tells the two causes apart."""
    live = _scored(T03=90, A06=100)
    change = types.SimpleNamespace(field_path="content.title", model_dump=lambda **_k: {})
    loaded = harness["loaded"] = _loaded(True)
    loaded.report = live
    loaded.defs.checks = [
        types.SimpleNamespace(check_id=c, check_type="code", required_inputs=[])
        for c in ("T03", "A06")
    ]
    loaded.undone = types.SimpleNamespace(
        changes=(change,), report=live, drafted=_scored(T03=90, A06=drafted)
    )

    async def rescore(*_a: Any) -> Any:
        return types.SimpleNamespace(
            report=_scored(T03=90, A06=None),
            cost=Decimal("0.02"),
            target=types.SimpleNamespace(scan_id=uuid.uuid4()),
            digest=b"d" * 32,
        )

    monkeypatch.setattr(job, "_rescore", rescore)
    if drafted is None:
        outcome: Any = await job.run_health_fix(_rollback_ctx())
        assert outcome.persist is not None and harness["recorded"] == []
        return
    with pytest.raises(JobFailed):
        await job.run_health_fix(_rollback_ctx())
    [(_number, rnd)] = harness["recorded"]
    assert fc.failure_reasons(rnd.validation) == ["A06 could not be measured on the earlier text."]


async def test_a_rollback_loads_the_drafted_report_of_the_fix_it_takes_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = json.loads((FIXTURES / "HealthReport.json").read_text("utf-8"))
    listing = types.SimpleNamespace(id=uuid.uuid4())
    undone = types.SimpleNamespace(
        id=uuid.uuid4(),
        listing_id=listing.id,
        before_scan_id=uuid.uuid4(),
        after_scan_id=uuid.uuid4(),
    )
    scans = {
        undone.before_scan_id: {**raw, "engine_version": "before"},
        undone.after_scan_id: {**raw, "engine_version": "after"},
    }

    async def scan(scan_id: uuid.UUID) -> Any:
        return types.SimpleNamespace(status="succeeded", report=scans[scan_id])

    async def found(*_a: Any) -> Any:
        return undone

    async def text(*_a: Any) -> Any:
        return ()

    monkeypatch.setattr(job, "undone_fix", found)
    monkeypatch.setattr(job, "earlier_text", text)
    uow: Any = types.SimpleNamespace(health_scans=types.SimpleNamespace(get=scan))
    ctx = _ctx(issue_keys=[], rollback_of=str(undone.id))
    payload = HealthFixPayload.model_validate(ctx.payload)
    base: Any = object()
    got = await job._undone(ctx, uow, payload, listing, base)
    assert got is not None and got.drafted is not None
    assert (got.report.engine_version, got.drafted.engine_version) == ("before", "after")
    undone.after_scan_id = None  # no such report: every check must be scored again
    got = await job._undone(ctx, uow, payload, listing, base)
    assert got is not None and got.drafted is None


# ---- the deferred hand-over's persist, on a fake unit of work ----


class _Fake:
    def __init__(self, listing: Any, request: Any, fix: Any, latest: uuid.UUID) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.moves: list[dict[str, Any]] = []
        self.fix_moves: list[str] = []
        self.enqueued: list[Any] = []
        outer = self

        async def get_for_update(_id: Any) -> Any:
            return listing

        async def latest_generate_job_id(_id: Any) -> Any:
            return latest

        async def move(_listing: Any, **kw: Any) -> Any:
            outer.moves.append(kw)
            return _listing

        async def request_of(_id: Any) -> Any:
            return request

        async def add_event(_fix: Any, _listing: Any, kind: str, **kw: Any) -> Any:
            outer.events.append((kind, kw))
            return types.SimpleNamespace(id=kw.get("id"))

        async def get(_id: Any) -> Any:
            return fix

        async def fix_move(_id: Any, *, from_states: Any, to: str, at: Any) -> bool:
            outer.fix_moves.append(to)
            return True

        async def enqueue(spec: Any) -> Any:
            outer.enqueued.append(spec)
            return types.SimpleNamespace(created=True, job=types.SimpleNamespace(id=uuid.uuid4()))

        self.listings = types.SimpleNamespace(
            get_for_update=get_for_update, latest_generate_job_id=latest_generate_job_id, move=move
        )
        self.fix_events = types.SimpleNamespace(request_of=request_of, add_event=add_event)
        self.optimization_versions = types.SimpleNamespace(get=get, move=fix_move)
        self.job_runs = types.SimpleNamespace(enqueue=enqueue)


def _passing_round() -> Any:
    validation = fc.validation_of(
        [
            fc.passed("deterministic"),
            fc.passed("marketplace"),
            fc.passed("rescore"),
            fc.passed("regression"),
        ]
    )
    score: Any = types.SimpleNamespace(
        report=types.SimpleNamespace(model_dump=lambda **_k: {"overall": "good"}),
        target=types.SimpleNamespace(scan_id=uuid.uuid4()),
        digest=b"\x01" * 32,
        pack_version=2,
    )
    return job._Round(validation, uuid.uuid4(), Decimal("0.03"), score=score)


def _request(listing: Any) -> Any:
    return types.SimpleNamespace(
        prior_status=listing.status,
        prior_status_reason=listing.status_reason,
        prior_approved_version_id=listing.approved_version_id,
    )


async def _hand_over(listing_now: Any, *, latest_is_job: bool = True) -> tuple[_Fake, Any]:
    ctx = _ctx()
    listing = _listing("published")
    loaded = _loaded(True, listing)
    payload = HealthFixPayload.model_validate(ctx.payload)
    fix = types.SimpleNamespace(state="proposed", after_version_id=None)
    latest = ctx.job_run_id if latest_is_job else uuid.uuid4()
    fake = _Fake(listing_now(listing), _request(listing), fix, latest)
    outcome: Any = job._hand_over(ctx, loaded, payload, _passing_round(), 2)
    await outcome.persist(fake)
    # while the check job is `running`, `ux_job_runs_live` refuses a second generate job on the
    # listing and the `auto_fix` move needs that job queued: both wait for `after`, which the
    # wrapper runs after the terminal write, in the same transaction
    assert fake.enqueued == [] and fake.moves == []
    await outcome.after(fake)
    return fake, outcome


async def test_an_unchanged_listing_moves_only_after_the_pass() -> None:
    fake, outcome = await _hand_over(lambda listing: listing)
    [(kind, event)] = fake.events
    assert kind == "validation" and event["passed"] is True and event["version_id"] is None
    assert event["round"] == 2 and event["cost_usd"] == Decimal("0.03")
    [spec] = fake.enqueued
    assert spec.payload["checked_event_id"] == str(event["id"])
    assert spec.payload["mode"] == "health_fix" and spec.payload["after_digest"] == "01" * 32
    assert spec.payload["after_pack_version"] == 2  # the after-scan stores the request's
    [move] = fake.moves
    assert move["to"] == "generating" and move["event"] == "auto_fix"
    assert move["clear_approval"] is True and fake.fix_moves == []
    assert "apply_job_id" not in outcome.result  # the row is final before the job exists


@pytest.mark.parametrize(
    "change",
    [
        {"status": "needs_review"},
        {"status_reason": "human_task_open"},
        {"approved_version_id": uuid.uuid4()},
        {"current_version_id": uuid.uuid4()},
        {"paused_at": "now"},
    ],
)
async def test_a_listing_changed_under_the_check_is_left_alone(change: dict[str, Any]) -> None:
    def moved(listing: Any) -> Any:
        return types.SimpleNamespace(**{**vars(listing), **change})

    fake, outcome = await _hand_over(moved)
    assert fake.moves == [] and fake.enqueued == []
    assert fake.fix_moves == ["rejected"] and outcome.result["discarded"] is True
    # the history keeps the verdict, then why Kuinn dropped the fix (no reviewer did)
    [(kind, event), (why, said)] = fake.events
    assert kind == "validation" and event["passed"] is True
    assert why == "feedback" and said["reason_code"] == "superseded"


async def test_a_newer_generation_takes_the_listing_and_the_fix_is_dropped() -> None:
    fake, _outcome = await _hand_over(lambda listing: listing, latest_is_job=False)
    assert fake.moves == [] and fake.enqueued == [] and fake.fix_moves == ["rejected"]
    assert [kind for kind, _event in fake.events] == ["validation", "feedback"]


def test_drifted_reads_every_recorded_field() -> None:
    listing = _listing("approved")
    assert not job.drifted(listing, _request(listing))
    assert job.drifted(
        types.SimpleNamespace(**{**vars(listing), "archived_at": 1}), _request(listing)
    )
    blocked = _listing("blocked")
    assert job.drifted(blocked, _request(blocked))  # not a deferred status


async def test_the_apply_job_refuses_an_event_that_did_not_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _ctx(
        checked_event_id=str(uuid.uuid4()),
        version_id=str(uuid.uuid4()),
        after_scan_id=str(uuid.uuid4()),
        after_digest="ab" * 32,
    )
    payload = HealthFixPayload.model_validate(ctx.payload)
    event = types.SimpleNamespace(
        kind="validation", passed=False, fix_id=payload.fix_id, version_id=None, round=1
    )

    async def load(*_a: Any) -> Any:
        return _loaded(False)

    class _Uow:
        fix_events = types.SimpleNamespace(get_by_id=None)

        async def __aenter__(self) -> Any:
            async def get_by_id(_id: Any) -> Any:
                return event

            return types.SimpleNamespace(fix_events=types.SimpleNamespace(get_by_id=get_by_id))

        async def __aexit__(self, *_a: Any) -> None:
            return None

    monkeypatch.setattr(job, "v2_feature_on", lambda *_a: True)
    monkeypatch.setattr(job, "_load", load)
    monkeypatch.setattr(job, "tenant_uow", lambda _t: _Uow())
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(ctx)
    assert caught.value.report.errors[0].message == job.CHANGED


async def test_a_failed_marketplace_check_is_a_failed_round(harness: dict[str, Any]) -> None:
    harness["market"] = fc.failed("marketplace", ["product_type: Unknown."])
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx())
    assert harness["proposals"] == 3 and len(harness["recorded"]) == 3
    checks = harness["recorded"][0][1].validation.checks
    assert [c.outcome for c in checks] == ["passed", "failed", "not_run", "not_run"]
    assert checks[1].reasons == ["product_type: Unknown."]  # stored as it came
    assert caught.value.report.errors[0].message == (
        "Kuinn couldn't fix this safely: The new text did not pass the marketplace check."
    )


async def test_the_marketplace_check_compares_with_the_fixs_base(harness: dict[str, Any]) -> None:
    """The base goes in as given, so a D23 base (the published version under a rejected fix's
    current one) is never swapped for the listing's current version."""
    harness["market"] = fc.failed("marketplace", ["product_type: Unknown."])
    with pytest.raises(JobFailed):
        await job.run_health_fix(_ctx())
    loaded = harness["loaded"]
    _tenant, _listing, version, base = harness["market_args"][0]
    assert base.id == loaded.base_version_id and base.version == loaded.base.version == 1
    assert base.category_template_id == version.category_template_id == loaded.rules.template_id
    assert base.content == {} and version.version == 2


async def test_a_marketplace_check_that_could_not_run_ends_the_rounds(
    harness: dict[str, Any],
) -> None:
    """An outage is no verdict on the version: no second paid proposal, the fix fails closed."""
    harness["market"] = fc.failed("marketplace", [fix_market.COULD_NOT_RUN])
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx())
    assert harness["proposals"] == 1 and len(harness["recorded"]) == 1
    assert caught.value.report.errors[0].message == job.UNSCORED


def test_a_round_request_id_stays_within_the_contracts_length() -> None:
    assert job.round_request_id("r" * 128, 1) == "r" * 128
    assert len(job.round_request_id("r" * 128, 3)) <= 128
