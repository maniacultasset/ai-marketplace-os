"""W3C-11 (PLAN AC9): every registry row is complete on both marketplaces, and the launch matrix
claims no availability the registry and the category packs cannot back.

The checks are `tests/unit/registry_meta.py`; the DB leg is `tests/integration/test_platform_load.py`
(it loads the generated files)."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from typing import Any

import pytest
from app.core import category_registry as cr
from app.services.category_pack_index import released_slugs
from tests.unit.registry_meta import (
    availability_problems,
    committed_rule_sets,
    committed_templates,
    matrix,
    problems,
)

SHIPPED: dict[str, Any] = json.loads(cr.REGISTRY_PATH.read_text("utf-8"))
# W3C-13: the slugs with a released pack in effect now, from the shipped pack index and its lock
# (the seven of engine 0.13.0).
RELEASED: frozenset[str] = released_slugs(datetime.now(UTC))


def _reg(mutate: Any) -> cr.Registry:
    data = copy.deepcopy(SHIPPED)
    mutate(data)
    return cr.parse(data)


def test_every_row_is_complete_on_both_marketplaces() -> None:
    assert problems(cr.registry(), committed_templates(), committed_rule_sets()) == []


def test_kurta_rule_set_matches_only_the_union_with_the_required_specs() -> None:
    """Amazon apparel requires `style` through its spec only, so `required_attributes` alone
    would fail the RuleSet check (guard-must-fail for `template_required`)."""
    templates = dict(committed_templates())
    product_type, version, required = templates["amazon", "ethnic_wear_kurta_sets"]
    assert "style" in required
    templates["amazon", "ethnic_wear_kurta_sets"] = (product_type, version, required - {"style"})
    assert problems(cr.registry(), templates, committed_rule_sets()) == [
        "ethnic_wear_kurta_sets: amazon RuleSet requires ['color', 'fabric_type', 'style'], "
        "the template ['color', 'fabric_type']"
    ]


def _probe_row(data: dict[str, Any]) -> None:
    row = copy.deepcopy(data["categories"][1])
    row.update(slug="probe_tees", label="Probe tees", sku_code="PRB", rule_index=99)
    data["categories"].append(row)


def test_guard_must_fail_a_row_with_no_rule_set_is_named() -> None:
    reg = _reg(_probe_row)
    templates = dict(committed_templates())
    for mp in cr.MARKETPLACES:
        templates[mp, "probe_tees"] = templates[mp, "tshirts"]
    assert problems(reg, templates, committed_rule_sets()) == [
        "probe_tees: no amazon RuleSet",
        "probe_tees: no flipkart RuleSet",
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"size_profile": "no_such_profile"}, "size profile 'no_such_profile' is not in"),
        ({"size_profile": None}, "no size profile (only the lamp and general families have none)"),
    ],
)
def test_guard_must_fail_a_bad_size_profile_is_named(change: dict[str, Any], message: str) -> None:
    reg = _reg(lambda d: d["categories"][1].update(change))
    (found,) = problems(reg, committed_templates(), committed_rule_sets())
    assert found.startswith("tshirts: ") and message in found


def test_guard_must_fail_a_template_at_another_version_is_named() -> None:
    reg = _reg(lambda d: d["categories"][1]["marketplaces"]["amazon"].update(version=9))
    assert problems(reg, committed_templates(), committed_rule_sets()) == [
        "tshirts: no amazon template SHIRT v9"
    ]


def test_launch_matrix_availability_is_backed() -> None:
    assert availability_problems(matrix(), cr.registry(), RELEASED) == []
    drafts = {c["id"] for c in matrix()["categories"] if c["availability"] == "draft"}
    assert drafts and all(cr.row(cr.registry(), slug) for slug in drafts)


def test_guard_must_fail_available_without_a_released_pack() -> None:
    launch = copy.deepcopy(matrix())
    tshirts = next(c for c in launch["categories"] if c["id"] == "tshirts")
    tshirts["availability"] = "available"
    assert availability_problems(launch, cr.registry(), frozenset()) == [
        "tshirts: available but no released pack"
    ]
    assert availability_problems(launch, cr.registry(), {"tshirts"}) == []


def test_guard_must_fail_draft_without_a_registry_row() -> None:
    launch = copy.deepcopy(matrix())
    shirts = next(c for c in launch["categories"] if c["id"] == "shirts")
    assert shirts["availability"] == "not_available"
    shirts["availability"] = "draft"
    assert availability_problems(launch, cr.registry(), RELEASED) == [
        "shirts: draft but no registry row"
    ]


def test_the_released_set_is_the_shipped_pack_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """W3C-13: a pack released in the shipped index backs `available`; the seven of engine 0.13.0 are."""
    from app.services import category_pack_index as cpi
    from app.services.category_packs import PackRef, build_index

    now = datetime.now(UTC)
    assert (
        released_slugs(now)
        == RELEASED
        == {c.slug for c in cr.registry().categories if c.health_scored}
    )
    fixture = build_index(
        [PackRef(category="tshirts", version=1, status="released", effective_from=now)]
    )
    monkeypatch.setattr(cpi, "pack_index", lambda: fixture)
    launch = copy.deepcopy(matrix())
    next(c for c in launch["categories"] if c["id"] == "tshirts")["availability"] = "available"
    assert availability_problems(launch, cr.registry(), released_slugs(now)) == []
