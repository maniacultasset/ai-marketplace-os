"""v2-5 T1/T2: the fix seam models (`ProposeFixRequest`, `ProposeFixResult`, `FixChange`) and the
`ProposeFixFn` protocol. Provisional under the unreleased 3.0.0."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any, get_type_hints

import pytest
from mkos_schemas.health import (
    MAX_FIX_TARGETS,
    FixChange,
    FixRequest,
    ProposeFixRequest,
    ProposeFixResult,
    path_covers,
)
from mkos_schemas.jobs import MAX_TARGET_FIELDS, ModelCredentials
from mkos_schemas.pipeline import ProposeFixFn
from pydantic import ValidationError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _raw(name: str) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return raw


def _request(**changes: Any) -> dict[str, Any]:
    return {**_raw("ProposeFixRequest"), **changes}


@pytest.mark.parametrize("model", [ProposeFixRequest, ProposeFixResult, FixRequest])
def test_fixture_round_trips(model: type[Any]) -> None:
    text = (FIXTURES / f"{model.__name__}.json").read_text(encoding="utf-8")
    obj = model.model_validate_json(text)
    assert json.loads(obj.model_dump_json(by_alias=True)) == json.loads(text)


def test_target_cap_matches_the_generation_cap() -> None:
    assert MAX_FIX_TARGETS == MAX_TARGET_FIELDS


@pytest.mark.parametrize(
    "targets",
    [
        [f"attributes.k{i}" for i in range(11)],
        ["content.title", "content.title"],
        [],
    ],
    ids=["eleven", "duplicate", "empty"],
)
def test_target_fields_bounds(targets: list[str]) -> None:
    with pytest.raises(ValidationError):
        ProposeFixRequest.model_validate(_request(target_fields=targets))


def test_issue_keys_bounds() -> None:
    with pytest.raises(ValidationError):
        ProposeFixRequest.model_validate(_request(issue_keys=[f"k{i}" for i in range(51)]))
    with pytest.raises(ValidationError):
        ProposeFixRequest.model_validate(_request(issue_keys=[]))
    with pytest.raises(ValidationError):
        ProposeFixRequest.model_validate(
            _request(issue_keys=["t03:title_missing_fit", "t03:title_missing_fit"])
        )


@pytest.mark.parametrize(
    ("target", "locked"),
    [
        ("content.title", ["content.title"]),
        ("content.bullets[2]", ["content.bullets"]),
        ("content.bullets", ["content.bullets[0]"]),
    ],
)
def test_a_locked_target_is_refused(target: str, locked: list[str]) -> None:
    with pytest.raises(ValidationError, match="locked"):
        ProposeFixRequest.model_validate(_request(target_fields=[target], locked_paths=locked))


def test_an_unlocked_neighbour_is_accepted() -> None:
    req = ProposeFixRequest.model_validate(
        _request(target_fields=["content.bullets[1]"], locked_paths=["content.bullets[10]"])
    )
    assert req.target_fields == ["content.bullets[1]"]


def test_path_covers() -> None:
    assert path_covers("content.bullets", "content.bullets[3]")
    assert path_covers("content.title", "content.title")
    assert not path_covers("content.bullets[1]", "content.bullets[10]")
    assert not path_covers("content.title", "content.titles")


def test_an_issue_key_outside_the_report_is_refused() -> None:
    with pytest.raises(ValidationError, match="not in the report"):
        ProposeFixRequest.model_validate(_request(issue_keys=["t99:nope"]))


@pytest.mark.parametrize(
    "target", ["content.title]", "../x", "cöntent.title", "content.bullets[x]"]
)
def test_bad_field_paths_are_refused(target: str) -> None:
    with pytest.raises(ValidationError):
        FixRequest.model_validate({**_raw("FixRequest"), "target": target})
    with pytest.raises(ValidationError):
        FixChange.model_validate({"field_path": target, "after": "x"})
    with pytest.raises(ValidationError):
        ProposeFixRequest.model_validate(_request(target_fields=[target]))


@pytest.mark.parametrize("change", ["", "   ", "x" * 301])
def test_required_changes_text(change: str) -> None:
    with pytest.raises(ValidationError):
        FixRequest.model_validate({**_raw("FixRequest"), "required_changes": [change]})


@pytest.mark.parametrize("score", [float("nan"), float("inf"), 100.01, 101, -1, "50"])
def test_current_score_bounds(score: object) -> None:
    with pytest.raises(ValidationError):
        FixRequest.model_validate({**_raw("FixRequest"), "current_score": score})


def test_two_changes_on_one_path_are_refused() -> None:
    change = {"field_path": "content.title", "before": "a", "after": "b"}
    with pytest.raises(ValidationError, match="unique"):
        ProposeFixResult.model_validate({"changes": [change, change]})


def test_change_values_refuse_nan_and_oversize() -> None:
    with pytest.raises(ValidationError):
        FixChange.model_validate({"field_path": "attributes.size", "after": float("nan")})
    with pytest.raises(ValidationError):
        FixChange.model_validate({"field_path": "content.description", "after": "x" * 5001})
    with pytest.raises(ValidationError):
        FixChange.model_validate(
            {"field_path": "keywords.search_terms", "after": [f"t{i}" for i in range(51)]}
        )


def test_unknown_keys_are_refused() -> None:
    with pytest.raises(ValidationError):
        ProposeFixRequest.model_validate(_request(extra_field=1))
    with pytest.raises(ValidationError):
        ProposeFixResult.model_validate({"changes": [], "surprise": True})


def test_a_secret_named_product_key_is_refused() -> None:
    # stricter than the plan's T1 test 8 (deviation): the seam refuses a secret-named key at any
    # depth, as GenerationContext and EvaluateRequest do (invariant 6); the backend projection
    # keeps them out too (T19).
    with pytest.raises(ValidationError) as caught:
        ProposeFixRequest.model_validate(_request(product={"facts": {"api_key": "s3cr3t-value"}}))
    assert "s3cr3t-value" not in str(caught.value)


def test_an_oversized_product_is_refused() -> None:
    with pytest.raises(ValidationError, match="256 KiB"):
        ProposeFixRequest.model_validate(_request(product={"notes": "a" * (256 * 1024)}))


def _verdict(*, passed: bool = False) -> dict[str, Any]:
    first = {"check": "deterministic", "outcome": "passed" if passed else "failed"}
    rest = "passed" if passed else "not_run"
    others = [{"check": name, "outcome": rest} for name in ("marketplace", "rescore", "regression")]
    return {"checks": [first, *others], "passed": passed}


def test_failed_rounds_default_empty_and_hold_the_earlier_verdicts() -> None:
    raw = _request()
    raw.pop("failed_rounds")
    assert ProposeFixRequest.model_validate(raw).failed_rounds == []
    req = ProposeFixRequest.model_validate(_request(failed_rounds=[_verdict(), _verdict()]))
    assert [v.checks[0].outcome for v in req.failed_rounds] == ["failed", "failed"]


@pytest.mark.parametrize(
    "rounds",
    [[_verdict(), _verdict(), _verdict()], [_verdict(passed=True)]],
    ids=["over_cap", "passed_round"],
)
def test_failed_rounds_bounds(rounds: list[dict[str, Any]]) -> None:
    with pytest.raises(ValidationError):
        ProposeFixRequest.model_validate(_request(failed_rounds=rounds))


def test_protocol_signature() -> None:
    sig = inspect.signature(ProposeFixFn.__call__)
    assert list(sig.parameters) == ["self", "request", "credentials"]
    hints = get_type_hints(ProposeFixFn.__call__)
    assert hints["request"] is ProposeFixRequest
    assert hints["credentials"] is ModelCredentials
    assert hints["return"] is ProposeFixResult
    assert inspect.iscoroutinefunction(ProposeFixFn.__call__)
