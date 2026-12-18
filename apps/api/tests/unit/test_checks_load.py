"""V2 M1-04: the `checks load` registry loader, with no database.

The seed (`app/db/seed_data/evaluation_checks.json`) is DOC 2.5 for Amazon and Flipkart x the 7
V1 categories at `checks_version` 1; the file is validated in full before any connection opens;
`plan_checks_load` (the pure part of the load) is idempotent, turns a weight change into a new
version that is promoted for the whole pair, never demotes, and refuses changed content under a
stored version. The SQL half is `tests/integration/test_checks_load_db.py`."""

from __future__ import annotations

import json
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app import cli
from app.db import platform_loads as pl
from app.db.platform_loads import (
    CHECKS_PATH,
    ChecksConflict,
    PairDefs,
    StoredPair,
    expand_check_file,
    load_check_file,
    pair_content,
    plan_checks_load,
)
from hypothesis import given, settings
from hypothesis import strategies as st
from mkos_schemas.health import BACKEND_OWNED_CHECKS
from pydantic import ValidationError

REPO = Path(__file__).resolve().parents[4]
V1_CATEGORIES = {
    "ethnic_wear_kurta_sets",
    "jeans",
    "shorts",
    "skirts",
    "track_pants",
    "trousers",
    "tshirts",
}
# DOC 2.4 "Hard gates": C01, C02, C03, A01, T06/S07 (claims), A06
HARD_GATES = {"A01", "A06", "C01", "C02", "C03", "S07", "T06"}
# DOC 2.5: id -> (weight, type)
DOC_CHECKS: dict[str, tuple[int, str]] = {
    "T01": (15, "judge"),
    "T02": (20, "code_judge"),
    "T03": (15, "code"),
    "T04": (15, "judge"),
    "T05": (10, "judge"),
    "T06": (10, "code"),
    "T07": (10, "code"),
    "T08": (5, "code_judge"),
    "S01": (15, "judge"),
    "S02": (20, "code"),
    "S03": (15, "judge"),
    "S04": (15, "judge"),
    "S05": (15, "code_judge"),
    "S06": (10, "code"),
    "S07": (10, "code"),
    "A01": (25, "code"),
    "A02": (10, "code"),
    "A03": (15, "code"),
    "A04": (15, "code"),
    "A05": (10, "code_judge"),
    "A06": (15, "code"),
    "A07": (5, "code"),
    "A08": (5, "code"),
    "K01": (30, "code"),
    "K02": (20, "code"),
    "K03": (15, "judge"),
    "K04": (15, "code_judge"),
    "K05": (10, "code"),
    "K06": (10, "code"),
    "C01": (30, "code"),
    "C02": (25, "code"),
    "C03": (20, "code"),
    "C04": (10, "code"),
    "C05": (15, "code"),
}
# The AI pair's checks (task split): Krishna's judge checks and Lakshya's code checks
AI_JUDGE = {"T01", "T04", "T05", "S01", "S03", "S04", "K03"}
AI_CODE_JUDGE = {"T02", "T08", "S05", "A05", "K04"}


def _seed() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(CHECKS_PATH.read_text(encoding="utf-8"))
    return data


def _write(tmp_path: Path, data: dict[str, Any]) -> Path:
    path = tmp_path / "checks.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _first_set(data: dict[str, Any]) -> dict[str, Any]:
    first: dict[str, Any] = data["sets"][0]
    return first


def _check(data: dict[str, Any], check_id: str) -> dict[str, Any]:
    return next(c for c in _first_set(data)["checks"] if c["check_id"] == check_id)


# ---- the seed is DOC 2.5 ----


def test_seed_expands_to_both_marketplaces_and_the_seven_v1_categories() -> None:
    pairs = load_check_file()
    assert len(pairs) == 14
    assert {p.marketplace for p in pairs} == {"amazon", "flipkart"}
    assert {p.category for p in pairs} == V1_CATEGORIES
    assert {p.checks_version for p in pairs} == {1}
    assert sum(len(p.dimensions) for p in pairs) == 70
    assert sum(len(p.checks) for p in pairs) == 476


def test_seed_categories_are_the_pickable_v1_templates() -> None:
    """The 7 categories are V1's template categories without lamps (switched off)."""
    templates = json.loads(
        (CHECKS_PATH.parent / "platform_templates.json").read_text(encoding="utf-8")
    )
    v1 = {(t["template"]["marketplace"], t["template"]["category"]) for t in templates}
    for pair in load_check_file():
        assert (pair.marketplace, pair.category) in v1
    assert "home_decor_lamps" not in {p.category for p in load_check_file()}


def test_seed_weights_types_and_gates_are_doc_2_5() -> None:
    for pair in load_check_file():
        dims = {d.dimension: d.weight for d in pair.dimensions}
        assert dims == {
            "T": Decimal(20),
            "S": Decimal(20),
            "A": Decimal(20),
            "K": Decimal(40),
            "C": Decimal(100),
        }
        got = {c.check_id: (int(c.weight), c.check_type) for c in pair.checks}
        assert got == DOC_CHECKS
        assert {c.check_id for c in pair.checks if c.hard_gate} == HARD_GATES
        owners = {c.check_id: c.owner_check for c in pair.checks if c.owner_check}
        assert owners == {"T07": "C03"}
        for check in pair.checks:
            assert check.severity_rule is not None and check.remediation_route is not None
            assert check.evidence_required and check.required_inputs
            assert (check.severity_rule["fail"] == "critical") == check.hard_gate
            assert check.effective_from == pair.dimensions[0].effective_from


def test_seed_k06_is_not_applicable_on_flipkart_only_by_data() -> None:
    for pair in load_check_file():
        k06 = next(c for c in pair.checks if c.check_id == "K06")
        if pair.marketplace == "flipkart":
            assert k06.applicability is not None and k06.applicability["applicable"] is False
            assert "flipkart" not in json.dumps(k06.applicability).lower()
        else:
            assert k06.applicability is None
        assert k06.weight == Decimal(10)  # the row stays; the engine leaves it out


def test_seed_marketplaces_differ_only_in_k06() -> None:
    by_key = {(p.marketplace, p.category): p for p in load_check_file()}
    for category in V1_CATEGORIES:
        amazon, flipkart = by_key["amazon", category], by_key["flipkart", category]
        assert amazon.dimensions == flipkart.dimensions
        differ = {a.check_id for a, f in zip(amazon.checks, flipkart.checks, strict=True) if a != f}
        assert differ == {"K06"}


def test_seed_built_by_matches_the_task_split() -> None:
    checks = {c["check_id"]: c for c in _first_set(_seed())["checks"]}
    assert {k for k, c in checks.items() if c["built_by"] == "backend"} == set(BACKEND_OWNED_CHECKS)
    assert {k for k, c in checks.items() if c["built_by"] == "ai_judge"} == AI_JUDGE
    assert {k for k, c in checks.items() if c["built_by"] == "ai_code_judge"} == AI_CODE_JUDGE
    ai_code = set(checks) - set(BACKEND_OWNED_CHECKS) - AI_JUDGE - AI_CODE_JUDGE
    assert {k for k, c in checks.items() if c["built_by"] == "ai_code"} == ai_code


def test_seed_agrees_with_the_golden_request() -> None:
    """The contract's golden `EvaluateRequest` uses the same weights and gates for the checks it
    carries (it carries a subset)."""
    golden = json.loads(
        (REPO / "packages/schemas/fixtures/EvaluateRequest.json").read_text(encoding="utf-8")
    )
    pair = load_check_file()[0]
    seeded = {c.check_id: c for c in pair.checks}
    for check in golden["checks"]:
        mine = seeded[check["check_id"]]
        assert Decimal(check["weight"]) == mine.weight, check["check_id"]
        assert check["check_type"] == mine.check_type, check["check_id"]
        assert check["hard_gate"] == mine.hard_gate, check["check_id"]
    golden_dims = {d["dimension"]: Decimal(d["weight"]) for d in golden["dimensions"]}
    assert golden_dims == {d.dimension: d.weight for d in pair.dimensions}


def test_seed_has_no_judge_hard_gate_and_no_secret_keys() -> None:
    for pair in load_check_file():
        assert not [c for c in pair.checks if c.hard_gate and c.check_type == "judge"]
        pl._as_request(pair)  # the contract's own cross-row rules


# ---- a bad file fails loudly, before any write ----


# Each case names the rule that refuses it (`match`), so a case cannot pass on another refusal.
# The file's objects are closed (`extra="forbid"`), so no free key from the file ever reaches the
# contract's secret-key walk: an `api_key` is refused as any unknown key is.
@pytest.mark.parametrize(
    ("mutate", "match"),
    [
        pytest.param(
            lambda d: _check(d, "T01").update(weight="16"),
            "dimension T: check weights add up to 101, not 100",
            id="dimension-not-100",
        ),
        pytest.param(
            lambda d: [
                x.update(weight="30") for x in _first_set(d)["dimensions"] if x["dimension"] == "K"
            ],
            r"content dimensions \(T S A K\) must add up to 100",
            id="content-not-100",
        ),
        pytest.param(
            lambda d: _check(d, "T01").update(
                hard_gate=True, severity_rule={"fail": "critical", "warn": "medium"}
            ),
            "T01: a judge-only check is never a hard gate",
            id="judge-hard-gate",
        ),
        pytest.param(
            lambda d: _check(d, "T03").update(built_by="backend"),
            "T03: only the contract's backend-owned checks are built_by backend",
            id="built-by",
        ),
        pytest.param(
            lambda d: _check(d, "C04").update(built_by="ai_code"),
            "C04: only the contract's backend-owned checks are built_by backend",
            id="backend-owned",
        ),
        pytest.param(
            lambda d: _check(d, "T03").update(built_by="ai_judge"),
            "T03: built_by ai_judge is not a code check",
            id="built-by-type",
        ),
        pytest.param(
            lambda d: _check(d, "T07").update(owner_check="X99"),
            "owner_check\n  String should match pattern",
            id="owner-pattern",
        ),
        pytest.param(
            lambda d: _check(d, "T07").update(owner_check="C09"),
            "T07: owner check C09 is not here",
            id="owner-absent",
        ),
        pytest.param(
            lambda d: _check(d, "T07").update(owner_check="T07"),
            "T07: a check is not its own owner check",
            id="owner-self",
        ),
        pytest.param(
            lambda d: _check(d, "T05").update(severity_rule={"fail": "critical", "warn": "low"}),
            "T05: a failure is critical exactly when the check is a hard gate",
            id="critical-without-gate",
        ),
        pytest.param(
            lambda d: _check(d, "T05").update(severity_rule={"fail": "low", "warn": "high"}),
            "a warning is never more severe than a failure",
            id="warn-worse-than-fail",
        ),
        pytest.param(
            lambda d: _check(d, "T05").update(colour="red"),
            "colour\n  Extra inputs are not permitted",
            id="unknown-key",
        ),
        pytest.param(
            lambda d: _check(d, "T05").update(applicability={"applicable": True, "api_key": "x"}),
            "applicability.api_key\n  Extra inputs are not permitted",
            id="unknown-key-in-applicability",
        ),
        pytest.param(
            lambda d: _check(d, "T05").update(remediation_route="x"),
            "remediation_route\n  Input should be 'fix_with_kuinn'",
            id="route",
        ),
        pytest.param(
            lambda d: _check(d, "T05").update(required_inputs=["mood"]),
            "required_inputs.0\n  Input should be 'title'",
            id="input",
        ),
        pytest.param(
            lambda d: _check(d, "T05").update(required_inputs=["title", "title"]),
            "T05: required_inputs must be unique",
            id="input-twice",
        ),
        pytest.param(
            lambda d: _check(d, "T05").update(weight="10.0001"),
            "no more than 3 decimal places",
            id="weight-digits",
        ),
        pytest.param(
            lambda d: _check(d, "K06").update(
                applicability_by_marketplace={"nykaa": {"applicable": False, "note": "n"}}
            ),
            "K06: applicability names an unlisted marketplace",
            id="unlisted-marketplace",
        ),
        pytest.param(
            lambda d: _check(d, "K06").update(applicability={"applicable": False}),
            r"a check that does not apply says why \(note\)",
            id="not-applicable-without-note",
        ),
        pytest.param(
            lambda d: _first_set(d).update(categories=["Bad Cat"]),
            "categories.0\n  String should match pattern",
            id="category",
        ),
        pytest.param(
            lambda d: _first_set(d).update(categories=["home_decor_lamps"]),
            "home_decor_lamps is not a health-scored registry category",
            id="category-not-scoped",  # W3C-25: the registry decides the scopes
        ),
        pytest.param(
            lambda d: _first_set(d).update(marketplaces=["ebay"]),
            "marketplaces.0\n  Input should be 'amazon'",
            id="marketplace",
        ),
        pytest.param(
            lambda d: _first_set(d).update(checks_version=0),
            "checks_version\n  Input should be greater than or equal to 1",
            id="version",
        ),
        pytest.param(
            lambda d: _first_set(d).update(effective_from="2026-12-09T00:00:00"),
            "effective_from\n  Input should have timezone info",
            id="naive-time",
        ),
        pytest.param(
            lambda d: d.update(sets=[]), "sets\n  List should have at least 1", id="no-sets"
        ),
        pytest.param(
            lambda d: _first_set(d)["checks"].append(dict(_check(d, "T01"))),
            "checks must be unique",
            id="duplicate-check",
        ),
    ],
)
def test_bad_file_is_refused(tmp_path: Path, mutate: Any, match: str) -> None:
    data = _seed()
    mutate(data)
    with pytest.raises((ValidationError, ValueError), match=match):
        load_check_file(_write(tmp_path, data))


def test_pair_listed_twice_is_refused(tmp_path: Path) -> None:
    data = _seed()
    data["sets"].append(dict(_first_set(data), categories=["tshirts"]))
    with pytest.raises(ValueError, match="listed twice"):
        load_check_file(_write(tmp_path, data))


def test_missing_or_broken_file(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_check_file(tmp_path / "absent.json")
    broken = tmp_path / "broken.json"
    broken.write_text('{"sets": [', encoding="utf-8")
    with pytest.raises(ValidationError):
        load_check_file(broken)


# ---- the plan: idempotent, versioned, never half ----


def _stored(*pairs: PairDefs, current: int | None = None) -> dict[tuple[str, str], StoredPair]:
    """The store after loading `pairs` (each key's highest version current unless given)."""
    out: dict[tuple[str, str], StoredPair] = {}
    for pair in pairs:
        have = out.get(pair.key)
        versions = dict(have.versions) if have else {}
        versions[pair.checks_version] = pair_content(pair)
        out[pair.key] = StoredPair(versions=versions, current=frozenset({current or max(versions)}))
    return out


def _bump(pair: PairDefs, version: int, **weights: str) -> PairDefs:
    """`pair` as `version`, with dimension weights changed (`K="50"`)."""
    return PairDefs(
        marketplace=pair.marketplace,
        category=pair.category,
        checks_version=version,
        dimensions=tuple(
            d.model_copy(update={"weight": Decimal(weights.get(d.dimension, d.weight))})
            for d in pair.dimensions
        ),
        checks=pair.checks,
    )


def test_first_load_inserts_and_promotes_every_pair() -> None:
    pairs = load_check_file()
    plan = plan_checks_load(pairs, {})
    assert len(plan.inserts) == 14 and not plan.unchanged
    assert {(m, c) for m, c, _v in plan.promotions} == {p.key for p in pairs}


def test_second_load_is_a_no_op() -> None:
    pairs = load_check_file()
    plan = plan_checks_load(pairs, _stored(*pairs))
    assert (plan.inserts, plan.promotions) == ((), ())
    assert len(plan.unchanged) == 14


def test_stored_numeric_scale_is_the_same_content() -> None:
    """The DB hands weights back as numeric(6, 3) (`20.000`): still the same content."""
    pair = load_check_file()[0]
    dims, checks = pair_content(pair)
    dims = {
        k: (v[0], v[1], Decimal(v[2]).quantize(Decimal("0.001")), v[3]) for k, v in dims.items()
    }
    checks = {
        k: (*v[:2], Decimal(v[2]).quantize(Decimal("0.001")), *v[3:]) for k, v in checks.items()
    }
    stored = {pair.key: StoredPair(versions={1: (dims, checks)}, current=frozenset({1}))}
    plan = plan_checks_load([pair], stored)
    assert (plan.inserts, plan.promotions, len(plan.unchanged)) == ((), (), 1)


class _StoredRows:
    """A connection whose two SELECTs return rows shaped as Postgres hands them back: weights as
    numeric(6, 3), `effective_from` in the session's zone (+05:30), the JSONB objects parsed from
    their text (with `applicable` stored), `required_inputs` as a list."""

    def __init__(self, pairs: list[PairDefs], current: int) -> None:
        from datetime import timedelta, timezone

        ist = timezone(timedelta(hours=5, minutes=30))
        self.dims: list[dict[str, Any]] = []
        self.checks: list[dict[str, Any]] = []
        for pair in pairs:
            base = {
                "marketplace": pair.marketplace,
                "category": pair.category,
                "checks_version": pair.checks_version,
                "is_current": pair.checks_version == current,
            }
            for d in pair.dimensions:
                self.dims.append(
                    {
                        **base,
                        "dimension": d.dimension,
                        "name": d.name,
                        "weight": Decimal(d.weight).quantize(Decimal("0.001")),
                        "effective_from": d.effective_from.astimezone(ist),
                    }
                )
            for c in pair.checks:
                self.checks.append(
                    {
                        **base,
                        "check_id": c.check_id,
                        "dimension": c.dimension,
                        "name": c.name,
                        "weight": Decimal(c.weight).quantize(Decimal("0.001")),
                        "check_type": c.check_type,
                        "required_inputs": list(c.required_inputs),
                        "severity_rule": json.loads(json.dumps(c.severity_rule)),
                        "hard_gate": c.hard_gate,
                        "owner_check_id": c.owner_check,
                        "evidence_required": c.evidence_required,
                        "remediation_route": c.remediation_route,
                        "applicability": (
                            None
                            if c.applicability is None
                            else json.loads(json.dumps(c.applicability))
                        ),
                        "effective_from": c.effective_from.astimezone(ist),
                    }
                )

    async def execute(self, statement: Any, *_args: Any) -> Any:
        rows = self.checks if "evaluation_checks" in str(statement) else self.dims
        return SimpleNamespace(mappings=lambda: iter(rows))


def _fractional(pair: PairDefs) -> PairDefs:
    """`pair` with weights that do not fit a binary float: T 33.333, S 6.667 (still 100)."""
    return _bump(pair, pair.checks_version, T="33.333", S="6.667")


@pytest.mark.parametrize("shape", ["seed", "fractional"])
async def test_stored_rows_as_postgres_returns_them_are_the_same_content(shape: str) -> None:
    """The reload no-op through `_stored_pairs` itself, on DB-shaped rows: nothing to insert,
    nothing to promote, every pair unchanged (a false conflict here would refuse every rerun)."""
    pairs = load_check_file()
    if shape == "fractional":
        pairs = [_fractional(p) for p in pairs]
    conn = _StoredRows(pairs, current=1)
    stored = await pl._stored_pairs(conn, sorted({p.key for p in pairs}))  # type: ignore[arg-type]
    assert all(s.current == {1} for s in stored.values()) and len(stored) == 14
    assert any(
        c.applicability is not None and c.applicability.get("applicable") is True
        for p in pairs
        for c in p.checks
    )  # the stored default is part of the compared content
    plan = plan_checks_load(pairs, stored)
    assert (plan.inserts, plan.promotions, len(plan.unchanged)) == ((), (), 14)


def _edit_check(pair: PairDefs, check_id: str, **update: Any) -> PairDefs:
    return PairDefs(
        marketplace=pair.marketplace,
        category=pair.category,
        checks_version=pair.checks_version,
        dimensions=pair.dimensions,
        checks=tuple(
            c.model_copy(update=update) if c.check_id == check_id else c for c in pair.checks
        ),
    )


@pytest.mark.parametrize(
    "edit",
    [
        pytest.param(
            lambda p: _edit_check(p, "T01", severity_rule={"fail": "medium", "warn": "low"}),
            id="severity-rule-only",
        ),
        pytest.param(
            lambda p: _edit_check(p, "C01", applicability={"applicable": True}),
            id="applicability-only",
        ),
        pytest.param(
            lambda p: _edit_check(p, "K01", required_inputs=["title"]), id="required-inputs-only"
        ),
        pytest.param(
            lambda p: PairDefs(
                marketplace=p.marketplace,
                category=p.category,
                checks_version=p.checks_version,
                dimensions=p.dimensions,
                checks=tuple(c for c in p.checks if c.check_id != "K06"),
            ),
            id="check-dropped",
        ),
    ],
)
def test_any_edit_under_a_stored_version_is_refused(edit: Any) -> None:
    v1 = load_check_file()[0]
    with pytest.raises(ChecksConflict, match=f"{v1.marketplace}/{v1.category} v1"):
        plan_checks_load([edit(v1)], _stored(v1))


def test_weight_change_loads_as_version_2_and_promotes_the_pair() -> None:
    v1 = load_check_file()[0]
    v2 = _bump(v1, 2, T="10", K="50")
    plan = plan_checks_load([v1, v2], _stored(v1))
    assert plan.inserts == (v2,) and plan.unchanged == (v1,)
    assert plan.promotions == ((v1.marketplace, v1.category, 2),)


def test_changed_content_under_a_stored_version_is_refused() -> None:
    v1 = load_check_file()[0]
    edited = _bump(v1, 1, T="10", K="50")
    with pytest.raises(ChecksConflict) as refused:
        plan_checks_load([edited], _stored(v1))
    assert refused.value.key == f"{v1.marketplace}/{v1.category} v1"


def test_a_lower_version_never_demotes_the_current_one() -> None:
    v1 = load_check_file()[0]
    v2 = _bump(v1, 2, K="50", T="10")
    plan = plan_checks_load([v1], _stored(v1, v2))
    assert (plan.inserts, plan.promotions) == ((), ())


def test_a_new_lower_version_is_inserted_but_never_current() -> None:
    """v2 arrives while v3 is current: it is stored, and v3 stays the current version."""
    v1 = load_check_file()[0]
    v2, v3 = _bump(v1, 2, K="50", T="10"), _bump(v1, 3, K="45", T="15")
    plan = plan_checks_load([v2], _stored(v1, v3))
    assert plan.inserts == (v2,) and plan.promotions == ()


def test_a_stored_pair_with_nothing_current_is_promoted() -> None:
    v1 = load_check_file()[0]
    stored = {v1.key: StoredPair(versions={1: pair_content(v1)}, current=frozenset())}
    plan = plan_checks_load([v1], stored)
    assert plan.promotions == ((v1.marketplace, v1.category, 1),) and not plan.inserts


def _apply(
    stored: dict[tuple[str, str], StoredPair], pairs: list[PairDefs]
) -> dict[tuple[str, str], StoredPair]:
    plan = plan_checks_load(pairs, stored)
    out = dict(stored)
    for pair in plan.inserts:
        have = out.get(pair.key)
        versions = dict(have.versions) if have else {}
        versions[pair.checks_version] = pair_content(pair)
        out[pair.key] = StoredPair(versions, have.current if have else frozenset())
    for marketplace, category, version in plan.promotions:
        key = (marketplace, category)
        out[key] = StoredPair(out[key].versions, frozenset({version}))
    return out


@settings(max_examples=40, deadline=None)
@given(
    versions=st.lists(st.integers(min_value=1, max_value=6), min_size=1, max_size=4, unique=True),
    reload=st.booleans(),
)
def test_property_load_then_reload_is_a_no_op_and_current_is_the_highest(
    versions: list[int], reload: bool
) -> None:
    """Any set of versions of one pair (same weights per version number): after one load the
    highest is the only current version, and the same file again plans nothing."""
    base = load_check_file()[0]
    pairs = [_bump(base, v, K=str(40 + v - 1), T=str(20 - v + 1)) for v in sorted(versions)]
    state = _apply({}, pairs)
    assert state[base.key].current == {max(versions)}
    if reload:
        again = plan_checks_load(pairs, state)
        assert (again.inserts, again.promotions) == ((), ())


def _version(base: PairDefs, v: int) -> PairDefs:
    """Version `v` of one pair: its own weights, so two versions never share content."""
    return _bump(base, v, K=str(40 + v - 1), T=str(20 - v + 1))


@settings(max_examples=60, deadline=None)
@given(
    loads=st.lists(
        st.lists(st.integers(min_value=1, max_value=6), min_size=1, max_size=3, unique=True),
        min_size=1,
        max_size=5,
    ),
    edited=st.integers(min_value=1, max_value=6),
)
def test_property_any_sequence_of_loads(loads: list[list[int]], edited: int) -> None:
    """Loads of one pair in any order (v1, then v3, then v2, then a reload ...): every version is
    inserted once, the current version is always the highest loaded so far, a rerun plans
    nothing, and an edited stored version is refused without changing the store."""
    base = load_check_file()[0]
    state: dict[tuple[str, str], StoredPair] = {}
    inserted: list[int] = []
    seen: set[int] = set()
    for versions in loads:
        pairs = [_version(base, v) for v in versions]
        plan = plan_checks_load(pairs, state)
        inserted += [p.checks_version for p in plan.inserts]
        state = _apply(state, pairs)
        seen |= set(versions)
        assert state[base.key].current == {max(seen)}
        again = plan_checks_load(pairs, state)
        assert (again.inserts, again.promotions) == ((), ())
    assert sorted(inserted) == sorted(seen)  # never inserted twice
    if edited in seen:
        with pytest.raises(ChecksConflict):
            plan_checks_load([_bump(_version(base, edited), edited, A="15", K="45")], state)


# ---- the SQL half's order, on a recording connection ----


class _Recorder:
    def __init__(self) -> None:
        self.sql: list[str] = []
        self.params: list[Any] = []

    async def execute(self, statement: Any, *args: Any) -> Any:
        self.sql.append(str(statement))
        self.params.append(args[0] if args else None)
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: []),
            mappings=lambda: iter(()),
        )

    async def run_sync(self, _fn: Any) -> None:
        self.sql.append("ROLE migrator")
        self.params.append(None)


async def test_load_writes_dimensions_then_checks_then_moves_the_whole_pair() -> None:
    pairs = load_check_file()[:1]
    conn = _Recorder()
    counts = await pl.load_check_rows(conn, pairs)  # type: ignore[arg-type]
    assert (counts.inserted, counts.unchanged, counts.promoted) == (1, 0, 1)
    assert conn.sql[0] == "ROLE migrator"
    kinds = [s.split()[0] + " " + _table(s) for s in conn.sql]
    assert any("pg_advisory_xact_lock" in s for s in conn.sql[:3])
    writes = [k for k in kinds if k.split()[0] in ("INSERT", "UPDATE")]
    assert writes == [
        "INSERT evaluation_dimensions",
        "INSERT evaluation_checks",
        "UPDATE evaluation_checks",  # every current check of the pair off
        "UPDATE evaluation_dimensions",  # every current dimension off
        "UPDATE evaluation_dimensions",  # the version's dimensions on
        "UPDATE evaluation_checks",  # the version's checks on
    ]
    assert "audit(" in conn.sql[-1]


async def test_a_missing_json_object_is_bound_as_sql_null() -> None:
    """`applicability` and `severity_rule` are JSONB with `none_as_null` off: a Python None would
    bind as JSON `null`, which `ck_evaluation_checks_applicability` (jsonb_typeof = 'object')
    refuses. The loader binds SQL NULL instead, and an object as an object."""
    from app.db.models.listing_health import EvaluationCheck
    from sqlalchemy.dialects import postgresql

    conn = _Recorder()
    await pl.load_check_rows(conn, load_check_file()[:1])  # type: ignore[arg-type]
    rows = next(
        p
        for s, p in zip(conn.sql, conn.params, strict=True)
        if s.startswith("INSERT INTO evaluation_checks")
    )
    dialect = postgresql.psycopg.dialect()  # type: ignore[no-untyped-call]
    seen = set()
    for row in rows:
        for column in ("applicability", "severity_rule"):
            bind = EvaluationCheck.__table__.c[column].type.bind_processor(dialect)
            bound = bind(row[column]) if bind else row[column]
            if bound is None:
                seen.add(f"{column}:sql-null")
            else:
                assert isinstance(json.loads(bound), dict), (row["check_id"], column, bound)
                seen.add(f"{column}:object")
    assert seen == {"applicability:sql-null", "applicability:object", "severity_rule:object"}


def _table(sql: str) -> str:
    for name in ("evaluation_dimensions", "evaluation_checks"):
        if name in sql:
            return name
    return ""


# ---- the CLI ----


@pytest.fixture
def migrator_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core import config

    monkeypatch.setattr(
        config,
        "get_settings",
        lambda: SimpleNamespace(alembic_database_url="postgresql+psycopg://m@localhost:1/x"),
    )
    yield


def _no_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlalchemy.ext.asyncio as sa_async

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a connection was opened")

    monkeypatch.setattr(sa_async, "create_async_engine", refuse)


def test_cli_checks_load_defaults_to_the_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Path] = []

    async def fake(path: Path) -> int:
        seen.append(path)
        return 0

    monkeypatch.setattr(cli, "run_checks_load", fake)
    assert cli.main(["checks", "load"]) == 0
    assert seen == [cli.CHECKS_PATH] and cli.CHECKS_PATH == CHECKS_PATH
    assert CHECKS_PATH.is_file()


def test_cli_checks_load_missing_file_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["checks", "load", "--file", str(tmp_path / "absent.json")]) == 2
    assert capsys.readouterr().err == "checks load: no such file\n"


async def test_cli_invalid_file_exit_1_before_any_connection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    migrator_url: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _no_engine(monkeypatch)
    data = _seed()
    _check(data, "T01").update(weight="99")
    assert await cli.run_checks_load(_write(tmp_path, data)) == 1
    assert capsys.readouterr().err == (
        "checks load: invalid file (ValidationError); nothing was written\n"
        "  sets.0: Value error, dimension T: check weights add up to 184, not 100\n"
    )


async def test_cli_invalid_file_lists_at_most_ten_places(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    migrator_url: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _no_engine(monkeypatch)
    data = _seed()
    for check in _first_set(data)["checks"]:
        check["remediation_route"] = "secret-value"
    assert await cli.run_checks_load(_write(tmp_path, data)) == 1
    err = capsys.readouterr().err.splitlines()
    assert err[1] == "  sets.0.checks.0.remediation_route: Input should be " + (
        "'fix_with_kuinn', 'ask_seller', 'reclassify', 'seller_edit' or 'marketplace_action'"
    )
    assert len(err) == 12 and err[-1] == "  ... 24 more"
    assert "secret-value" not in "\n".join(err)  # the location and rule, never the value


async def test_cli_pair_listed_twice_names_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    migrator_url: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _no_engine(monkeypatch)
    data = _seed()
    data["sets"].append(dict(_first_set(data), categories=["tshirts"]))
    assert await cli.run_checks_load(_write(tmp_path, data)) == 1
    assert capsys.readouterr().err == (
        "checks load: invalid file (ValueError); nothing was written\n"
        "  amazon/tshirts v1 is listed twice\n"
    )


async def test_cli_unreadable_file_is_a_failure_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, migrator_url: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A mounted file the job cannot read passes `is_file()` and then fails to open."""
    _no_engine(monkeypatch)

    def unreadable(_path: Path) -> Any:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(pl, "load_check_file", unreadable)
    assert await cli.run_checks_load(CHECKS_PATH) == 1
    assert capsys.readouterr().err == "checks load: failed (PermissionError)\n"


async def test_cli_an_error_during_the_load_is_not_an_invalid_file(
    monkeypatch: pytest.MonkeyPatch, migrator_url: None, capsys: pytest.CaptureFixture[str]
) -> None:
    """A ValueError raised by the database phase (a driver adapting a value) is a failed load,
    named by its class only, not a file the operator must fix."""

    async def broken(_url: str, _pairs: Any) -> Any:
        raise ValueError("adapting a value failed: details")

    monkeypatch.setattr(cli, "_checks_load", broken)
    assert await cli.run_checks_load(CHECKS_PATH) == 1
    assert capsys.readouterr().err == "checks load: failed (ValueError)\n"


async def test_cli_conflict_exit_1_names_the_pair(
    monkeypatch: pytest.MonkeyPatch, migrator_url: None, capsys: pytest.CaptureFixture[str]
) -> None:
    async def refused(_url: str, _pairs: Any) -> Any:
        raise ChecksConflict("amazon", "tshirts", 1)

    monkeypatch.setattr(cli, "_checks_load", refused)
    assert await cli.run_checks_load(CHECKS_PATH) == 1
    assert capsys.readouterr().err == (
        "checks load: refused: amazon/tshirts v1 already holds other content; bump "
        "checks_version (nothing was written)\n"
    )


async def test_cli_ok_line(
    monkeypatch: pytest.MonkeyPatch, migrator_url: None, capsys: pytest.CaptureFixture[str]
) -> None:
    async def loaded(_url: str, _pairs: Any) -> tuple[int, int, int]:
        return 14, 0, 14

    monkeypatch.setattr(cli, "_checks_load", loaded)
    assert await cli.run_checks_load(CHECKS_PATH) == 0
    assert capsys.readouterr().out == "checks load: ok (14 inserted, 0 unchanged, 14 promoted)\n"


async def test_cli_needs_the_migrator_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.core import config

    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(alembic_database_url=None))
    assert await cli.run_checks_load(CHECKS_PATH) == 1
    assert "ALEMBIC_DATABASE_URL is required" in capsys.readouterr().err


def test_expand_is_deterministic() -> None:
    data = pl.CheckFile.model_validate_json(CHECKS_PATH.read_bytes())
    assert expand_check_file(data) == expand_check_file(data)


def test_checks_load_runs_last_in_the_migrate_job() -> None:
    """The engine pin release (V2-DECISIONS 43) loads the check registry on every deploy, after
    the capability matrix; the load is idempotent and versioned, so a rerun writes nothing."""
    entrypoint = (REPO / "apps/api/docker-entrypoint.sh").read_text(encoding="utf-8")
    assert "    python -m app.cli capabilities load\n" in entrypoint
    assert "    exec python -m app.cli checks load\n" in entrypoint
    assert entrypoint.index("capabilities load") < entrypoint.index("checks load")
    assert 'exec python "$@"' in entrypoint  # the `shell` role for a one-off --file load


def test_seed_routes_agree_with_the_fix_service() -> None:
    """`remediation_route` says what Fix with Kuinn does with the check (`FIX_ROUTES`)."""
    from app.services.auto_fix.policy import Route
    from app.services.listing_health.fix_routes import FIX_ROUTES

    expected = {
        "fix_with_kuinn": Route.AI_FIELD,
        "ask_seller": Route.ASK,
        "reclassify": Route.ASK,
        "seller_edit": None,
        "marketplace_action": None,
    }
    for check in load_check_file()[0].checks:
        routing = FIX_ROUTES[check.check_id]
        assert check.remediation_route is not None
        got = None if routing is None else routing.route
        assert got == expected[check.remediation_route], check.check_id


# ---- a weight change by file, end to end through the CLI, on an in-memory store ----
# The Done-when of M1-04 ("a weight change loads as checks_version 2 without a deploy"), as
# `deploy.sh checks load --file` runs it: the real `cli.main` -> `run_checks_load` ->
# `load_check_rows` (its SELECTs, INSERTs and UPDATEs), with only the engine swapped for a store
# that keeps the rows as Postgres would (weights as numeric(6, 3), SQL NULL for a missing JSON
# object). The same load on Postgres is `tests/integration/test_checks_load_db.py`.


class _MemoryConnection:
    def __init__(self, tables: dict[str, list[dict[str, Any]]]) -> None:
        self.tables = tables

    async def run_sync(self, _fn: Any) -> None:
        return None

    async def execute(self, statement: Any, *args: Any) -> Any:
        from sqlalchemy.sql import Insert, Select, Update
        from sqlalchemy.sql.elements import Null

        if isinstance(statement, Select):
            rows = self.tables[_table(str(statement))]
            return SimpleNamespace(mappings=lambda: iter([dict(r) for r in rows]))
        if isinstance(statement, Insert):
            for row in args[0]:
                table = self.tables[_table(str(statement))]
                stored = {k: (None if isinstance(v, Null) else v) for k, v in row.items()}
                stored["weight"] = Decimal(str(row["weight"])).quantize(Decimal("0.001"))
                stored["id"] = f"{_table(str(statement))}-{len(table)}"
                table.append(stored)
            return SimpleNamespace()
        if isinstance(statement, Update):
            params = statement.compile().params
            hit = []
            for row in self.tables[_table(str(statement))]:
                if (row["marketplace"], row["category"]) != (
                    params["marketplace_1"],
                    params["category_1"],
                ):
                    continue
                if "checks_version_1" in params:
                    if row["checks_version"] != params["checks_version_1"]:
                        continue
                elif not row["is_current"]:
                    continue
                row["is_current"] = params["is_current"]
                hit.append(row["id"])
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: hit))
        return SimpleNamespace()  # SET LOCAL, the advisory lock, the audit rows


class _MemoryEngine:
    """One transaction per `begin()`: the store is restored when the block raises."""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            "evaluation_dimensions": [],
            "evaluation_checks": [],
        }

    def begin(self) -> Any:
        import contextlib
        import copy

        @contextlib.asynccontextmanager
        async def transaction() -> Any:
            saved = copy.deepcopy(self.tables)
            try:
                yield _MemoryConnection(self.tables)
            except BaseException:
                self.tables.clear()
                self.tables.update(saved)
                raise

        return transaction()

    async def dispose(self) -> None:
        return None

    def current(self, table: str = "evaluation_dimensions") -> dict[tuple[str, str], set[int]]:
        out: dict[tuple[str, str], set[int]] = {}
        for row in self.tables[table]:
            if row["is_current"]:
                out.setdefault((row["marketplace"], row["category"]), set()).add(
                    row["checks_version"]
                )
        return out


@pytest.fixture
def memory_db(monkeypatch: pytest.MonkeyPatch, migrator_url: None) -> _MemoryEngine:
    import sqlalchemy.ext.asyncio as sa_async

    engine = _MemoryEngine()
    monkeypatch.setattr(sa_async, "create_async_engine", lambda *_a, **_k: engine)
    return engine


def _version_2_file(tmp_path: Path, **weights: str) -> Path:
    """The seed as the operator edits it: `checks_version` 2 and new dimension weights."""
    data = _seed()
    first = _first_set(data)
    first["checks_version"] = 2
    for dimension in first["dimensions"]:
        dimension["weight"] = weights.get(dimension["dimension"], dimension["weight"])
    path = tmp_path / "evaluation_checks.v2.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _cli_load(capsys: pytest.CaptureFixture[str], *flags: str) -> tuple[int, str]:
    code = cli.main(["checks", "load", *flags])
    captured = capsys.readouterr()
    return code, (captured.out + captured.err).strip()


def test_weight_change_file_loads_as_version_2_then_is_a_no_op(
    tmp_path: Path, memory_db: _MemoryEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    pairs = {p.key for p in load_check_file()}
    # the migrate job's seed load on the last deploy
    assert _cli_load(capsys) == (0, "checks load: ok (14 inserted, 0 unchanged, 14 promoted)")
    assert memory_db.current() == {key: {1} for key in pairs}

    # the one-off job: a weight change, as a file, with no new image
    v2 = _version_2_file(tmp_path, T="15", K="45")
    assert _cli_load(capsys, f"--file={v2}") == (
        0,
        "checks load: ok (14 inserted, 0 unchanged, 14 promoted)",
    )
    for table in ("evaluation_dimensions", "evaluation_checks"):
        assert memory_db.current(table) == {key: {2} for key in pairs}, table
    weights = {
        (r["dimension"], r["checks_version"]): r["weight"]
        for r in memory_db.tables["evaluation_dimensions"]
        if (r["marketplace"], r["category"]) == ("amazon", "tshirts")
    }
    assert weights[("T", 1)] == Decimal("20") and weights[("T", 2)] == Decimal("15")
    assert weights[("K", 1)] == Decimal("40") and weights[("K", 2)] == Decimal("45")
    rows = {t: len(r) for t, r in memory_db.tables.items()}

    # the same file again, and the next deploy's seed load (v1): nothing written, v2 stays
    for flags in ((f"--file={v2}",), ()):
        assert _cli_load(capsys, *flags) == (
            0,
            "checks load: ok (0 inserted, 14 unchanged, 0 promoted)",
        )
        assert {t: len(r) for t, r in memory_db.tables.items()} == rows
        assert memory_db.current() == {key: {2} for key in pairs}

    # other weights under the stored v2: refused, nothing written
    clash = _version_2_file(tmp_path, T="10", K="50")
    code, line = _cli_load(capsys, f"--file={clash}")
    assert code == 1 and line.startswith("checks load: refused: amazon/ethnic_wear_kurta_sets v2")
    assert {t: len(r) for t, r in memory_db.tables.items()} == rows
    assert memory_db.current() == {key: {2} for key in pairs}


def test_a_file_for_one_category_moves_only_its_pairs(
    tmp_path: Path, memory_db: _MemoryEngine, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file may list only the pairs that change; every other pair keeps its current version."""
    assert _cli_load(capsys)[0] == 0
    data = json.loads(_version_2_file(tmp_path, A="25", K="35").read_text(encoding="utf-8"))
    _first_set(data).update(categories=["tshirts"])
    one = tmp_path / "tshirts.json"
    one.write_text(json.dumps(data), encoding="utf-8")
    assert _cli_load(capsys, "--file", str(one)) == (
        0,
        "checks load: ok (2 inserted, 0 unchanged, 2 promoted)",
    )
    current = memory_db.current()
    assert current.pop(("amazon", "tshirts")) == current.pop(("flipkart", "tshirts")) == {2}
    assert len(current) == 12 and all(v == {1} for v in current.values())


# ---- W3C-25: the scopes come from the registry ----


def _registry_with(**row: Any) -> Any:
    """The shipped registry plus one row copied from tshirts with `row` changes."""
    import copy

    from app.core import category_registry as cr

    data = json.loads(cr.REGISTRY_PATH.read_text(encoding="utf-8"))
    extra = copy.deepcopy(next(r for r in data["categories"] if r["slug"] == "tshirts"))
    extra.update(slug="probe_scoped", label="Probe scoped", sku_code="PSC", rule_index=95, **row)
    data["categories"].append(extra)
    return cr.parse(data)


def test_first_registry_scoped_load_is_todays_14_pairs() -> None:
    """The first load after W3C-25 is a no-op: the same 14 pairs as the hand-listed seed."""
    from app.core.category_registry import registry
    from app.db.platform_loads import seed_scopes

    assert len(seed_scopes(registry())) == 7
    assert len(load_check_file()) == 14
    assert {p.category for p in load_check_file()} == V1_CATEGORIES


def test_a_new_health_scored_row_adds_its_pairs() -> None:
    reg = _registry_with(health_scored=True)
    pairs = load_check_file(reg=reg)
    assert len(pairs) == 16
    assert {p.marketplace for p in pairs if p.category == "probe_scoped"} == {"amazon", "flipkart"}
    # the new pairs are inserted by a load over today's stored pairs; nothing else changes
    stored = load_check_file()
    plan = plan_checks_load(pairs, _stored(*stored))
    assert len(plan.unchanged) == 14
    assert {(p.marketplace, p.category) for p in plan.inserts} == {
        ("amazon", "probe_scoped"),
        ("flipkart", "probe_scoped"),
    }


def test_a_switch_gated_row_not_health_scored_adds_none() -> None:
    reg = _registry_with(health_scored=False, switch="new_categories_enabled")
    assert len(load_check_file(reg=reg)) == 14


def test_guard_must_fail_lamps_health_scored_adds_two() -> None:
    from app.core import category_registry as cr

    data = json.loads(cr.REGISTRY_PATH.read_text(encoding="utf-8"))
    for r in data["categories"]:
        if r["slug"] == "home_decor_lamps":
            r["health_scored"] = True
    assert len(load_check_file(reg=cr.parse(data))) == 16
