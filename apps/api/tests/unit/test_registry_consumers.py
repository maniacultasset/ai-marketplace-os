"""W3C-04..06: each category consumer reads any registry through its pure function.

A fixture registry (today's file plus a synthetic row, or with a value changed) proves the value
comes from the registry, not from a dict left in the module. The shipped values themselves are
pinned by the byte-identity snapshot (`test_registry_snapshot.py`).
"""

from __future__ import annotations

import copy
import json
from typing import Any

from app.core import category_registry as cr
from app.core.config import Settings

SHIPPED: dict[str, Any] = json.loads(cr.REGISTRY_PATH.read_text("utf-8"))


def fixture(**row: Any) -> cr.Registry:
    """Today's registry plus one synthetic row (a kurta-family copy of the kurta row)."""
    data = copy.deepcopy(SHIPPED)
    base = copy.deepcopy(data["categories"][0])
    base.update(slug="probe_kurtis", label="Probe kurtis", sku_code="PRB", rule_index=99)
    base.update(row)
    data["categories"].append(base)
    return cr.parse(data)


def _settings(lamps: bool) -> Settings:
    return Settings(_env_file=None, app_env="local", category_lamps_enabled=lamps)


# ---- W3C-04: labels, groups, the switch ----


def test_labels_and_groups_come_from_the_registry() -> None:
    from app.services.catalog_categories import groups, labels

    reg = fixture(group="topwear")
    assert labels(reg)["probe_kurtis"] == "Probe kurtis"
    assert groups(reg)["probe_kurtis"] == "topwear"
    assert labels(cr.registry()) == {r["slug"]: r["label"] for r in SHIPPED["categories"]}


def test_switch_from_registry() -> None:
    from app.services.category_gate import LAMPS, category_enabled

    reg = fixture(switch="category_lamps_enabled")
    assert not category_enabled("probe_kurtis", _settings(False), reg)
    assert category_enabled("probe_kurtis", _settings(True), reg)
    unswitched = fixture()
    assert category_enabled("probe_kurtis", _settings(False), unswitched)
    # lamps follows its row's switch; with the switch taken off the row, lamps is always on
    data = copy.deepcopy(SHIPPED)
    for row in data["categories"]:
        if row["slug"] == LAMPS:
            row["switch"] = None
    assert category_enabled(LAMPS, _settings(False), cr.parse(data))
    assert not category_enabled(LAMPS, _settings(False))
    assert category_enabled("not_a_row", _settings(False), reg)


# ---- W3C-05: HSN, SKU code, package range ----


def test_hsn_sku_code_and_package_range_come_from_the_registry() -> None:
    from app.services.hsn_suggest import hsn_map
    from app.services.package_sense import RANGES, ranges
    from app.services.sku_help import category_codes

    reg = fixture(hsn="61091000", package_range="lamps")
    assert hsn_map(reg)["probe_kurtis"] == "61091000"
    assert category_codes(reg)["probe_kurtis"] == "PRB"
    assert ranges(reg)["probe_kurtis"] is RANGES["home_decor_lamps"]
    assert ranges(fixture())["probe_kurtis"] is RANGES["ethnic_wear_kurta_sets"]


def test_no_category_dict_left_in_the_three_modules() -> None:
    import inspect

    from app.services import hsn_suggest, package_sense, sku_help

    for module in (hsn_suggest, package_sense, sku_help):
        source = inspect.getsource(module)
        for row in SHIPPED["categories"]:
            assert f'"{row["slug"]}"' not in source, (module.__name__, row["slug"])


# ---- W3C-06: size profile key, honesty words, the kurta check ----


def test_size_profile_follows_the_row_key() -> None:
    from app.services.size_profiles import load, profile_for

    reg = fixture(size_profile="tshirts")
    assert profile_for("probe_kurtis", reg) == load()["tshirts"]
    assert profile_for("probe_kurtis", fixture(size_profile=None)) is None
    assert profile_for("home_decor_lamps") is None
    # a slug with no row keeps the lookup by slug
    assert profile_for("jeans", cr.parse({**SHIPPED, "categories": SHIPPED["categories"][:1]})) == (
        load()["jeans"]
    )
    assert profile_for(None) is None and profile_for("") is None


def test_honesty_words_come_from_the_registry_groups() -> None:
    data = copy.deepcopy(SHIPPED)
    data["groups"] = [data["groups"][1], data["groups"][0], *data["groups"][2:]]
    data["groups"][0]["words"].append("kaftan")
    words = cr.group_words(cr.parse(data))
    assert list(words) == ["topwear", "bottomwear", "ethnic"]
    assert "kaftan" in words["topwear"]
    from app.services.category_honesty import GROUP_WORDS

    assert cr.group_words(cr.registry()) == GROUP_WORDS
    assert "home" not in GROUP_WORDS and "other" not in GROUP_WORDS


def test_kurta_check_follows_the_family() -> None:
    import uuid

    from app.core.resolved_facts import ProductFacts, ResolvedFact
    from app.services.seller_facts import is_kurta

    reg = fixture(family="kurta")
    assert is_kurta("probe_kurtis", reg)
    assert not is_kurta("probe_kurtis", fixture(family="tshirt"))
    assert is_kurta("ethnic_wear_kurta_sets") and not is_kurta("tshirts")
    assert not is_kurta("not_a_row") and not is_kurta(None)
    facts = ProductFacts(
        product_id=uuid.UUID(int=1),
        sku="S",
        level="standalone",
        attributes={
            "kurta_type": ResolvedFact(key="kurta_type", value="Straight", source="seller")
        },
    )
    from app.services.seller_facts import style_value
    from tests.unit.test_amazon_style import template

    assert style_value(facts, template("ethnic_wear_kurta_sets")) == ("Straight", "kurta_type")
    assert style_value(facts, template("tshirts")) is None


# ---- W3C-07: the Amazon and Flipkart adapter constants ----


def _types(**amazon: dict[str, Any]) -> dict[str, Any]:
    """Today's registry with the Amazon product types changed or added."""
    data = copy.deepcopy(SHIPPED)
    data["product_types"]["amazon"].update(amazon)
    return data


def test_adapter_constants_come_from_the_registry() -> None:
    from app.adapters.amazon import constants as amazon
    from app.adapters.flipkart import constants as flipkart

    data = _types(TESTTYPE={"name": "Test type", "audience": True})
    probe = copy.deepcopy(data["categories"][1])
    probe.update(slug="probe_tees", label="Probe tees", sku_code="PRB", rule_index=99)
    probe["marketplaces"]["amazon"]["product_type"] = "TESTTYPE"
    data["categories"].append(probe)
    data["product_types"]["flipkart"]["probe_vertical"] = {"name": "Probe vertical"}
    reg = cr.parse(data)
    assert amazon.extra_needs(reg)["probe_tees"] == ("gender",)
    assert amazon.extra_needs(reg)[None] == amazon.EXTRA_NEEDS[None]
    assert amazon.product_type_names(reg)["TESTTYPE"] == "Test type"
    assert "TESTTYPE" in amazon.audience_types(reg)
    # a type with no `send` waits for a stored definition (guarded)
    assert "TESTTYPE" in amazon.ptd_required(reg)
    assert flipkart.product_type_names(reg)["probe_vertical"] == "Probe vertical"
    assert flipkart.extra_needs(reg) == dict(flipkart.EXTRA_NEEDS)


def test_ptd_required_is_every_amazon_type_not_unguarded() -> None:
    from app.adapters.amazon import constants as amazon

    reg = cr.registry()
    assert amazon.ptd_required(reg) == {"PANTS", "SHORTS", "SKIRT", "NOT_CONFIRMED"}
    assert {cr.send_state(reg, "amazon", t) for t in ("KURTA", "SHIRT", "LAMP")} == {"unguarded"}
    assert {cr.send_state(reg, "amazon", t) for t in ("PANTS", "SHORTS", "SKIRT")} == {"cleared"}
    assert cr.send_state(reg, "amazon", "NOT_A_TYPE") == "guarded"
    assert cr.send_state(reg, "amazon", "NOT_CONFIRMED") == "guarded"
    lifted = cr.parse(_types(PANTS={"name": "Pants", "audience": True, "send": "unguarded"}))
    assert amazon.ptd_required(lifted) == {"SHORTS", "SKIRT", "NOT_CONFIRMED"}
    # guard-must-fail: the default for a type with no `send` is guarded, never unguarded
    bare = cr.parse(_types(SHIRT={"name": "Shirt", "audience": True}))
    assert cr.send_state(bare, "amazon", "SHIRT") == "guarded"
    assert "SHIRT" in amazon.ptd_required(bare)


def test_an_unregistered_amazon_type_is_guarded_at_send_time() -> None:
    """W3C-20: `send_state` names a type with no registry entry `guarded`, and the adapter guard
    reads it so: check and the send guard refuse it even with its own stored definition; only the
    dry run goes, and only with that definition. No template, platform or adopted, carries an
    Amazon type outside the registry (they are built from it), so no live listing moves."""
    import dataclasses

    from app.adapters.amazon import constants as amazon
    from app.adapters.amazon.mapping import build, check
    from tests.unit.registry_guard_snapshot import _listing

    unregistered = "UNREGISTERED_PROBE_X"
    assert unregistered not in cr.registry().product_types.amazon
    assert cr.send_state(cr.registry(), "amazon", unregistered) == "guarded"
    assert amazon.send_of(unregistered) == "guarded"
    assert unregistered not in amazon.PTD_REQUIRED_PRODUCT_TYPES  # registered types only
    sent = _listing("tshirts")
    item = dataclasses.replace(
        sent, template=dataclasses.replace(sent.template, product_type=unregistered)
    )
    assert item.product_type_schema is None

    def refused(*errors: object) -> bool:
        return "CATEGORY_NOT_MAPPED" in {e.error_code.value for e in errors}  # type: ignore[attr-defined]

    assert refused(*check(item))
    assert refused(*build(item, schema=False, require_identifier=False, definition_guard=True)[1])
    assert refused(*build(item, schema=False, definition_guard=True, dry_run=True)[1])
    # guard-must-fail: a registered `unguarded` type with no stored definition is not refused
    shirt = dataclasses.replace(
        sent, template=dataclasses.replace(sent.template, product_type="SHIRT")
    )
    assert not refused(*check(shirt))


def test_send_state_is_amazon_only() -> None:
    import pytest

    with pytest.raises(ValueError, match="amazon"):
        cr.send_state(cr.registry(), "flipkart", "kurta")


def test_adapter_constants_keep_their_types() -> None:
    from types import MappingProxyType

    from app.adapters.amazon import constants as amazon
    from app.adapters.flipkart import constants as flipkart

    for value in (
        amazon.EXTRA_NEEDS,
        amazon.PRODUCT_TYPE_NAMES,
        flipkart.EXTRA_NEEDS,
        flipkart.PRODUCT_TYPE_NAMES,
    ):
        assert isinstance(value, MappingProxyType)
    assert isinstance(amazon.AUDIENCE_PRODUCT_TYPES, frozenset)
    assert isinstance(amazon.PTD_REQUIRED_PRODUCT_TYPES, frozenset)


def test_no_category_or_type_dict_left_in_the_adapter_constants() -> None:
    import inspect

    from app.adapters.amazon import constants as amazon
    from app.adapters.flipkart import constants as flipkart

    for module in (amazon, flipkart):
        source = inspect.getsource(module)
        for row in SHIPPED["categories"]:
            assert f'"{row["slug"]}"' not in source, (module.__name__, row["slug"])
    for t in SHIPPED["product_types"]["amazon"]:
        assert f'"{t}"' not in inspect.getsource(amazon), t
    for t in SHIPPED["product_types"]["flipkart"]:
        assert f'"{t}"' not in inspect.getsource(flipkart), t
