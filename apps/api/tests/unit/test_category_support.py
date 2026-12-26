"""W3C-18: the pure support resolver (`app/core/category_support.py`).

`available` only with a released pack; publish only at `live_tested`; `unknown` (and a cell or
category the matrix does not name) gives `unsupported`. One function, no marketplace branch:
every marketplace goes through the same lines. Today, on the shipped data, nothing can publish
by its support level and the V1 categories draft and score."""

from __future__ import annotations

import ast
import itertools
from pathlib import Path
from typing import Any

import pytest
from app.core import category_registry as cr
from app.core import category_support as cs
from app.core.category_support import NOTHING, Support, resolve
from app.core.support_levels import CategoryLevels, cell, support_levels
from mkos_schemas.enums import Marketplace

MARKETPLACES = [m.value for m in Marketplace]


def levels(availability: str = "draft", **support: str) -> CategoryLevels:
    cells = dict.fromkeys(MARKETPLACES, "unsupported") | support
    return CategoryLevels(id="probe_tees", availability=availability, support=cells)  # type: ignore[arg-type]


AVAILABILITY_CASES = [
    # (matrix availability, registry row, released pack) -> availability
    ("available", True, True, "available"),
    ("available", True, False, "draft"),
    ("available", False, True, "not_available"),  # W3C-11: no row, no template to score
    ("available", False, False, "not_available"),
    ("draft", True, True, "draft"),
    ("draft", True, False, "draft"),
    ("draft", False, True, "not_available"),
    ("draft", False, False, "not_available"),
    ("not_available", True, True, "not_available"),
    ("unknown", True, True, "not_available"),
]


@pytest.mark.parametrize(("matrix", "has_row", "released", "expected"), AVAILABILITY_CASES)
def test_availability(matrix: str, has_row: bool, released: bool, expected: str) -> None:
    got = resolve(
        levels(matrix, amazon="live_tested"), "amazon", has_row=has_row, released=released
    )
    assert got.availability == expected
    assert got.can_draft_score is (expected != "not_available")
    if expected == "not_available":
        assert got == NOTHING


@pytest.mark.parametrize(
    "level",
    [
        "unsupported",
        "limited",
        "api_validated",
        "schema_validated",
        "sandbox_tested",
        "live_tested",
    ],
)
@pytest.mark.parametrize("availability", ["draft", "available"])
def test_publish_only_at_live_tested(level: str, availability: str) -> None:
    got = resolve(levels(availability, amazon=level), "amazon", has_row=True, released=True)
    assert got == Support(availability, level, can_draft_score=True, can_publish=level == "live_tested")  # type: ignore[arg-type]


def test_unknown_gives_unsupported() -> None:
    got = resolve(levels("draft", amazon="unknown"), "amazon", has_row=True, released=False)
    assert got == Support("draft", "unsupported", can_draft_score=True, can_publish=False)
    assert resolve(None, "amazon", has_row=True, released=True) == NOTHING
    assert resolve(levels("draft"), "etsy", has_row=True, released=True).support_level == (
        "unsupported"
    )


def test_not_available_never_carries_a_level() -> None:
    got = resolve(
        levels("not_available", amazon="live_tested"), "amazon", has_row=True, released=True
    )
    assert got == NOTHING


@pytest.mark.parametrize("marketplace", MARKETPLACES)
def test_every_marketplace_goes_through_the_same_rule(marketplace: str) -> None:
    for level in ("live_tested", "api_validated", "unknown"):
        got = resolve(
            levels("draft", **{marketplace: level}), marketplace, has_row=True, released=False
        )
        assert got.can_publish is (level == "live_tested")


def test_one_function_and_no_marketplace_branch() -> None:
    source = Path(cs.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant)}
    assert not names & set(MARKETPLACES)
    public = [
        n.name for n in tree.body if isinstance(n, ast.FunctionDef) and not n.name.startswith("_")
    ]
    # one resolver; W3C-19 adds the send-state mapping beside it
    assert public == ["resolve", "needs_definition", "awaits_definition", "allowed_actions"]


def _today() -> dict[tuple[str, str], Support]:
    reg, table = cr.registry(), support_levels()
    slugs = {c.id for c in table.categories} | {r.slug for r in cr.rows(reg)}
    return {
        (slug, mp): resolve(
            cell(table, slug), mp, has_row=cr.row(reg, slug) is not None, released=False
        )
        for slug, mp in itertools.product(sorted(slugs), MARKETPLACES)
    }


def test_today_nothing_publishes_by_its_level_and_the_v1_categories_draft() -> None:
    today = _today()
    assert (
        len(today) == 18 * 5
    )  # 16 matrix rows plus home_decor_lamps and other_clothing (registry only)
    assert not any(s.can_publish for s in today.values())
    drafted = {slug for (slug, _mp), s in today.items() if s.can_draft_score}
    assert drafted == {
        "tshirts", "ethnic_wear_kurta_sets", "jeans", "trousers", "track_pants", "shorts", "skirts"
    }  # fmt: skip
    assert today["tshirts", "amazon"] == Support("draft", "api_validated", True, False)
    assert today["ethnic_wear_kurta_sets", "amazon"] == Support(
        "draft", "api_validated", True, False
    )
    assert today["jeans", "amazon"] == Support("draft", "unsupported", True, False)  # unknown
    assert today["shirts", "amazon"] == NOTHING and today["home_decor_lamps", "amazon"] == NOTHING
    assert today["other_clothing", "amazon"] == today["other_clothing", "flipkart"] == NOTHING


def test_the_resolver_imports_only_the_contract_and_the_runtime_table() -> None:
    tree = ast.parse(Path(cs.__file__).read_text(encoding="utf-8"))
    modules: set[Any] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            modules.add(node.module)
        elif isinstance(node, ast.Import):
            modules |= {a.name for a in node.names}
    assert modules <= {
        "__future__", "dataclasses", "typing", "mkos_schemas.marketplace_config",
        "app.core.support_levels", "app.core.category_registry",
    }  # fmt: skip
