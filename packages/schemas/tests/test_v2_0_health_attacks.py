"""v2-0 M1-01 tester attacks on `mkos_schemas.health` (AC1, AC2, AC4): property tests of the
score and judge rules against an independent oracle, and fixture integrity checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from mkos_schemas.base import SCHEMA_VERSION
from mkos_schemas.health import (
    BACKEND_OWNED_CHECKS,
    CheckResult,
    EvaluateRequest,
    HealthReport,
)
from pydantic import ValidationError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
SOURCE_TYPES = [
    "marketplace_observed",
    "kuinn_draft",
    "seller_entered",
    "kuinn_inferred",
    "unavailable",
]
REPORTS = ["HealthReport", "HealthReport.critical"]


def _load(name: str) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return raw


def _oracle_status(score: int) -> str:
    return "pass" if score >= 80 else "warn" if score >= 50 else "fail"


@given(
    result=st.sampled_from(["score", "not_applicable", "no_data"]),
    score=st.one_of(st.none(), st.integers(min_value=-5, max_value=105)),
    status=st.one_of(st.none(), st.sampled_from(["pass", "warn", "fail"])),
)
def test_check_result_accepts_exactly_the_oracle_triples(
    result: str, score: int | None, status: str | None
) -> None:
    if result == "score":
        ok = score is not None and 0 <= score <= 100 and status == _oracle_status(score)
    else:
        ok = score is None and status is None
    raw = {"id": "T01", "result": result, "score": score, "status": status, "source": "code"}
    if ok:
        CheckResult.model_validate(raw)
    else:
        with pytest.raises(ValidationError):
            CheckResult.model_validate(raw)


@given(
    source=st.sampled_from(["code", "judge", "code_judge"]),
    types=st.lists(st.sampled_from(SOURCE_TYPES), max_size=5),
)
def test_judge_label_rule_matches_the_oracle(source: str, types: list[str]) -> None:
    evidence = [
        {"text": f"e{i}", "source_type": t, "fetched_at": "2026-12-01T00:00:00Z"}
        for i, t in enumerate(types)
    ]
    raw = {"id": "K01", "result": "no_data", "source": source, "evidence": evidence}
    ok = source != "judge" or all(t in {"kuinn_inferred", "unavailable"} for t in types)
    if ok:
        CheckResult.model_validate(raw)
    else:
        with pytest.raises(ValidationError):
            CheckResult.model_validate(raw)


@pytest.mark.parametrize("name", REPORTS)
def test_report_fixture_hard_gates_name_failing_scored_checks(name: str) -> None:
    report = HealthReport.model_validate(_load(name))
    by_id = {c.id: c for d in report.dimensions for c in d.checks}
    for gate in report.hard_gates:
        assert gate in by_id, gate
        assert by_id[gate].status == "fail", gate


@pytest.mark.parametrize("name", REPORTS)
def test_report_fixture_is_internally_unique_and_prefixed(name: str) -> None:
    report = HealthReport.model_validate(_load(name))
    dims = [d.dimension for d in report.dimensions]
    assert len(dims) == len(set(dims))
    ids = [c.id for d in report.dimensions for c in d.checks]
    assert len(ids) == len(set(ids))
    for d in report.dimensions:
        assert all(c.id[0] == d.dimension for c in d.checks)
    keys = [i.issue_key for i in report.issues]
    assert len(keys) == len(set(keys))
    for issue in report.issues:
        assert set(issue.check_ids) <= set(ids)


def test_request_fixture_is_internally_unique_and_consistent() -> None:
    req = EvaluateRequest.model_validate(_load("EvaluateRequest"))
    ids = [c.check_id for c in req.checks]
    assert len(ids) == len(set(ids))
    assert all(c.check_id[0] == c.dimension for c in req.checks)
    found = [f.check_id for f in req.deterministic_findings]
    assert len(found) == len(set(found))
    assert set(found) <= BACKEND_OWNED_CHECKS
    assert req.listing.source == req.ref.source
    observed = [
        e.fetched_at
        for f in req.deterministic_findings
        for e in f.evidence
        if e.source_type == "marketplace_observed"
    ]
    assert all(t is not None and t <= req.as_of for t in observed)


@pytest.mark.parametrize("name", ["EvaluateRequest", "HealthListing", "HealthReport", "FixRequest"])
def test_fixture_schema_version_is_the_package_version(name: str) -> None:
    assert _load(name).get("schema_version", SCHEMA_VERSION) == SCHEMA_VERSION == "3.0.0"


@pytest.mark.parametrize("name", REPORTS)
def test_report_survives_a_json_text_round_trip(name: str) -> None:
    report = HealthReport.model_validate(_load(name))
    again = HealthReport.model_validate_json(report.model_dump_json())
    assert again == report


def test_decimal_fields_accept_numbers_and_strings_alike() -> None:
    raw = _load("HealthReport")
    quality = raw["content_quality"]
    as_number = dict(raw, content_quality=dict(quality, score=float(quality["score"])))
    got = HealthReport.model_validate(as_number).content_quality.score
    assert got == HealthReport.model_validate(raw).content_quality.score
