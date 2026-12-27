"""MKT-05: the error-map seed shape check, kept apart from the database load gate.

`error_map_seed_problems(rows)` checks a seed file's rows for shape (every `ErrorMapIn` rule but
the adapter gate) and for the evidence rule on `policy_ref`. It is a test-only call: `errors
load` (cli.py) is unchanged and still refuses a marketplace with no adapter. So a staged row can
be written and checked before its marketplace has an adapter, and still never loads."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from app.db.platform_loads import ErrorMapIn, ErrorMapShape, error_map_seed_problems
from pydantic import ValidationError

SEEDS = Path(__file__).resolve().parents[2] / "app" / "db" / "seed_data"

MYNTRA_ROW: dict[str, Any] = {
    "marketplace": "myntra",
    "match_on": "code",
    "raw_value": "EXAMPLE-1",
    "version": 1,
    "error_code": "MISSING_ATTRIBUTE",
    "error_class": "missing_data",
    "retry_class": "user_action",
    "severity": "error",
    "auto_fixable": False,
    "plain_text": "{field} is required on {marketplace}.",
    "policy_ref": {
        "source": "myntra-api-docs",
        "doc": "https://example.com/doc",
        "observed": False,
    },
}


def _rows(name: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = json.loads((SEEDS / name).read_text(encoding="utf-8"))
    return rows


@pytest.mark.parametrize(
    "name", ["error_map.amazon.json", "error_map.flipkart.json", "error_map.fake.json"]
)
def test_the_committed_seeds_pass_the_shape_check(name: str) -> None:
    assert error_map_seed_problems(_rows(name)) == []


def test_a_staged_row_passes_shape_and_is_refused_by_the_load_gate() -> None:
    assert error_map_seed_problems([MYNTRA_ROW]) == []
    assert ErrorMapShape.model_validate(MYNTRA_ROW).marketplace.value == "myntra"
    with pytest.raises(ValidationError, match="marketplace myntra has no adapter yet"):
        ErrorMapIn.model_validate(MYNTRA_ROW)


def test_the_load_gate_keeps_every_shape_rule() -> None:
    row = dict(_rows("error_map.amazon.json")[0])
    assert ErrorMapIn.model_validate(row)
    for bad in ({"field_hint": "not a path!!"}, {"auto_fixable": True}, {"raw_value": " x"}):
        with pytest.raises(ValidationError):
            ErrorMapIn.model_validate({**row, **bad})
        assert error_map_seed_problems([{**row, **bad}])


def _with_ref(**changes: Any) -> dict[str, Any]:
    row = copy.deepcopy(MYNTRA_ROW)
    ref = row["policy_ref"]
    for key, value in changes.items():
        if value is None:
            ref.pop(key, None)
        else:
            ref[key] = value
    return row


@pytest.mark.parametrize(
    ("row", "fragment"),
    [
        ({**MYNTRA_ROW, "policy_ref": None}, "policy_ref is required"),
        (_with_ref(source=None), "policy_ref.source"),
        (_with_ref(source="a blog"), "policy_ref.source"),
        (_with_ref(observed=None), "policy_ref.observed"),
        (_with_ref(observed="false"), "policy_ref.observed"),
        (_with_ref(doc=None), "policy_ref.doc"),
        (_with_ref(doc="http://example.com/doc"), "policy_ref.doc"),
        (_with_ref(doc="example.com/doc"), "policy_ref.doc"),
        (_with_ref(source="public-integrator-docs"), "policy_ref.note"),
        (_with_ref(observed=True, doc=None), "policy_ref.note"),
        ({**MYNTRA_ROW, "policy_ref": "https://example.com"}, "policy_ref is required"),
        ({**MYNTRA_ROW, "raw_value": "FAKE-1", "policy_ref": None}, None),
        ({**MYNTRA_ROW, "raw_value": "FAKE_X", "policy_ref": None}, None),
    ],
)
def test_policy_ref_rules(row: dict[str, Any], fragment: str | None) -> None:
    problems = error_map_seed_problems([row])
    if fragment is None:
        assert problems == []
    else:
        assert any(fragment in p for p in problems), problems
        assert all(p.startswith("row 0 (myntra/code/") for p in problems)


def test_an_observed_row_with_a_note_needs_no_doc() -> None:
    assert error_map_seed_problems([_with_ref(observed=True, doc=None, note="seen in prod")]) == []


def test_problems_never_echo_a_value() -> None:
    row = {**MYNTRA_ROW, "plain_text": "x" * 600, "field_hint": "secret value!!"}
    problems = error_map_seed_problems([row])
    assert problems and all("secret value" not in p and "xxxx" not in p for p in problems)


def test_a_non_object_row_is_a_problem_not_a_crash() -> None:
    assert error_map_seed_problems(["nope"]) == ["row 0: not an object"]


def test_the_documented_example_row_is_marked_and_matches_the_check() -> None:
    """MKT-06: the doc's example row is marked "illustrative, not a seed", passes the shape check,
    is refused by the load gate, and is in no seed file."""
    doc = (SEEDS.parents[4] / "docs" / "v2" / "ERROR-MAP-SEEDS.md").read_text(encoding="utf-8")
    assert "## Example row (illustrative, not a seed)" in doc
    block = doc.split("## Example row (illustrative, not a seed)", 1)[1]
    example = json.loads(block.split("```json", 1)[1].split("```", 1)[0])
    assert example == MYNTRA_ROW
    assert error_map_seed_problems([example]) == []
    with pytest.raises(ValidationError):
        ErrorMapIn.model_validate(example)
    for name in ("error_map.amazon.json", "error_map.flipkart.json", "error_map.fake.json"):
        assert all(r["raw_value"] != example["raw_value"] for r in _rows(name))


@pytest.mark.parametrize(
    "name", ["error_map.amazon.json", "error_map.flipkart.json", "error_map.fake.json"]
)
def test_no_seller_text_promises_a_check_by_our_team(name: str) -> None:
    """Nothing proves that somebody was told, so a seller text says what the seller can do."""
    assert [
        r["raw_value"]
        for r in _rows(name)
        if "team" in f"{r.get('plain_text') or ''} {r.get('seller_action') or ''}".lower()
    ] == []
