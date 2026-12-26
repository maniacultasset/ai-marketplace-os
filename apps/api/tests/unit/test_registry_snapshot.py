"""W3C-02: today's category outputs stay byte-identical through the registry refactor.

The golden (`tests/fixtures/registry/category_outputs.json`) was written once on unchanged code
by `tests/unit/registry_snapshot.py`; any drift in a label, group, switch, HSN, SKU code, package
range, size profile, honesty word, style check, adapter constant, offer, template or RuleSet fails
here and names the path that moved.
"""

from __future__ import annotations

import copy
import json
from typing import Any

from tests.unit.registry_snapshot import GOLDEN, render, text

SECTIONS = (
    "slugs",
    "per_slug",
    "constants",
    "honesty",
    "seller_facts.style_value",
    "requirements.needs_for",
    "amazon.ptd_guard_without_definition",
    "category_gate",
    "catalog_categories",
    "generated",
)
TODAY = (
    "ethnic_wear_kurta_sets",
    "tshirts",
    "home_decor_lamps",
    "jeans",
    "trousers",
    "track_pants",
    "shorts",
    "skirts",
    "other_clothing",
)


def drift(expected: Any, actual: Any, path: str = "$") -> list[str]:
    """The paths where `actual` differs from `expected` (dict keys and list items, in order)."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        if list(expected) != list(actual):
            return [f"{path} keys"]
        return [p for k in expected for p in drift(expected[k], actual[k], f"{path}.{k}")]
    if isinstance(expected, list) and isinstance(actual, list):
        if len(expected) != len(actual):
            return [f"{path} length"]
        return [
            p
            for i, (e, a) in enumerate(zip(expected, actual, strict=True))
            for p in drift(e, a, f"{path}[{i}]")
        ]
    return [] if expected == actual and type(expected) is type(actual) else [path]


def test_outputs_equal_the_golden_byte_for_byte() -> None:
    golden = GOLDEN.read_text(encoding="utf-8")
    now = text()
    if now != golden:
        moved = drift(json.loads(golden), json.loads(now))
        raise AssertionError(f"category outputs drifted at {moved[:20] or ['(formatting)']}")


def test_snapshot_covers_every_category_handled_today() -> None:
    snap = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert tuple(snap) == SECTIONS
    assert tuple(snap["slugs"]) == TODAY
    assert set(TODAY) <= set(snap["per_slug"])
    assert set(snap["amazon.ptd_guard_without_definition"]) == set(TODAY)
    assert {k.split(":")[1] for k in snap["seller_facts.style_value"]} == set(TODAY)
    assert len(snap["generated"]["templates"]) == 18
    assert len(snap["generated"]["rule_sets"]) == 18


def test_guard_must_fail_one_hsn_changed_is_named() -> None:
    snap = render()
    changed = copy.deepcopy(snap)
    changed["per_slug"]["jeans"]["hsn"]["value"] = "6204"
    changed["constants"]["hsn_suggest.HSN_BY_CATEGORY"]["jeans"] = "6204"
    assert drift(snap, changed) == [
        "$.per_slug.jeans.hsn.value",
        "$.constants.hsn_suggest.HSN_BY_CATEGORY.jeans",
    ]


def test_guard_must_fail_word_order_is_pinned() -> None:
    snap = render()
    changed = copy.deepcopy(snap)
    words = changed["honesty"]["GROUP_WORDS"]
    words[0], words[1] = words[1], words[0]
    assert drift(snap, changed)[0].startswith("$.honesty.GROUP_WORDS[0]")
