"""The v1.1 contract rules (founder review 5 Dec; DOC = WEEK1-TECHLEAD-PLAN-v1.1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from mkos_schemas.health import (
    CheckDef,
    EvaluateRequest,
    FixValidation,
    HealthReport,
    band_for_score,
    overall_band,
)
from mkos_schemas.marketplace_config import CategoryPack, MarketplaceCapabilities, NormalisedError
from pydantic import ValidationError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _load(name: str) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return raw


def _check(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    return next(c for d in report["dimensions"] for c in d["checks"] if c["id"] == check_id)


def _refused(model: Any, raw: dict[str, Any], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        model.model_validate(raw)


@pytest.mark.parametrize(
    ("score", "band"), [(None, "at_risk"), (59.9, "at_risk"), (60, "needs_work"), (80, "healthy")]
)
def test_band_for_score_follows_doc_154(score: Any, band: str) -> None:
    from decimal import Decimal

    assert band_for_score(None if score is None else Decimal(str(score))) == band


@pytest.mark.parametrize(
    ("band", "state", "overall"),
    [
        ("healthy", "clear", "healthy"),
        ("healthy", "issues", "needs_work"),
        ("at_risk", "issues", "at_risk"),
        ("needs_work", "blocked", "critical"),
        ("critical", "clear", "critical"),
        # owner, 10 Dec: unknown compliance leaves the content band as it is
        ("healthy", "unknown", "healthy"),
        ("at_risk", "unknown", "at_risk"),
        ("critical", "unknown", "critical"),
    ],
)
def test_overall_is_the_worse_of_band_and_state(band: Any, state: Any, overall: str) -> None:
    assert overall_band(band, state) == overall


def test_golden_report_keeps_compliance_out_of_content_quality() -> None:
    report = HealthReport.model_validate(_load("HealthReport"))
    assert report.compliance_status.checks == ["C01", "C02", "C03", "C04", "C05"]
    assert report.content_quality.band == report.overall == "needs_work"
    assert report.compliance_status.state == "clear"


def test_overall_must_be_the_worse_of_the_two() -> None:
    raw = _load("HealthReport")
    raw["overall"] = "healthy"
    _refused(HealthReport, raw, "overall is the worse")


def _no_compliance_data(raw: dict[str, Any]) -> dict[str, Any]:
    """The golden report with no C check scored: every C check `no_data`, compliance unknown."""
    for dim in raw["dimensions"]:
        if dim["dimension"] == "C":
            for check in dim["checks"]:
                check.update(result="no_data", score=None, status=None)
            dim["score"] = None
    raw["compliance_status"].update(score=None, state="unknown")
    return raw


def test_unknown_compliance_has_no_score_and_keeps_the_content_band() -> None:
    raw = _no_compliance_data(_load("HealthReport"))
    report = HealthReport.model_validate(raw)
    assert report.compliance_status.state == "unknown"
    assert report.overall == report.content_quality.band == "needs_work"


def test_unknown_compliance_with_a_score_is_refused() -> None:
    raw = _load("HealthReport")
    raw["compliance_status"]["state"] = "unknown"
    _refused(HealthReport, raw, "unknown only when no C check is scored")


def test_unknown_compliance_with_a_c_issue_is_refused() -> None:
    raw = _no_compliance_data(_load("HealthReport"))
    raw["issues"][0]["check_ids"].append("C04")
    _refused(HealthReport, raw, "compliance is unknown but an issue names a C check")


def _healthy_content(raw: dict[str, Any]) -> dict[str, Any]:
    """The golden report with a Healthy Content Quality score (thin coverage is the engine's call)."""
    raw["content_quality"].update(score="85.0", band="healthy")
    raw["overall"] = "healthy"
    return raw


def _no_content_score(raw: dict[str, Any]) -> dict[str, Any]:
    """The golden report with no T S A K check scored, so Content Quality has no score."""
    for dim in raw["dimensions"]:
        if dim["dimension"] != "C":
            for check in dim["checks"]:
                check.update(result="no_data", score=None, status=None)
            dim["score"] = None
    raw["content_quality"].update(score=None, band="at_risk", coverage="0.0", confidence="low")
    raw["issues"] = []
    return raw


@pytest.mark.parametrize(
    ("case", "state"),
    [
        ("would_be_healthy", "clear"),  # coverage under the engine's threshold
        ("would_be_healthy", "unknown"),
        ("no_content_score", "clear"),
        ("no_content_score", "issues"),  # a measured C state still shows on compliance_status
        ("no_content_score", "unknown"),
    ],
)
def test_insufficient_data_overall_is_accepted_without_a_gate(case: str, state: str) -> None:
    raw = _load("HealthReport")
    raw = _healthy_content(raw) if case == "would_be_healthy" else _no_content_score(raw)
    if state == "unknown":
        raw = _no_compliance_data(raw)
    else:
        raw["compliance_status"]["state"] = state
    raw["overall"] = "insufficient_data"
    report = HealthReport.model_validate(raw)
    assert report.overall == "insufficient_data"
    assert report.content_quality.band == ("healthy" if case == "would_be_healthy" else "at_risk")


@pytest.mark.parametrize(
    ("case", "state", "worse"),
    [
        ("measured_needs_work", "clear", "needs_work"),
        ("measured_needs_work", "unknown", "needs_work"),
        ("would_be_healthy", "issues", "needs_work"),
    ],
)
def test_insufficient_data_never_hides_a_measured_problem(
    case: str, state: str, worse: str
) -> None:
    raw = _load("HealthReport")
    if case == "would_be_healthy":
        raw = _healthy_content(raw)
    if state == "unknown":
        raw = _no_compliance_data(raw)
    else:
        raw["compliance_status"]["state"] = state
    raw["overall"] = "insufficient_data"
    _refused(HealthReport, raw, f"insufficient_data but the measured result is {worse}")


def test_insufficient_data_never_hides_a_hard_gate() -> None:
    raw = _load("HealthReport.critical")
    raw["overall"] = "insufficient_data"
    _refused(HealthReport, raw, "insufficient_data only when no hard gate fails")


def test_content_band_is_never_insufficient_data() -> None:
    raw = _load("HealthReport")
    raw["content_quality"]["band"] = raw["overall"] = "insufficient_data"
    _refused(HealthReport, raw, "content_quality.band")


def test_band_must_match_the_score() -> None:
    raw = _load("HealthReport")
    raw["content_quality"]["band"] = raw["overall"] = "healthy"
    _refused(HealthReport, raw, "does not match its score")


def test_c_gate_blocks_compliance_only() -> None:
    raw = _load("HealthReport")
    c01 = _check(raw, "C01")
    c01.update(result="score", score=0, status="fail")
    raw["hard_gates"] = ["C01"]
    raw["overall"] = "critical"
    _refused(HealthReport, raw, "blocked exactly when a C gate fails")
    raw["compliance_status"]["state"] = "blocked"
    report = HealthReport.model_validate(raw)
    assert report.content_quality.band == "needs_work" and report.overall == "critical"


def test_judge_only_gate_is_refused() -> None:
    raw = _load("HealthReport")
    t01 = _check(raw, "T01")  # a judge check in the fixture
    t01.update(score=10, status="fail")
    raw["hard_gates"] = ["T01"]
    raw["content_quality"]["band"] = raw["overall"] = "critical"
    _refused(HealthReport, raw, "judge-only check")


def test_registry_refuses_a_judge_only_hard_gate() -> None:
    raw = _load("EvaluateRequest")
    t01 = next(c for c in raw["checks"] if c["check_id"] == "T01")
    t01["hard_gate"] = True
    _refused(CheckDef, t01, "never a hard gate")


def test_suspected_policy_is_never_critical() -> None:
    raw = _load("HealthReport.critical")
    raw["issues"][0]["label"] = "suspected_policy"
    _refused(HealthReport, raw, "suspected_policy issue is never critical")


def test_clear_compliance_with_a_c_issue_is_refused() -> None:
    raw = _load("HealthReport")
    raw["issues"][0]["check_ids"].append("C04")
    _refused(HealthReport, raw, "compliance is clear but an issue names a C check")


def test_compliance_lists_c_checks_only() -> None:
    raw = _load("HealthReport")
    raw["compliance_status"]["checks"].append("T01")
    _refused(HealthReport, raw, "not a C check")


def test_listing_and_ref_marketplace_must_agree() -> None:
    raw = _load("EvaluateRequest")
    raw["listing"]["marketplace"] = "flipkart"
    _refused(EvaluateRequest, raw, "listing marketplace does not match")


def _fix(*outcomes: str, passed: bool) -> dict[str, Any]:
    names = ("deterministic", "marketplace", "rescore", "regression")
    return {
        "checks": [
            {"check": n, "outcome": o, "reasons": []} for n, o in zip(names, outcomes, strict=True)
        ],
        "passed": passed,
    }


@pytest.mark.parametrize(
    ("outcomes", "passed"),
    [
        (("passed", "passed", "passed", "passed"), True),
        (("passed", "not_validated", "passed", "passed"), True),
        (("failed", "not_run", "not_run", "not_run"), False),
        (("passed", "passed", "unavailable", "not_run"), False),
    ],
)
def test_fix_validation_accepts(outcomes: tuple[str, ...], passed: bool) -> None:
    assert FixValidation.model_validate(_fix(*outcomes, passed=passed)).passed is passed


@pytest.mark.parametrize(
    ("outcomes", "passed", "match"),
    [
        (("passed", "passed", "unavailable", "not_run"), True, "passed is true exactly"),
        (("failed", "passed", "not_run", "not_run"), False, "not_run exactly when"),
        (("not_validated", "passed", "passed", "passed"), True, "only the marketplace"),
        (("passed", "unavailable", "not_run", "not_run"), False, "only the rescore"),
    ],
)
def test_fix_validation_refuses(outcomes: tuple[str, ...], passed: bool, match: str) -> None:
    _refused(FixValidation, _fix(*outcomes, passed=passed), match)


def test_fix_validation_runs_in_order() -> None:
    raw = _fix("passed", "passed", "passed", "passed", passed=True)
    raw["checks"].reverse()
    _refused(FixValidation, raw, "in the order")


def test_normalised_error_rules() -> None:
    raw = _load("NormalisedError")
    _refused(NormalisedError, {**raw, "severity": "warning"}, "blocking error has severity")
    _refused(NormalisedError, {**raw, "error_class": "unknown"}, "unknown error goes to staff")


def test_capability_without_access_is_unsupported() -> None:
    raw = _load("MarketplaceCapabilities")
    raw["capabilities"][0]["status"] = "limited"
    _refused(MarketplaceCapabilities, raw, "no access means unsupported")
    raw = _load("MarketplaceCapabilities")
    raw["capabilities"].append(raw["capabilities"][0])
    _refused(MarketplaceCapabilities, raw, "capabilities must be unique")


def test_category_pack_rules() -> None:
    raw = _load("CategoryPack")
    raw["valid_values"][0]["synonyms"]["Loose"] = "Relaxed"
    _refused(CategoryPack, raw, "maps to no valid value")
    raw = _load("CategoryPack")
    raw["recommended"].append({"key": "material", "fact": None})
    _refused(CategoryPack, raw, "attributes must be unique")


def test_pack_keywords_carry_a_source_and_empty_demand_fields() -> None:
    """DOC:399: every keyword records its source; demand fields exist but stay empty."""
    pack = CategoryPack.model_validate(_load("CategoryPack"))
    terms = [t for c in pack.keyword_clusters for t in c.terms]
    assert terms and all(t.source == "category_seed" for t in terms)
    assert all(t.volume is None and t.trend is None and t.provider is None for t in terms)
    raw = _load("CategoryPack")
    raw["keyword_clusters"][0]["terms"][0]["source"] = "google_trends"
    _refused(CategoryPack, raw, "source")
    raw = _load("CategoryPack")
    raw["keyword_clusters"][0]["terms"][0]["volume"] = 1200
    _refused(CategoryPack, raw, "needs its provider and fetched_at")
    raw["keyword_clusters"][0]["terms"][0].update(
        provider="brand_analytics", fetched_at="2026-12-01T00:00:00Z"
    )
    CategoryPack.model_validate(raw)
    raw = _load("CategoryPack")
    cluster = raw["keyword_clusters"][0]
    cluster["terms"].append(dict(cluster["terms"][0]))
    _refused(CategoryPack, raw, "terms must be unique")
