"""V2 listing health contract (3.0.0, v2-0 M1-01): `mkos_schemas.health`."""

from __future__ import annotations

import json
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from mkos_schemas.health import CheckResult, EvidenceItem, status_for_score
from pydantic import ValidationError

FETCHED = "2026-12-01T10:00:00Z"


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
