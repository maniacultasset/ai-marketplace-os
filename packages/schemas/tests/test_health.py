"""V2 listing health contract (3.0.0, v2-0 M1-01): `mkos_schemas.health`."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from mkos_schemas.export import MODELS
from mkos_schemas.health import (
    BACKEND_OWNED_CHECKS,
    MAX_HEALTH_LISTING_BYTES,
    CheckResult,
    EvaluateRequest,
    EvidenceItem,
    FixRequest,
    HealthIssue,
    HealthListing,
    HealthListingRef,
    HealthReport,
    status_for_score,
)
from pydantic import BaseModel, ValidationError

FETCHED = "2026-12-01T10:00:00Z"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
HEALTH_MODELS: dict[str, type[BaseModel]] = {
    m.__name__: m for m in (EvaluateRequest, HealthListing, HealthReport, FixRequest)
}


# ---- T1: evidence and check results ----


def _evidence(**changes: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {"text": "Title names the fabric", "source_type": "kuinn_inferred"}
    raw.update(changes)
    return raw


def _check(**changes: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": "T01",
        "result": "score",
        "score": 85,
        "status": "pass",
        "evidence": [_evidence()],
        "source": "judge",
    }
    raw.update(changes)
    return raw


@pytest.mark.parametrize(
    "raw",
    [
        _check(),
        _check(result="not_applicable", score=None, status=None),
        _check(result="no_data", score=None, status=None, evidence=[]),
    ],
    ids=["score", "not_applicable", "no_data"],
)
def test_check_result_happy_path_for_each_kind(raw: dict[str, Any]) -> None:
    check = CheckResult.model_validate(raw)
    assert CheckResult.model_validate_json(check.model_dump_json()) == check
    assert check.result == raw["result"]


@pytest.mark.parametrize("missing", ["score", "status"])
def test_score_result_needs_a_score_and_a_status(missing: str) -> None:
    raw = _check()
    raw[missing] = None
    with pytest.raises(ValidationError, match="needs a score and a status"):
        CheckResult.model_validate(raw)


@pytest.mark.parametrize("kind", ["not_applicable", "no_data"])
@pytest.mark.parametrize(("score", "status"), [(85, None), (None, "pass"), (85, "pass")])
def test_non_score_result_carries_no_score_or_status(
    kind: str, score: int | None, status: str | None
) -> None:
    with pytest.raises(ValidationError, match="carries no score or status"):
        CheckResult.model_validate(_check(result=kind, score=score, status=status))


@pytest.mark.parametrize(
    ("score", "status", "ok"),
    [
        (-1, "fail", False),
        (0, "fail", True),
        (49, "fail", True),
        (49, "warn", False),
        (50, "warn", True),
        (50, "fail", False),
        (79, "warn", True),
        (79, "pass", False),
        (80, "pass", True),
        (80, "warn", False),
        (100, "pass", True),
        (101, "pass", False),
    ],
)
def test_score_boundaries_against_the_status_rule(score: int, status: str, ok: bool) -> None:
    raw = _check(score=score, status=status)
    if ok:
        assert CheckResult.model_validate(raw).status == status
    else:
        with pytest.raises(ValidationError):
            CheckResult.model_validate(raw)


@pytest.mark.parametrize("score", ["NaN", "Infinity", '"80"', "80.0", "true"])
def test_score_must_be_a_json_integer(score: str) -> None:
    text = json.dumps(_check(score=None)).replace('"score": null', f'"score": {score}')
    with pytest.raises(ValidationError):
        CheckResult.model_validate_json(text)


@pytest.mark.parametrize("check_id", ["T01", "S02", "A03", "K06", "C05"])
def test_check_id_accepts_dimension_letter_and_two_digits(check_id: str) -> None:
    assert CheckResult.model_validate(_check(id=check_id)).id == check_id


@pytest.mark.parametrize("check_id", ["I01", "t01", "T1", "T001", "", " T01"])
def test_check_id_refuses_other_shapes(check_id: str) -> None:
    with pytest.raises(ValidationError):
        CheckResult.model_validate(_check(id=check_id))


def test_evidence_text_round_trips_unicode() -> None:
    text = "शीर्षक में कपड़े का नाम है"
    check = CheckResult.model_validate(_check(evidence=[_evidence(text=text)]))
    again = CheckResult.model_validate_json(check.model_dump_json())
    assert again.evidence[0].text == text


def test_evidence_caps() -> None:
    with pytest.raises(ValidationError):
        CheckResult.model_validate(_check(evidence=[_evidence()] * 21))
    with pytest.raises(ValidationError):
        EvidenceItem.model_validate(_evidence(text="x" * 501))
    with pytest.raises(ValidationError):
        EvidenceItem.model_validate(_evidence(text="   "))
    assert len(CheckResult.model_validate(_check(evidence=[_evidence()] * 20)).evidence) == 20


@pytest.mark.parametrize(
    "source_type",
    ["marketplace_observed", "kuinn_draft", "seller_entered", "kuinn_inferred", "unavailable"],
)
def test_each_source_type_validates(source_type: str) -> None:
    item = EvidenceItem.model_validate(_evidence(source_type=source_type, fetched_at=FETCHED))
    assert item.source_type == source_type


def test_unknown_source_type_is_refused() -> None:
    with pytest.raises(ValidationError):
        EvidenceItem.model_validate(_evidence(source_type="observed"))


def test_marketplace_observed_needs_fetched_at() -> None:
    with pytest.raises(ValidationError, match="marketplace_observed evidence needs fetched_at"):
        EvidenceItem.model_validate(_evidence(source_type="marketplace_observed"))
    assert EvidenceItem.model_validate(_evidence()).fetched_at is None


def test_naive_fetched_at_is_refused() -> None:
    with pytest.raises(ValidationError):
        EvidenceItem.model_validate(_evidence(fetched_at="2026-12-01T10:00:00"))


def test_evidence_field_path_and_finding_key_are_checked() -> None:
    item = EvidenceItem.model_validate(
        _evidence(field_path="content.title", finding_key="claim:organic")
    )
    assert item.penalised is True
    with pytest.raises(ValidationError):
        EvidenceItem.model_validate(_evidence(field_path="content.nope"))
    with pytest.raises(ValidationError):
        EvidenceItem.model_validate(_evidence(finding_key="Claim Organic"))
    with pytest.raises(ValidationError):
        EvidenceItem.model_validate(_evidence(finding_key="k" * 121))


@pytest.mark.parametrize("source_type", ["marketplace_observed", "seller_entered", "kuinn_draft"])
def test_judge_check_refuses_evidence_it_did_not_infer(source_type: str) -> None:
    raw = _check(evidence=[_evidence(source_type=source_type, fetched_at=FETCHED)])
    with pytest.raises(
        ValidationError, match="judge evidence must be kuinn_inferred or unavailable"
    ):
        CheckResult.model_validate(raw)


def test_judge_check_accepts_inferred_and_unavailable_evidence() -> None:
    raw = _check(evidence=[_evidence(), _evidence(source_type="unavailable", text="No reviews")])
    assert len(CheckResult.model_validate(raw).evidence) == 2


def test_code_judge_check_carries_observed_and_inferred_evidence() -> None:
    raw = _check(
        source="code_judge",
        evidence=[_evidence(source_type="marketplace_observed", fetched_at=FETCHED), _evidence()],
    )
    assert CheckResult.model_validate(raw).source == "code_judge"


def test_unknown_fields_are_refused() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        CheckResult.model_validate(_check(weight=10))
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        EvidenceItem.model_validate(_evidence(url="https://example.com"))


@given(st.integers(min_value=0, max_value=100))
def test_status_for_score_matches_the_thresholds(score: int) -> None:
    status = status_for_score(score)
    expected = "pass" if score >= 80 else "warn" if score >= 50 else "fail"
    assert status == expected
    assert CheckResult.model_validate(_check(score=score, status=status)).status == expected


# ---- T2: listing, request, report and fix request ----


def _fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return data


def _all_checks(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [check for dim in report["dimensions"] for check in dim["checks"]]


def test_the_four_models_are_exported() -> None:
    assert set(HEALTH_MODELS.values()) <= set(MODELS)


@pytest.mark.parametrize(
    "name",
    ["EvaluateRequest", "HealthListing", "HealthReport", "HealthReport.critical", "FixRequest"],
)
def test_fixture_parses_and_round_trips_byte_stable(name: str) -> None:
    model = HEALTH_MODELS[name.split(".")[0]]
    text = (FIXTURES / f"{name}.json").read_text(encoding="utf-8")
    obj = model.model_validate_json(text)
    dumped = json.dumps(obj.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n"
    assert dumped == text


def test_listing_with_only_a_source_is_valid() -> None:
    listing = HealthListing.model_validate({"source": "imported", "marketplace": "amazon"})
    assert listing.title is None and listing.bullets is None and listing.attributes == {}


@pytest.mark.parametrize(
    "extra", [{"product_id": "8d3f9a1e-2b4c-4d5e-8f60-718293a4b5c6"}, {"images": []}]
)
def test_listing_refuses_a_product_id_or_images(extra: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        HealthListing.model_validate({"source": "imported", **extra})


@pytest.mark.parametrize("source", ["live_snapshot", "imported"])
@pytest.mark.parametrize("missing", ["snapshot_id", "fetched_at"])
def test_snapshot_ref_needs_snapshot_id_and_fetched_at(source: str, missing: str) -> None:
    raw: dict[str, Any] = {
        "source": source,
        "snapshot_id": "5b6c7d8e-9f01-4a2b-8c3d-4e5f60718293",
        "marketplace": "amazon",
        "fetched_at": FETCHED,
    }
    assert HealthListingRef.model_validate(raw).source == source
    raw[missing] = None
    with pytest.raises(ValidationError, match="needs snapshot_id and fetched_at"):
        HealthListingRef.model_validate(raw)


def test_draft_ref_needs_listing_version_id() -> None:
    raw = _fixture("EvaluateRequest")["ref"]
    assert HealthListingRef.model_validate(raw).source == "kuinn_draft"
    raw["listing_version_id"] = None
    with pytest.raises(ValidationError, match="kuinn_draft needs listing_version_id"):
        HealthListingRef.model_validate(raw)


def test_marketplace_amazon_in_is_refused() -> None:
    raw = _fixture("EvaluateRequest")["ref"]
    raw["marketplace"] = "amazon_in"
    with pytest.raises(ValidationError):
        HealthListingRef.model_validate(raw)


def test_hard_gate_and_critical_band_go_together() -> None:
    critical = _fixture("HealthReport.critical")
    quality = critical["content_quality"]
    assert quality["band"] == critical["overall"] == "critical"
    assert critical["hard_gates"] == ["T06"]
    quality["band"] = "at_risk"
    with pytest.raises(ValidationError, match="critical exactly when a T S A K gate fails"):
        HealthReport.model_validate(critical)
    report = _fixture("HealthReport")
    assert report["hard_gates"] == []
    report["content_quality"]["band"] = report["overall"] = "critical"
    with pytest.raises(ValidationError, match="critical exactly when a T S A K gate fails"):
        HealthReport.model_validate(report)


def test_finding_for_an_unknown_check_is_refused() -> None:
    raw = _fixture("EvaluateRequest")
    raw["deterministic_findings"][0]["check_id"] = "A09"
    with pytest.raises(ValidationError, match="finding A09 names no check"):
        EvaluateRequest.model_validate(raw)


def test_owner_check_outside_the_checks_is_refused() -> None:
    raw = _fixture("EvaluateRequest")
    t07 = next(c for c in raw["checks"] if c["check_id"] == "T07")
    assert t07["owner_check"] == "C03"
    t07["owner_check"] = "C09"
    with pytest.raises(ValidationError, match="owner check C09 is not in checks"):
        EvaluateRequest.model_validate(raw)


def test_check_in_an_unknown_dimension_is_refused() -> None:
    raw = _fixture("EvaluateRequest")
    raw["dimensions"] = [d for d in raw["dimensions"] if d["dimension"] != "K"]
    with pytest.raises(ValidationError, match="dimension K is not in dimensions"):
        EvaluateRequest.model_validate(raw)


def _double_penalty(t07_penalised: bool) -> dict[str, Any]:
    report = _fixture("HealthReport")
    key = {"finding_key": "rule:title_length", "field_path": "content.title"}
    for check in _all_checks(report):
        if check["id"] in ("T07", "C03"):
            check["evidence"] = [
                {
                    "text": "Title is 205 characters; the limit is 200",
                    "source_type": "kuinn_draft",
                    "fetched_at": None,
                    **key,
                    "penalised": t07_penalised if check["id"] == "T07" else True,
                }
            ]
    return report


def test_one_finding_penalised_by_two_checks_is_refused() -> None:
    with pytest.raises(ValidationError, match="penalised more than once"):
        HealthReport.model_validate(_double_penalty(t07_penalised=True))
    report = HealthReport.model_validate(_double_penalty(t07_penalised=False))
    assert report.content_quality.band == "needs_work"


def test_no_score_with_a_scored_check_is_refused() -> None:
    report = _fixture("HealthReport")
    report["content_quality"].update(score=None, band="at_risk")
    report["overall"] = "at_risk"
    with pytest.raises(ValidationError, match="score is missing but a content check was scored"):
        HealthReport.model_validate(report)


def test_listing_json_is_capped() -> None:
    assert MAX_HEALTH_LISTING_BYTES == 1024 * 1024
    base = HealthListing(source="imported", marketplace="amazon").model_dump_json()
    # `{"source":...,"attributes":{"big":"<pad>"}}`: grow the pad until the document is one byte over.
    overhead = len(base.encode()) - len('"attributes":{}') + len('"attributes":{"big":""}')
    pad = "x" * (MAX_HEALTH_LISTING_BYTES + 1 - overhead)
    with pytest.raises(ValidationError, match="listing JSON exceeds 1048576 bytes"):
        HealthListing.model_validate(
            {"source": "imported", "marketplace": "amazon", "attributes": {"big": pad}}
        )
    fits = HealthListing.model_validate(
        {"source": "imported", "marketplace": "amazon", "attributes": {"big": pad[:-1]}}
    )
    assert len(fits.model_dump_json().encode()) == MAX_HEALTH_LISTING_BYTES


def test_blank_title_follows_the_canonical_listing_rule() -> None:
    # CanonicalListing.content.title is NonBlankStr: empty or whitespace-only is refused.
    for title in ("", "   "):
        with pytest.raises(ValidationError):
            HealthListing.model_validate({"source": "imported", "title": title})


@pytest.mark.parametrize("count", [0, 11])
def test_fix_request_needs_one_to_ten_required_changes(count: int) -> None:
    raw = _fixture("FixRequest")
    raw["required_changes"] = [f"Change {i}" for i in range(count)]
    with pytest.raises(ValidationError):
        FixRequest.model_validate(raw)


def test_fix_request_refuses_an_unknown_constraint() -> None:
    raw = _fixture("FixRequest")
    raw["constraints"]["keep_length"] = True
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        FixRequest.model_validate(raw)


def test_issue_always_needs_approval() -> None:
    issue = _fixture("HealthReport")["issues"][0]
    assert HealthIssue.model_validate(issue).approval_required is True
    issue["approval_required"] = False
    with pytest.raises(ValidationError):
        HealthIssue.model_validate(issue)


@pytest.mark.parametrize("name", ["HealthReport", "HealthReport.critical"])
def test_fixture_judge_evidence_is_inferred_or_unavailable(name: str) -> None:
    for check in _all_checks(_fixture(name)):
        if check["source"] == "judge":
            assert check["evidence"]
            for item in check["evidence"]:
                assert item["source_type"] in ("kuinn_inferred", "unavailable")


def test_report_fixture_echoes_the_backend_findings() -> None:
    """The stub (T6) returns this report for this request, so the backend-owned results match."""
    request = _fixture("EvaluateRequest")
    checks = {c["id"]: c for c in _all_checks(_fixture("HealthReport"))}
    sent = {f["check_id"]: f for f in request["deterministic_findings"]}
    assert set(sent) == BACKEND_OWNED_CHECKS
    for check_id, finding in sent.items():
        got = checks[check_id]
        for key in ("result", "score", "status", "evidence"):
            assert got[key] == finding[key], (check_id, key)


def test_request_and_report_fixtures_are_one_pair() -> None:
    request = _fixture("EvaluateRequest")
    report = _fixture("HealthReport")
    assert report["listing_ref"] == request["ref"]
    assert report["checks_version"] == request["checks_version"]
    assert request["listing"]["source"] == request["ref"]["source"] == "kuinn_draft"
    critical = copy.deepcopy(_fixture("HealthReport.critical"))
    assert critical["listing_ref"] == request["ref"]


# ---- T3: the EvaluateListingFn Protocol ----


def test_protocol_signature() -> None:
    import inspect

    import mkos_schemas.pipeline as pipeline_mod

    fn = pipeline_mod.EvaluateListingFn
    assert "EvaluateListingFn" in pipeline_mod.__all__
    assert "EvaluateRequest" in pipeline_mod.__all__ and "HealthReport" in pipeline_mod.__all__
    sig = inspect.signature(fn.__call__)
    assert list(sig.parameters) == ["self", "request", "credentials"]
    assert sig.parameters["request"].annotation == "EvaluateRequest"
    assert sig.parameters["credentials"].annotation == "ModelCredentials"
    assert sig.return_annotation == "HealthReport"
    assert inspect.iscoroutinefunction(fn.__call__)
