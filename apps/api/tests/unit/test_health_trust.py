"""v2-3 T9 (AC3): a scan's report is trusted only when it answers what was sent.

The golden request (the seed definitions) gives the golden report, which is trusted; each rule
broken once gives its reason (guard-must-fail each), including the honest-text rules: an echoed
backend check flipped, a failing hard-gate finding left out of `hard_gates`, observed evidence at a
time the backend never sent, and a judge check labelled observed. A C01 finding fetched 25 h
before `as_of` may come back `no_data`; at 23 h it may not."""

from __future__ import annotations

import copy
import json
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.services.listing_health import report_fields as rf
from app.services.listing_health.trust import check_report
from mkos_schemas.health import EvaluateRequest, HealthReport

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"
REQUEST: dict[str, Any] = json.loads(
    (FIXTURES / "EvaluateRequest.json").read_text(encoding="utf-8")
)
REPORT: dict[str, Any] = json.loads((FIXTURES / "HealthReport.json").read_text(encoding="utf-8"))
HARD = frozenset(c["check_id"] for c in REQUEST["checks"] if c["hard_gate"])
RECORD = {
    "id": "00000000-0000-4000-8000-00000000aa01",
    "tenant_id": REQUEST["tenant_id"],
    "request_id": REQUEST["request_id"],
    "agent_name": "health",
    "trigger": "evaluate",
    "status": "completed",
    "started_at": "2026-12-01T00:00:00Z",
    "created_at": "2026-12-01T00:00:01Z",
}


def req(data: dict[str, Any] | None = None) -> EvaluateRequest:
    return EvaluateRequest.model_validate(data or REQUEST)


def rep(data: dict[str, Any]) -> HealthReport:
    return HealthReport.model_validate(data)


def check(report: Any, request: EvaluateRequest | None = None) -> HealthReport | str:
    return check_report(report, request or req(), defs_hard_gates=HARD)


def mutated() -> dict[str, Any]:
    data: dict[str, Any] = copy.deepcopy(REPORT)
    return data


def gate(data: dict[str, Any], gates: list[str]) -> None:
    """Name `gates` with the bands the v1.1 Critical rule needs (C: blocked; T S A K: critical)."""
    data["hard_gates"] = gates
    if any(g[0] != "C" for g in gates):
        data["content_quality"]["band"] = "critical"
    if any(g[0] == "C" for g in gates):
        data["compliance_status"]["state"] = "blocked"
    data["overall"] = "critical" if gates else data["content_quality"]["band"]


def result_of(data: dict[str, Any], check_id: str) -> dict[str, Any]:
    for dim in data["dimensions"]:
        for one in dim["checks"]:
            if one["id"] == check_id:
                found: dict[str, Any] = one
                return found
    raise KeyError(check_id)


def with_finding(check_id: str, **finding: Any) -> dict[str, Any]:
    data: dict[str, Any] = copy.deepcopy(REQUEST)
    kept = [f for f in data["deterministic_findings"] if f["check_id"] != check_id]
    data["deterministic_findings"] = [*kept, {"check_id": check_id, **finding}]
    return data


def test_golden_report_is_trusted() -> None:
    got = check(rep(REPORT))
    assert isinstance(got, HealthReport)
    assert got == rep(REPORT)


def test_report_fields_read_the_fixture() -> None:
    report = rep(REPORT)
    assert rf.checks_version(report) == REQUEST["checks_version"]
    assert set(rf.check_results(report)) <= {c["check_id"] for c in REQUEST["checks"]}
    assert "agent_runs" not in rf.stored_report(report)
    columns = rf.summary_columns(report)
    assert columns["band"] == report.overall
    assert columns["score"] == report.content_quality.score


def test_not_a_model_is_schema() -> None:
    assert check({"score": 1}) == "schema"
    assert check(object()) == "schema"


def test_ref_mismatch() -> None:
    data = mutated()
    data["listing_ref"]["listing_id"] = str(uuid.uuid4())
    assert check(rep(data)) == "ref"


def test_checks_version_mismatch() -> None:
    data = mutated()
    data["checks_version"] = REQUEST["checks_version"] + 1
    assert check(rep(data)) == "version"


def test_unknown_check_in_results() -> None:
    request = copy.deepcopy(REQUEST)
    request["checks"] = [c for c in request["checks"] if c["check_id"] != "K06"]
    assert check(rep(REPORT), req(request)) == "unknown_check"


def test_more_than_50_issues() -> None:
    data = mutated()
    base = data["issues"][0]
    data["issues"] = [{**base, "issue_key": f"k{n}"} for n in range(51)]
    assert check(rep(data)) == "issues"


def test_issue_naming_a_check_not_sent() -> None:
    request = copy.deepcopy(REQUEST)
    data = mutated()
    data["issues"][0]["check_ids"] = ["T02"]
    assert check(rep(data), req(request)) == "issue_check"


def test_issue_with_empty_check_ids() -> None:
    report = rep(REPORT)
    issue = report.issues[0].model_copy(update={"check_ids": []})
    broken = report.model_copy(update={"issues": [issue]})
    assert check(broken) == "schema"  # re-validation refuses it first; the rule backs it up


def test_duplicate_issue_key_refused() -> None:
    data = mutated()
    data["issues"].append(copy.deepcopy(data["issues"][0]))
    with pytest.raises(ValueError, match="issue_key"):
        rep(data)
    report = rep(REPORT)
    broken = report.model_copy(update={"issues": [report.issues[0], report.issues[0]]})
    assert check(broken) == "schema"


def test_hard_gate_not_in_defs() -> None:
    data = mutated()
    result_of(data, "T07").update(score=10, status="fail")
    gate(data, ["T07"])
    assert check(rep(data)) == "hard_gate"


def test_hard_gate_not_failing_is_schema() -> None:
    data = mutated()
    gate(data, ["C03"])
    with pytest.raises(ValueError):
        rep(data)


def test_too_many_records_is_schema() -> None:
    report = rep(REPORT)
    records = [{**RECORD, "id": str(uuid.uuid4())} for _ in range(13)]
    broken = report.model_copy(update={"agent_runs": records})
    assert check(broken) == "schema"


def test_record_of_another_agent() -> None:
    data = mutated()
    data["agent_runs"] = [{**RECORD, "agent_name": "content"}]
    assert check(rep(data)) == "agent"
    data["agent_runs"] = [RECORD]
    assert isinstance(check(rep(data)), HealthReport)


# ---- honest model text ----


def test_flipped_backend_check_is_untrusted() -> None:
    request = with_finding(
        "C03",
        result="score",
        score=0,
        status="fail",
        evidence=[{"text": "Title too long", "source_type": "kuinn_draft"}],
        error_code="FIELD_TOO_LONG",
    )
    data = mutated()  # the golden report has C03 pass: the model "fixed" a rules failure
    data["hard_gates"] = []
    assert check(rep(data), req(request)) == "echo"


def test_failing_hard_gate_finding_missing_from_gates() -> None:
    request = with_finding("C03", result="score", score=0, status="fail")
    data = mutated()
    result_of(data, "C03").update(score=0, status="fail")
    data["hard_gates"] = []
    assert check(rep(data), req(request)) == "hard_gate_missing"
    gate(data, ["C03"])
    assert isinstance(check(rep(data), req(request)), HealthReport)


def _observed(data: dict[str, Any], check_id: str, at: datetime) -> None:
    result_of(data, check_id)["evidence"] = [
        {"text": "seen", "source_type": "marketplace_observed", "fetched_at": at.isoformat()}
    ]


def test_observed_evidence_at_a_time_never_sent() -> None:
    data = mutated()
    _observed(data, "T03", datetime(2026, 11, 1, tzinfo=UTC))
    assert check(rep(data)) == "observed"


def test_observed_evidence_after_as_of() -> None:
    as_of = datetime.fromisoformat(REQUEST["as_of"].replace("Z", "+00:00"))
    later = as_of + timedelta(hours=1)
    request = copy.deepcopy(REQUEST)
    request["ref"]["fetched_at"] = later.isoformat()
    data = mutated()
    data["listing_ref"]["fetched_at"] = later.isoformat()
    _observed(data, "T03", later)
    assert check(rep(data), req(request)) == "observed"


def test_observed_evidence_at_the_ref_time_is_fine() -> None:
    as_of = datetime.fromisoformat(REQUEST["as_of"].replace("Z", "+00:00"))
    seen = as_of - timedelta(hours=2)
    request = copy.deepcopy(REQUEST)
    request["ref"]["fetched_at"] = seen.isoformat()
    data = mutated()
    data["listing_ref"]["fetched_at"] = seen.isoformat()
    _observed(data, "T03", seen)
    assert isinstance(check(rep(data), req(request)), HealthReport)


def test_judge_check_labelled_observed() -> None:
    report = rep(REPORT)
    results = rf.check_results(report)
    judge = next(cid for cid, r in results.items() if r.source == "judge")
    data = mutated()
    _observed(data, judge, datetime(2026, 11, 1, tzinfo=UTC))
    # the contract refuses it at re-validation; the rule restates it
    with pytest.raises(ValueError):
        rep(data)


@pytest.mark.parametrize(("hours", "trusted"), [(25, True), (23, False)])
def test_stale_c01_may_be_no_data(hours: int, trusted: bool) -> None:
    as_of = datetime.fromisoformat(REQUEST["as_of"].replace("Z", "+00:00"))
    fetched = as_of - timedelta(hours=hours)
    request = with_finding(
        "C01", result="score", score=100, status="pass", fetched_at=fetched.isoformat()
    )
    data = mutated()
    result_of(data, "C01").update(
        result="no_data",
        score=None,
        status=None,
        evidence=[{"text": "stale", "source_type": "unavailable"}],
    )
    got = check(rep(data), req(request))
    assert isinstance(got, HealthReport) is trusted
    if not trusted:
        assert got == "echo"


def _stale_failing_c01(hours: int) -> dict[str, Any]:
    """A failing C01 (a hard gate) fetched `hours` before `as_of`."""
    as_of = datetime.fromisoformat(REQUEST["as_of"].replace("Z", "+00:00"))
    fetched = as_of - timedelta(hours=hours)
    return with_finding(
        "C01", result="score", score=0, status="fail", fetched_at=fetched.isoformat()
    )


def test_stale_failing_gate_never_gates() -> None:
    """DOC 2.4 rule 2: a failing C01 older than 24 h that the engine gives `no_data` is trusted
    with no hard gate (stale data never gates)."""
    data = mutated()
    result_of(data, "C01").update(
        result="no_data",
        score=None,
        status=None,
        evidence=[{"text": "stale", "source_type": "unavailable"}],
    )
    data["hard_gates"] = []
    assert isinstance(check(rep(data), req(_stale_failing_c01(25))), HealthReport)


def test_stale_failing_gate_echoed_as_fail_still_gates() -> None:
    """Stale but echoed as `fail`: the exception covers only `no_data`, so the gate is due."""
    request = req(_stale_failing_c01(25))
    data = mutated()
    result_of(data, "C01").update(result="score", score=0, status="fail")
    data["hard_gates"] = []
    assert check(rep(data), request) == "hard_gate_missing"
    gate(data, ["C01"])
    assert isinstance(check(rep(data), request), HealthReport)


def test_fresh_failing_gate_must_be_listed() -> None:
    """23 h old is not stale: the failing C01 echoed with no gate is `hard_gate_missing`."""
    request = req(_stale_failing_c01(23))
    data = mutated()
    result_of(data, "C01").update(result="score", score=0, status="fail")
    data["hard_gates"] = []
    assert check(rep(data), request) == "hard_gate_missing"


def test_fresh_failing_gate_given_no_data_is_echo() -> None:
    """23 h old and given `no_data`: the model overruled a fresh fail (`echo` runs first)."""
    data = mutated()
    result_of(data, "C01").update(
        result="no_data",
        score=None,
        status=None,
        evidence=[{"text": "stale", "source_type": "unavailable"}],
    )
    data["hard_gates"] = []
    assert check(rep(data), req(_stale_failing_c01(23))) == "echo"


def test_nan_score_in_json_is_schema() -> None:
    report = rep(REPORT)
    quality = report.content_quality.model_copy(update={"score": float("nan")})
    broken = report.model_copy(update={"content_quality": quality})
    assert check(broken) == "schema"


def test_unknown_severity_is_schema() -> None:
    report = rep(REPORT)
    issue = report.issues[0].model_copy(update={"severity": "urgent"})
    assert check(report.model_copy(update={"issues": [issue]})) == "schema"
