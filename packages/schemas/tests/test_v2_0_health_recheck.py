"""v2-0 re-check round 2: attacks on the round 1 health request and report refusals.

Covers paths the fix-round tests leave out: dangling registry references in the request, secret
keys in other casings and in free text, the all-None double penalty, the critical fixture, and the
refusals still surfacing as a ValidationError when the request is nested in another model."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from mkos_schemas.health import EvaluateRequest, HealthReport
from pydantic import BaseModel, ValidationError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
_SECRET = "Atzr|not-a-real-token"


def _load(name: str) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return raw


def _check(report: dict[str, Any], check_id: str) -> dict[str, Any]:
    check: dict[str, Any] = next(
        c for d in report["dimensions"] for c in d["checks"] if c["id"] == check_id
    )
    return check


# ---- EvaluateRequest dangling references ----


def test_check_whose_dimension_is_not_in_dimensions_is_refused() -> None:
    raw = _load("EvaluateRequest")
    raw["dimensions"] = [d for d in raw["dimensions"] if d["dimension"] != "C"]
    with pytest.raises(ValidationError, match="dimension C is not in dimensions"):
        EvaluateRequest.model_validate(raw)


def test_owner_check_not_in_checks_is_refused() -> None:
    raw = _load("EvaluateRequest")
    raw["checks"] = [c for c in raw["checks"] if c["check_id"] != "C03"]
    raw["deterministic_findings"] = [
        f for f in raw["deterministic_findings"] if f["check_id"] != "C03"
    ]
    with pytest.raises(ValidationError, match="owner check C03 is not in checks"):
        EvaluateRequest.model_validate(raw)


def test_finding_for_an_absent_check_is_refused() -> None:
    raw = _load("EvaluateRequest")
    finding = copy.deepcopy(raw["deterministic_findings"][0])
    finding["check_id"] = "K77"
    raw["deterministic_findings"].append(finding)
    with pytest.raises(ValidationError, match="finding K77 names no check"):
        EvaluateRequest.model_validate(raw)


# ---- EvaluateRequest secret walk: casings and free text ----


@pytest.mark.parametrize(
    "plant",
    [
        lambda r: r["listing"]["attributes"].__setitem__("care", {"Api-Key": _SECRET}),
        lambda r: r["listing"]["attributes"].__setitem__("care", [[{"CLIENT_SECRET": _SECRET}]]),
        lambda r: r["listing"].__setitem__("description", f'see {{"refresh_token": "{_SECRET}"}}'),
        lambda r: r["checks"][1].__setitem__("severity_rule", {"AUTHORIZATION": _SECRET}),
    ],
    ids=["hyphen-mixed-case", "list-in-list-upper", "description-json", "severity-rule-upper"],
)
def test_secret_keys_in_other_shapes_are_refused_and_redacted(plant: Any) -> None:
    raw = _load("EvaluateRequest")
    plant(raw)
    with pytest.raises(ValidationError, match="forbidden seam key") as caught:
        EvaluateRequest.model_validate(raw)
    assert _SECRET not in str(caught.value)
    assert _SECRET not in json.dumps(caught.value.errors(include_url=False), default=str)


class _Envelope(BaseModel):
    request: EvaluateRequest


def test_refusal_stays_a_validation_error_when_nested() -> None:
    raw = _load("EvaluateRequest")
    raw["listing"]["attributes"]["care"] = {"api_key": _SECRET}
    with pytest.raises(ValidationError, match="forbidden seam key") as caught:
        _Envelope.model_validate({"request": raw})
    assert _SECRET not in str(caught.value)

    raw = _load("EvaluateRequest")
    raw["checks"].append(copy.deepcopy(raw["checks"][0]))
    with pytest.raises(ValidationError, match="duplicate check"):
        _Envelope.model_validate({"request": raw})


# ---- HealthReport ----


def test_double_penalty_with_only_none_paths_is_refused() -> None:
    raw = _load("HealthReport")
    item = {"text": "x", "source_type": "kuinn_inferred", "finding_key": "k", "penalised": True}
    _check(raw, "T01")["evidence"] = [{**item, "field_path": None}]
    _check(raw, "C03")["evidence"] = [{**item, "field_path": None}]
    with pytest.raises(ValidationError, match="penalised more than once"):
        HealthReport.model_validate(raw)


def test_same_finding_unpenalised_on_the_non_owner_is_accepted() -> None:
    # TL:163: the non-owner shows the finding with penalised false; that is not a double penalty.
    raw = _load("HealthReport")
    item = {"text": "x", "source_type": "kuinn_inferred", "finding_key": "k", "field_path": None}
    _check(raw, "T07")["evidence"] = [{**item, "penalised": False}]
    _check(raw, "C03")["evidence"] = [{**item, "penalised": True}]
    HealthReport.model_validate(raw)


def test_critical_fixture_still_validates() -> None:
    report = HealthReport.model_validate(_load("HealthReport.critical"))
    assert report.content_quality.band == report.overall == "critical"
    assert report.hard_gates


def test_critical_fixture_gate_on_a_passing_check_is_refused() -> None:
    raw = _load("HealthReport.critical")
    gate = raw["hard_gates"][0]
    _check(raw, gate).update(score=100, status="pass")
    with pytest.raises(ValidationError, match=f"hard gate {gate} names no failing check"):
        HealthReport.model_validate(raw)
