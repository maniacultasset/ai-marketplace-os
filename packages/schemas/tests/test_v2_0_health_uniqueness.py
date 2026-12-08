"""v2-0 fix round 1: the health request and report refuse internal inconsistencies at the seam.

Duplicates and dangling references would otherwise reach the UNIQUE (scan_id, check_id) and
(scan_id, issue_key) rows planned for PR-C as an IntegrityError, or leave the engine with two
registry rows for one check. Also covers the double-penalty TypeError and the secret-key walk."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from mkos_schemas.health import EvaluateRequest, HealthReport
from pydantic import ValidationError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _load(name: str) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return raw


def _dimension(report: dict[str, Any], letter: str) -> dict[str, Any]:
    dim: dict[str, Any] = next(d for d in report["dimensions"] if d["dimension"] == letter)
    return dim


def _gate(report: dict[str, Any], gates: list[str]) -> None:
    """Name `gates` as hard gates with the bands the Critical rule then needs (v1.1)."""
    report["hard_gates"] = gates
    if any(g[0] != "C" for g in gates):
        report["content_quality"]["band"] = "critical"
    if any(g[0] == "C" for g in gates):
        report["compliance_status"]["state"] = "blocked"
    report["overall"] = "critical"


def _check(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    check: dict[str, Any] = next(
        c for d in report["dimensions"] for c in d["checks"] if c["id"] == check_id
    )
    return check


# ---- HealthReport ----


def test_duplicate_issue_key_is_refused() -> None:
    raw = _load("HealthReport")
    raw["issues"].append(copy.deepcopy(raw["issues"][0]))
    with pytest.raises(ValidationError, match="duplicate issue_key"):
        HealthReport.model_validate(raw)


def test_duplicate_dimension_result_is_refused() -> None:
    raw = _load("HealthReport")
    raw["dimensions"].append(copy.deepcopy(raw["dimensions"][0]))
    with pytest.raises(ValidationError, match="duplicate dimension"):
        HealthReport.model_validate(raw)


def test_same_check_twice_in_a_report_is_refused() -> None:
    raw = _load("HealthReport")
    dim = _dimension(raw, "T")
    dim["checks"].append(copy.deepcopy(dim["checks"][0]))
    with pytest.raises(ValidationError, match="duplicate check 'T01'"):
        HealthReport.model_validate(raw)


def test_report_check_under_the_wrong_dimension_is_refused() -> None:
    raw = _load("HealthReport")
    _dimension(raw, "T")["checks"][0]["id"] = "K09"
    with pytest.raises(ValidationError, match="K09 is filed under dimension T"):
        HealthReport.model_validate(raw)


def test_hard_gate_that_names_no_failing_check_is_refused() -> None:
    raw = _load("HealthReport")
    _gate(raw, ["K05"])  # not in the report at all
    with pytest.raises(ValidationError, match="hard gate K05 names no failing check"):
        HealthReport.model_validate(raw)


@pytest.mark.parametrize("gate", ["T01", "C01"], ids=["passing", "not_applicable"])
def test_hard_gate_on_a_check_that_did_not_fail_is_refused(gate: str) -> None:
    raw = _load("HealthReport")
    _gate(raw, [gate])
    with pytest.raises(ValidationError, match=f"hard gate {gate} names no failing check"):
        HealthReport.model_validate(raw)


def test_hard_gate_on_stale_no_data_is_refused() -> None:
    # TL:164-167: stale C01/C02 return no_data and cap confidence; only a `fail` is a gate.
    raw = _load("HealthReport")
    _check(raw, "C01")["result"] = "no_data"
    _gate(raw, ["C01"])
    with pytest.raises(ValidationError, match="hard gate C01 names no failing check"):
        HealthReport.model_validate(raw)


def test_hard_gate_on_a_failing_check_is_accepted() -> None:
    raw = _load("HealthReport")
    _gate(raw, ["T03"])  # T03 fails in the fixture
    assert HealthReport.model_validate(raw).hard_gates == ["T03"]


def test_duplicate_hard_gate_is_refused() -> None:
    raw = _load("HealthReport")
    _gate(raw, ["T03", "T03"])
    with pytest.raises(ValidationError, match="duplicate hard gate"):
        HealthReport.model_validate(raw)


def test_double_penalty_with_mixed_none_and_real_paths_is_a_validation_error() -> None:
    raw = _load("HealthReport")
    item = {"text": "x", "source_type": "kuinn_inferred", "finding_key": "k", "penalised": True}
    _check(raw, "T01")["evidence"] = [
        {**item, "field_path": None},
        {**item, "field_path": None},
        {**item, "field_path": "content.title"},
        {**item, "field_path": "content.title"},
    ]
    with pytest.raises(ValidationError, match="penalised more than once"):
        HealthReport.model_validate(raw)


# ---- EvaluateRequest ----


def test_duplicate_check_id_in_request_is_refused() -> None:
    raw = _load("EvaluateRequest")
    raw["checks"].append(copy.deepcopy(raw["checks"][0]))
    with pytest.raises(ValidationError, match="duplicate check"):
        EvaluateRequest.model_validate(raw)


def test_duplicate_dimension_in_request_is_refused() -> None:
    raw = _load("EvaluateRequest")
    raw["dimensions"].append(copy.deepcopy(raw["dimensions"][0]))
    with pytest.raises(ValidationError, match="duplicate dimension"):
        EvaluateRequest.model_validate(raw)


def test_duplicate_deterministic_finding_is_refused() -> None:
    raw = _load("EvaluateRequest")
    raw["deterministic_findings"].append(copy.deepcopy(raw["deterministic_findings"][0]))
    with pytest.raises(ValidationError, match="duplicate finding for check"):
        EvaluateRequest.model_validate(raw)


def test_listing_source_must_match_ref_source() -> None:
    raw = _load("EvaluateRequest")
    raw["listing"]["source"] = "imported"  # ref says kuinn_draft
    with pytest.raises(ValidationError, match="does not match ref source"):
        EvaluateRequest.model_validate(raw)


def test_check_id_letter_must_match_its_dimension() -> None:
    raw = _load("EvaluateRequest")
    raw["checks"][0]["dimension"] = "K"  # T01 filed under K
    with pytest.raises(ValidationError, match="T01 is filed under dimension K"):
        EvaluateRequest.model_validate(raw)


# ---- EvaluateRequest secret-key walk (invariant 6: its content reaches the judge prompt) ----

_SECRET = "Atzr|not-a-real-token"


@pytest.mark.parametrize(
    "plant",
    [
        lambda r: r["listing"]["attributes"].__setitem__("lwa_client_secret", _SECRET),
        lambda r: r["listing"]["attributes"].__setitem__("care", {"nested": {"api_key": _SECRET}}),
        lambda r: r["listing"]["attributes"].__setitem__("notes", '{"refresh_token": "x"}'),
        lambda r: r["checks"][0].__setitem__("severity_rule", {"api_key": _SECRET}),
        lambda r: r["checks"][0].__setitem__("applicability", {"when": [{"password": _SECRET}]}),
    ],
    ids=["attribute", "nested-attribute", "json-in-text", "severity_rule", "applicability"],
)
def test_request_refuses_secret_named_keys(plant: Any) -> None:
    raw = _load("EvaluateRequest")
    plant(raw)
    with pytest.raises(ValidationError, match="forbidden seam key") as caught:
        EvaluateRequest.model_validate(raw)
    assert _SECRET not in str(caught.value)


def test_request_fixture_passes_the_secret_walk() -> None:
    EvaluateRequest.model_validate(_load("EvaluateRequest"))
