"""v2-0 T6 (AC5; M1-02): the stub `evaluate_listing`.

It answers the golden `HealthReport.json` for the golden `EvaluateRequest.json`, echoes every
backend-owned finding it is sent (so a stub scan never contradicts the backend), applies the
stale-data rule from the data, labels its evidence honestly, and follows the title markers.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import mkos_pipeline
import pytest
from mkos_pipeline import health as stub
from mkos_schemas.health import (
    BACKEND_OWNED_CHECKS,
    JUDGE_SOURCE_TYPES,
    CheckResult,
    EvaluateRequest,
    HealthReport,
)
from mkos_schemas.jobs import ModelCredentials
from mkos_schemas.pipeline import EvaluateListingFn

SCHEMA_FIXTURES = Path(__file__).resolve().parents[2] / "schemas" / "fixtures"
STUB_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "mkos_pipeline"
    / "fixtures"
    / "health_report.json"
)
SNAPSHOT_ID = "5e6f7a8b-9c0d-4e1f-8a2b-3c4d5e6f7a8b"
FETCHED_AT = "2026-12-01T08:00:00Z"


def _creds() -> ModelCredentials:
    raw = json.loads((SCHEMA_FIXTURES / "ModelCredentials.json").read_text(encoding="utf-8"))
    return ModelCredentials.model_validate(raw)


def _raw_request() -> dict[str, Any]:
    raw: dict[str, Any] = json.loads(
        (SCHEMA_FIXTURES / "EvaluateRequest.json").read_text(encoding="utf-8")
    )
    return raw


def _fixture(name: str) -> HealthReport:
    raw = json.loads((SCHEMA_FIXTURES / name).read_text(encoding="utf-8"))
    return HealthReport.model_validate(raw)


def _run(raw: dict[str, Any]) -> HealthReport:
    request = EvaluateRequest.model_validate(raw)
    return asyncio.run(stub.evaluate_listing(request, _creds()))


def _checks(report: HealthReport) -> dict[str, CheckResult]:
    return {check.id: check for dim in report.dimensions for check in dim.checks}


def _titled(marker: str) -> dict[str, Any]:
    raw = _raw_request()
    raw["listing"]["title"] = f"{raw['listing']['title']} {marker}"
    return raw


def _snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    """The same listing as a live marketplace snapshot read at FETCHED_AT."""
    raw["listing"]["source"] = "live_snapshot"
    raw["ref"].update(
        source="live_snapshot",
        snapshot_id=SNAPSHOT_ID,
        listing_version_id=None,
        fetched_at=FETCHED_AT,
    )
    return raw


def _finding(check_id: str, score: int, status: str, fetched_at: str | None) -> dict[str, Any]:
    source_type = "marketplace_observed" if fetched_at else "kuinn_draft"
    return {
        "check_id": check_id,
        "result": "score",
        "score": score,
        "status": status,
        "evidence": [
            {
                "text": f"{check_id} as the backend computed it",
                "source_type": source_type,
                "fetched_at": fetched_at,
                "field_path": None,
                "finding_key": None,
                "penalised": True,
            }
        ],
        "error_code": None,
        "fetched_at": fetched_at,
    }


def _replace_finding(raw: dict[str, Any], finding: dict[str, Any]) -> None:
    raw["deterministic_findings"] = [
        f for f in raw["deterministic_findings"] if f["check_id"] != finding["check_id"]
    ] + [finding]


def test_fixture_request_gives_the_fixture_report() -> None:
    report = _run(_raw_request())
    assert report.keywords is not None  # the golden report has no keyword part
    assert report.model_copy(update={"keywords": None}) == _fixture("HealthReport.json")


def test_keyword_part_comes_from_the_product_and_the_sent_facts() -> None:
    raw = _raw_request()
    raw["listing"]["backend_terms"] = ["Kurta online"]
    part = _run(raw).keywords
    assert part is not None
    assert [c.kind for c in part.clusters] == ["primary", "wrong_intent"]
    online, daily = part.clusters[0].terms
    assert (online.term, online.relevance, online.covered) == ("kurta online", "high", True)
    assert (daily.term, daily.relevance, daily.covered) == ("kurta for daily wear", "medium", False)
    assert part.clusters[1].terms[0].relevance == "wrong"
    assert part.coverage[0].covered_in == ["backend"]

    raw["listing"]["facts"] = {"fabric": "Pure Linen", "fit_type": "Straight", "mrp": 999}
    told = _run(raw).keywords
    assert told is not None
    assert {c.kind: [(t.term, t.source) for t in c.terms] for c in told.clusters[1:3]} == {
        "material": [("pure linen kurta", "facts")],
        "fit": [("straight kurta", "facts")],
    }
    terms = [t for c in told.clusters for t in c.terms]
    assert all((t.volume, t.trend, t.provider, t.fetched_at) == (None,) * 4 for t in terms)


def test_no_keyword_part_without_content() -> None:
    assert _run(_titled("[no-data]")).keywords is None


def test_the_category_pack_version_is_named_and_changes_no_score() -> None:
    raw = _raw_request()
    raw["listing"]["category_pack_version"] = 3
    report, plain = _run(raw), _run(_raw_request())
    assert report.model_versions["category_pack"] == f"{raw['ref']['category']}/v3"
    assert "category_pack" not in plain.model_versions
    assert report.content_quality == plain.content_quality


def test_deterministic() -> None:
    assert _run(_raw_request()).model_dump_json() == _run(_raw_request()).model_dump_json()


def test_stub_fixture_is_a_copy_of_the_contract_fixture() -> None:
    copy = json.loads(STUB_FIXTURE.read_text(encoding="utf-8"))
    golden = json.loads((SCHEMA_FIXTURES / "HealthReport.json").read_text(encoding="utf-8"))
    assert copy == golden


def test_exported_and_matches_the_protocol() -> None:
    assert mkos_pipeline.evaluate_listing is stub.evaluate_listing
    assert "evaluate_listing" in mkos_pipeline.__all__
    entry: EvaluateListingFn = stub.evaluate_listing
    want = inspect.signature(EvaluateListingFn.__call__, eval_str=True)
    got = inspect.signature(entry, eval_str=True)
    assert list(got.parameters) == [p for p in want.parameters if p != "self"]
    assert got.return_annotation is want.return_annotation
    assert inspect.iscoroutinefunction(entry)


def test_keeps_the_last_request() -> None:
    raw = _raw_request()
    _run(raw)
    assert EvaluateRequest.model_validate(raw) == stub.LAST_REQUEST


def test_no_agent_runs_until_the_vocabulary_lands() -> None:
    # PR-C adds the `health`/`evaluate` record together with the AgentName and Trigger members.
    assert _run(_raw_request()).agent_runs == []


def test_marker_no_data_drops_every_judge_check() -> None:
    raw = _titled("[no-data]")
    report = _run(raw)
    judge = {c["check_id"] for c in raw["checks"] if c["check_type"] == "judge"}
    checks = _checks(report)
    assert judge and all(checks[c].result == "no_data" for c in judge)
    assert all(checks[c].result != "no_data" for c in set(checks) - judge)
    assert report.content_quality.coverage < _fixture("HealthReport.json").content_quality.coverage


def test_marker_not_applicable_k06() -> None:
    report = _run(_titled("[n/a]"))
    k06 = _checks(report)["K06"]
    assert k06.result == "not_applicable" and k06.score is None and k06.status is None


def test_marker_hard_gate_fails_t06_only() -> None:
    report = _run(_titled("[hard-gate]"))
    critical = _fixture("HealthReport.critical.json")
    assert report.hard_gates == ["T06"] == critical.hard_gates
    assert report.content_quality.band == report.overall == "critical"
    assert report.content_quality.score == critical.content_quality.score
    assert report.compliance_status.state == "clear"
    assert _checks(report)["T06"].status == "fail"
    assert _checks(report)["C03"] == _checks(_fixture("HealthReport.json"))["C03"]
    gate_issues = [i for i in report.issues if i.severity == "critical"]
    assert [i.check_ids for i in gate_issues] == [["T06"]]


def test_marker_weak_title_adds_one_high_title_issue() -> None:
    """v2-3 T26: `[weak-title]` gives one High `content_quality` issue on the first title judge
    check sent (T01 in the seed, which sends no T02); nothing else changes."""
    plain = _run(_raw_request())
    report = _run(_titled("[weak-title]"))
    added = [i for i in report.issues if i.issue_key.endswith(":weak_title")]
    assert [(i.check_ids, i.severity, i.label) for i in added] == [
        (["T01"], "high", "content_quality")
    ]
    assert report.overall == plain.overall and report.hard_gates == plain.hard_gates
    assert len(report.issues) == len(plain.issues) + 1
    raw = _titled("[weak-title]")
    raw["checks"] = [c for c in raw["checks"] if c["check_id"] != "T01"]
    raw["deterministic_findings"] = [
        f for f in raw["deterministic_findings"] if f["check_id"] != "T01"
    ]
    assert not [i for i in _run(raw).issues if i.issue_key.endswith(":weak_title")]


def test_marker_raise() -> None:
    with pytest.raises(RuntimeError):
        _run(_titled("[raise]"))


def test_sent_c03_fail_is_echoed_as_a_hard_gate() -> None:
    raw = _raw_request()
    _replace_finding(raw, _finding("C03", 0, "fail", None))
    report = _run(raw)
    c03 = _checks(report)["C03"]
    assert (c03.result, c03.score, c03.status) == ("score", 0, "fail")
    assert c03.evidence[0].text == "C03 as the backend computed it"
    assert report.hard_gates == ["C03"] and report.overall == "critical"
    # a C gate blocks compliance and leaves Content Quality alone (DOC:147, 483)
    assert report.compliance_status.state == "blocked"
    assert report.content_quality == _run(_raw_request()).content_quality
    assert [i.check_ids for i in report.issues if i.severity == "critical"] == [["C03"]]


def test_every_sent_backend_finding_is_echoed() -> None:
    raw = _raw_request()
    for check_id, score, status in (("A01", 30, "fail"), ("A03", 90, "pass"), ("C05", 60, "warn")):
        _replace_finding(raw, _finding(check_id, score, status, None))
    report = _run(raw)
    checks = _checks(report)
    request = EvaluateRequest.model_validate(raw)
    for finding in request.deterministic_findings:
        assert finding.check_id in BACKEND_OWNED_CHECKS
        got = checks[finding.check_id]
        assert (got.result, got.score, got.status) == (
            finding.result,
            finding.score,
            finding.status,
        )
        assert got.evidence == finding.evidence
    assert report.hard_gates == ["A01"]
    # the sent A03 now passes, so the fixture's A03 issue is gone
    assert all("A03" not in i.check_ids for i in report.issues)


@pytest.mark.parametrize(("hours", "stale"), [(25, True), (23, False)])
def test_stale_status_data(hours: int, stale: bool) -> None:
    raw = _snapshot(_raw_request())
    request_as_of = EvaluateRequest.model_validate(raw).as_of
    fetched = (request_as_of - timedelta(hours=hours)).isoformat().replace("+00:00", "Z")
    _replace_finding(raw, _finding("C01", 100, "pass", fetched))
    _replace_finding(raw, _finding("C02", 100, "pass", fetched))
    report = _run(raw)
    checks = _checks(report)
    if stale:
        assert checks["C01"].result == "no_data" and checks["C02"].result == "no_data"
        assert report.content_quality.confidence == "medium"
    else:
        assert (checks["C01"].score, checks["C02"].score) == (100, 100)
        assert checks["C01"].evidence[0].fetched_at is not None
        assert report.content_quality.confidence == "high"


def test_stale_c01_fail_is_no_data_never_a_gate() -> None:
    raw = _snapshot(_raw_request())
    _replace_finding(raw, _finding("C01", 0, "fail", "2026-11-28T00:00:00Z"))
    report = _run(raw)
    assert _checks(report)["C01"].result == "no_data"
    assert "C01" not in report.hard_gates


@pytest.mark.parametrize("marker", ["", "[no-data]", "[n/a]", "[hard-gate]"])
def test_judge_evidence_is_never_observed(marker: str) -> None:
    raw = _titled(marker)
    judge = {c["check_id"] for c in raw["checks"] if c["check_type"] == "judge"}
    for check_id, check in _checks(_run(raw)).items():
        if check_id in judge:
            assert check.source == "judge"
            assert {e.source_type for e in check.evidence} <= JUDGE_SOURCE_TYPES


def test_snapshot_code_evidence_is_observed_at_the_ref_time() -> None:
    raw = _snapshot(_raw_request())
    report = _run(raw)
    ref_time = EvaluateRequest.model_validate(raw).ref.fetched_at
    t03 = _checks(report)["T03"]
    assert {e.source_type for e in t03.evidence} == {"marketplace_observed"}
    assert {e.fetched_at for e in t03.evidence} == {ref_time}
    assert report.listing_ref.source == "live_snapshot"


def test_content_free_listing_gives_no_data_judge_checks() -> None:
    raw = _raw_request()
    raw["listing"] = {"source": "kuinn_draft", "marketplace": "amazon"}
    report = _run(raw)
    judge = {c["check_id"] for c in raw["checks"] if c["check_type"] == "judge"}
    assert all(_checks(report)[c].result == "no_data" for c in judge)
    assert report.content_quality.score is not None


def test_unicode_title() -> None:
    raw = _raw_request()
    raw["listing"]["title"] = "कुर्ता सेट महिलाओं के लिए | इंडिगो"
    report = _run(raw)
    assert report.content_quality.band == report.overall == "needs_work"


def test_checks_version_and_ref_are_echoed() -> None:
    raw = _raw_request()
    raw["checks_version"] = 7
    report = _run(raw)
    assert report.checks_version == 7
    assert report.listing_ref == EvaluateRequest.model_validate(raw).ref


def test_check_without_a_template_still_scores() -> None:
    raw = _raw_request()
    raw["checks"].append(
        {**raw["checks"][0], "check_id": "T08", "name": "Readable", "check_type": "code_judge"}
    )
    report = _run(raw)
    t08 = _checks(report)["T08"]
    assert t08.result == "score" and t08.source == "code_judge"


def test_scores_follow_the_tl_formulas() -> None:
    report = _run(_raw_request())
    t = next(d for d in report.dimensions if d.dimension == "T")
    # (85*15 + 40*15 + 100*10 + 100*10) / 50
    assert t.score == Decimal("77.5")


def test_a_title_the_stub_fix_rewrote_clears_its_targeted_issue() -> None:
    """v2-5 fix round 1 (F2/F7): a title ending with the stub `propose_fix` suffix no longer
    carries the golden T03 "missing fit" issue (the one the stub fix targets), so the stub alone
    can verify a fix live. Every other issue, the checks, the score and the band are unchanged."""
    from mkos_pipeline.fix import SUFFIX

    assert stub.FIXED_TITLE_SUFFIX == SUFFIX
    plain = _run(_raw_request())
    raw = _raw_request()
    raw["listing"]["title"] = f"{raw['listing']['title']}{SUFFIX}"
    fixed = _run(raw)
    assert [i.issue_key for i in plain.issues if "T03" in i.check_ids] == ["t03:title_missing_fit"]
    assert [i.issue_key for i in fixed.issues] == [
        i.issue_key for i in plain.issues if "T03" not in i.check_ids
    ]
    assert (fixed.content_quality, fixed.overall, fixed.hard_gates) == (
        plain.content_quality,
        plain.overall,
        plain.hard_gates,
    )
    assert _checks(fixed) == _checks(plain)


def test_the_suffix_only_counts_at_the_end_of_the_title() -> None:
    from mkos_pipeline.fix import SUFFIX

    raw = _raw_request()
    raw["listing"]["title"] = f"{SUFFIX.strip()} {raw['listing']['title']}"
    assert any("T03" in i.check_ids for i in _run(raw).issues)


def test_the_suffix_is_independent_of_the_weak_title_marker() -> None:
    from mkos_pipeline.fix import SUFFIX

    raw = _titled("[weak-title]")
    raw["listing"]["title"] = f"{raw['listing']['title']}{SUFFIX}"
    report = _run(raw)
    assert [i.issue_key for i in report.issues if i.issue_key.endswith(":weak_title")]
    assert not [i for i in report.issues if "T03" in i.check_ids]


def test_long_no_data_evidence_is_cut_to_a_coverage_note() -> None:
    """Evidence text runs to 500 characters; a coverage note holds at most 200."""
    raw = _raw_request()
    finding = _finding("A01", 0, "fail", None)
    finding.update(result="no_data", score=None, status=None)
    finding["evidence"][0]["text"] = "x" * 201
    _replace_finding(raw, finding)
    notes = {n.check: n for n in _run(raw).content_quality.coverage_notes}
    assert notes["A01"].text == "x" * 200
