"""W3C-09: the platform RuleSets file is the committed sets, passed through byte for byte, plus a
copy of the `rules_from` sets for each registry row that has none yet. Ids follow CODE-PLAN B5: a
source id `5eed0000-0000-4000-8000-{mp}{cat}{suffix}` keeps its marketplace and suffix and takes the
row's `rule_index` as `{cat}`; any other source id (the #218 `0007...` ones) maps to
`uuid5(source id, slug)`."""

from __future__ import annotations

import copy
import json
import re
import uuid
from typing import Any

import pytest
from app.core import category_registry as cr

SHIPPED: dict[str, Any] = json.loads(cr.REGISTRY_PATH.read_text("utf-8"))


def _existing() -> list[dict[str, Any]]:
    from app.db.seed_rules import RULES_SEED_PATH

    loaded: list[dict[str, Any]] = json.loads(RULES_SEED_PATH.read_text("utf-8"))
    return loaded


def _with_rows(*new: dict[str, Any], amazon_types: dict[str, Any] | None = None) -> cr.Registry:
    data = copy.deepcopy(SHIPPED)
    tshirts = next(r for r in data["categories"] if r["slug"] == "tshirts")
    for i, change in enumerate(new):
        row = copy.deepcopy(tshirts)
        row.update(sku_code=f"PR{chr(ord('A') + i)}", rule_index=90 + i, rules_from="tshirts")
        marketplaces = change.pop("marketplaces", None)
        row.update(change)
        if marketplaces:
            row["marketplaces"]["amazon"].update(marketplaces)
        data["categories"].append(row)
    data["product_types"]["amazon"].update(amazon_types or {})
    return cr.parse(data)


def _render(reg: cr.Registry, existing: list[dict[str, Any]] | None = None) -> list[Any]:
    from app.db.seed_rules import render_rule_sets

    out: list[Any] = json.loads(
        render_rule_sets(_existing() if existing is None else existing, reg)
    )
    return out


def _set(sets: list[Any], marketplace: str, category: str) -> dict[str, Any]:
    (found,) = [s for s in sets if (s["marketplace"], s["category"]) == (marketplace, category)]
    out: dict[str, Any] = found
    return out


def _required(rule_set: dict[str, Any]) -> set[str]:
    return {
        r["rule_def"]["attribute"]
        for r in rule_set["rules"]
        if r["rule_def"]["type"] == "required_attribute"
    }


def test_todays_registry_renders_the_committed_file_byte_for_byte() -> None:
    from app.db.seed_rules import RULES_SEED_PATH, render_rule_sets

    committed = RULES_SEED_PATH.read_text("utf-8")
    assert render_rule_sets(json.loads(committed), cr.registry()) == committed


def test_seed_path_is_the_cli_path() -> None:
    from app.cli import RULES_SEED_PATH as CLI_PATH
    from app.db.seed_rules import RULES_SEED_PATH

    assert RULES_SEED_PATH == CLI_PATH


ON_PATTERN = re.compile(r"^5eed0000-0000-4000-8000-000[12]([0-9a-f]{4})([0-9a-f]{4})$")


def test_a_row_with_rules_from_gets_a_copy_with_the_category_field_replaced() -> None:
    reg = _with_rows({"slug": "shirts_x", "label": "Shirts X", "rule_index": 10})
    before = _existing()
    sets = _render(reg)
    assert sets[: len(before)] == before
    assert [(s["marketplace"], s["category"]) for s in sets[len(before) :]] == [
        ("amazon", "shirts_x"),
        ("flipkart", "shirts_x"),
    ]
    amazon_ids = [r["id"] for r in _set(sets, "amazon", "shirts_x")["rules"]]
    # tshirts' style rule `...000100030050` keeps its suffix and takes the category field 000a
    assert "5eed0000-0000-4000-8000-0001000a0050" in amazon_ids
    assert amazon_ids[:7] == [
        "5eed0000-0000-4000-8000-0001000a0001",
        "5eed0000-0000-4000-8000-0001000a0002",
        "5eed0000-0000-4000-8000-0001000a0003",
        "5eed0000-0000-4000-8000-0001000a0004",
        "5eed0000-0000-4000-8000-0001000a0005",
        "5eed0000-0000-4000-8000-0001000a0006",
        "5eed0000-0000-4000-8000-0001000a0050",
    ]
    flipkart_ids = [r["id"] for r in _set(sets, "flipkart", "shirts_x")["rules"]]
    assert flipkart_ids[0] == "5eed0000-0000-4000-8000-0002000a0001"
    for marketplace in ("amazon", "flipkart"):
        source = _set(before, marketplace, "tshirts")
        added = _set(sets, marketplace, "shirts_x")
        ids = [r["id"] for r in added["rules"]]
        # the marketplace field and the last 4 digits of every rule are the source's, in order
        assert [i[:28] + i[-4:] for i in ids] == [
            r["id"][:28] + r["id"][-4:] for r in source["rules"]
        ]
        # every id is on the pattern and carries the row's rule_index (as the seeded rows do)
        assert {int(ON_PATTERN.fullmatch(i).group(1), 16) for i in ids} == {10}  # type: ignore[union-attr]
        assert {r["category"] for r in added["rules"]} == {"shirts_x"}
        # everything but the ids and the category is the source's (same type: same titles)
        strip = [{**r, "id": None, "category": None} for r in added["rules"]]
        assert strip == [{**r, "id": None, "category": None} for r in source["rules"]]
        assert {k: v for k, v in added.items() if k not in ("rules", "category")} == {
            k: v for k, v in source.items() if k not in ("rules", "category")
        }
    # stable across runs
    assert _render(reg) == sets


def test_an_off_pattern_source_id_maps_to_uuid5_of_the_source_and_slug() -> None:
    reg = _with_rows(
        {
            "slug": "kurtis_x",
            "label": "Kurtis X",
            "rule_index": 10,
            "rules_from": "ethnic_wear_kurta_sets",
            "family": "kurta",
        }
    )
    before = _existing()
    sets = _render(reg)
    seen = {"on": 0, "off": 0}
    for marketplace in ("amazon", "flipkart"):
        source = _set(before, marketplace, "ethnic_wear_kurta_sets")["rules"]
        added = _set(sets, marketplace, "kurtis_x")["rules"]
        assert len(added) == len(source)
        for src, new in zip(source, added, strict=True):
            if ON_PATTERN.fullmatch(src["id"]):
                seen["on"] += 1
                assert new["id"] == src["id"][:28] + "000a" + src["id"][-4:]
            else:
                seen["off"] += 1
                assert new["id"] == str(uuid.uuid5(uuid.UUID(src["id"]), "kurtis_x"))
    # the #218 id named in B5 is one of them
    amazon = {
        s["id"]: a["id"]
        for s, a in zip(
            _set(before, "amazon", "ethnic_wear_kurta_sets")["rules"],
            _set(sets, "amazon", "kurtis_x")["rules"],
            strict=True,
        )
    }
    off = "5eed0000-0000-4000-8000-00070100010a"
    assert amazon[off] == str(uuid.uuid5(uuid.UUID(off), "kurtis_x"))
    assert seen["on"] > 0 and seen["off"] > 0
    assert _render(reg) == sets


def test_a_new_amazon_type_says_it_is_assumed_the_same() -> None:
    reg = _with_rows(
        {
            "slug": "testtype_x",
            "label": "Test type X",
            "marketplaces": {"product_type": "TESTTYPE"},
        },
        amazon_types={"TESTTYPE": {"name": "Test type", "audience": True}},
    )
    added = _set(_render(reg), "amazon", "testtype_x")
    titles = {r["rule_def"]["policy_ref"]["title"] for r in added["rules"]}
    assert (
        "Amazon LISTING product type definition (SHIRT; TESTTYPE assumed the same until stored)"
        in (titles)
    )
    assert "Amazon LISTING product type definition (SHIRT)" not in titles
    # copying a set that already assumes (jeans: SHIRT; PANTS) keeps the stored type named
    data = json.loads(cr.registry().model_dump_json())
    jeans = next(r for r in data["categories"] if r["slug"] == "jeans")
    row = {**copy.deepcopy(jeans), "slug": "skirts_x", "sku_code": "PRS", "rule_index": 95}
    row["rules_from"] = "jeans"
    row["marketplaces"]["amazon"]["product_type"] = "SKIRT"
    data["categories"].append(row)
    added = _set(_render(cr.parse(data)), "amazon", "skirts_x")
    titles = {r["rule_def"]["policy_ref"]["title"] for r in added["rules"]}
    assert (
        "Amazon LISTING product type definition (SHIRT; SKIRT assumed the same until stored)"
        in (titles)
    )
    row["marketplaces"]["amazon"]["product_type"] = "SHIRT"
    data["categories"][-1] = row
    added = _set(_render(cr.parse(data)), "amazon", "skirts_x")
    assert "Amazon LISTING product type definition (SHIRT)" in {
        r["rule_def"]["policy_ref"]["title"] for r in added["rules"]
    }


def test_rerun_on_the_appended_file_changes_nothing() -> None:
    from app.db.seed_rules import render_rule_sets

    reg = _with_rows({"slug": "shirts_x", "label": "Shirts X"})
    once = render_rule_sets(_existing(), reg)
    assert render_rule_sets(json.loads(once), reg) == once


def test_guard_must_fail_an_id_collision_is_refused() -> None:
    reg = _with_rows({"slug": "shirts_x", "label": "Shirts X"})
    existing = _existing()
    source = _set(existing, "amazon", "tshirts")["rules"][0]["id"]
    taken = copy.deepcopy(_set(existing, "amazon", "jeans"))
    taken["category"] = "jeans_taken"
    # the id the copy of tshirts' first rule takes (category field 0x5a, rule_index 90)
    assert source == "5eed0000-0000-4000-8000-000100030001"
    taken["rules"][0]["id"] = "5eed0000-0000-4000-8000-0001005a0001"
    with pytest.raises(ValueError, match=r"shirts_x.*collides"):
        _render(reg, [*existing, taken])
    # and an off-pattern source's uuid5 id
    reg = _with_rows(
        {
            "slug": "kurtis_x",
            "label": "Kurtis X",
            "rules_from": "ethnic_wear_kurta_sets",
            "family": "kurta",
        }
    )
    off = "5eed0000-0000-4000-8000-00070100010a"
    taken["rules"][0]["id"] = str(uuid.uuid5(uuid.UUID(off), "kurtis_x"))
    with pytest.raises(ValueError, match=r"kurtis_x.*collides"):
        _render(reg, [*existing, taken])


def test_guard_must_fail_a_rule_index_wider_than_the_id_field_is_refused() -> None:
    reg = _with_rows({"slug": "shirts_x", "label": "Shirts X", "rule_index": 0x10000})
    with pytest.raises(ValueError, match=r"shirts_x.*rule_index"):
        _render(reg)


def test_appended_required_fields_equal_the_source_and_the_generated_template() -> None:
    from app.db.seed_rules import template_required
    from app.db.seed_templates import flipkart_seed_templates, seed_templates

    reg = _with_rows({"slug": "shirts_x", "label": "Shirts X"})
    sets = _render(reg)
    templates = {
        (s.template.marketplace.value, s.template.category): s.template
        for s in [*seed_templates(reg), *flipkart_seed_templates(reg)]
    }
    for marketplace in ("amazon", "flipkart"):
        added = _required(_set(sets, marketplace, "shirts_x"))
        assert added == _required(_set(sets, marketplace, "tshirts"))
        assert added == template_required(templates[marketplace, "shirts_x"])


def test_template_required_is_the_list_and_the_required_specs() -> None:
    from app.db.seed_rules import template_required
    from app.db.seed_templates import seed_templates

    (kurta,) = [
        s.template for s in seed_templates() if s.template.category == "ethnic_wear_kurta_sets"
    ]
    assert set(kurta.required_attributes) == {"color", "fabric_type"}
    assert template_required(kurta) == {"color", "fabric_type", "style"}


def test_a_missing_source_set_is_refused() -> None:
    reg = _with_rows({"slug": "shirts_x", "label": "Shirts X"})
    existing = [s for s in _existing() if s["category"] != "tshirts"]
    with pytest.raises(ValueError, match=r"shirts_x.*tshirts"):
        _render(reg, existing)
