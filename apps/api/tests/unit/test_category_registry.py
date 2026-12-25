"""W3C-03: the category registry file, its loader and its validator.

The shipped file holds today's 9 categories (lamps switched off and not health-scored, other_clothing hidden) with
values copied from the modules that hard-code them; the parity tests below pin every field to
those modules, including the fields later rows wire (extra needs, product types, versions and
RuleSet indexes), so a copying slip fails here first.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, get_args

import pytest
from app.core import category_registry as cr
from app.core.config import Settings

API = Path(__file__).resolve().parents[2]
REPO = API.parents[1]
TEMPLATES = json.loads((API / "app/db/seed_data/platform_templates.json").read_text("utf-8"))
RULES = json.loads((REPO / "packages/schemas/fixtures/rules.seed.json").read_text("utf-8"))
CHECKS = json.loads((API / "app/db/seed_data/evaluation_checks.json").read_text("utf-8"))
SHIPPED: dict[str, Any] = json.loads(cr.REGISTRY_PATH.read_text("utf-8"))


def _row(**changes: Any) -> dict[str, Any]:
    data = copy.deepcopy(SHIPPED)
    data["categories"][0].update(changes)
    return data


# ---- the shipped file ----


def test_shipped_file_validates_with_todays_9_rows_in_template_order() -> None:
    reg = cr.registry()
    slugs = list(dict.fromkeys(e["template"]["category"] for e in TEMPLATES))
    assert [r.slug for r in cr.rows(reg)] == slugs
    assert len(slugs) == 9
    assert cr.row(reg, "tshirts") is not None
    assert cr.row(reg, "new_thing_x") is None
    assert cr.row(reg, None) is None and cr.row(reg, "") is None


def test_lamps_is_switched_off_and_not_health_scored() -> None:
    reg = cr.registry()
    lamps = cr.row(reg, "home_decor_lamps")
    assert lamps is not None and lamps.switch == "category_lamps_enabled"
    assert not lamps.health_scored
    assert {r.slug: r.switch for r in reg.categories if r.switch is not None} == {
        "home_decor_lamps": "category_lamps_enabled",
        "other_clothing": "new_categories_enabled",
    }


def test_health_scored_rows_are_the_seeded_check_categories() -> None:
    """W3C-25: the seed names no category; its scopes are the `health_scored` rows."""
    from app.db.platform_loads import load_check_file, seed_scopes

    (checks,) = CHECKS["sets"]
    assert "categories" not in checks
    scored = [r.slug for r in cr.registry().categories if r.health_scored]
    assert list(seed_scopes(cr.registry())) == scored
    assert sorted({p.category for p in load_check_file()}) == sorted(scored)


def test_every_switch_is_a_settings_bool_or_a_v2_switch() -> None:
    """A V1 switch is a settings bool (lamps); W3C-23: a V2 switch (`new_categories_enabled`)
    is read only through `v2_feature_on`."""
    from app.core.flags import V2_SWITCHES

    fields = Settings.model_fields
    for r in cr.registry().categories:
        if r.switch is not None:
            assert r.switch in fields, r.switch
            v2 = r.switch.upper() in V2_SWITCHES
            assert v2 or fields[r.switch].annotation is bool, r.switch


def test_loader_is_read_once() -> None:
    assert cr.registry() is cr.registry()


# ---- parity with today's hard-coded values ----


def test_labels_groups_hsn_sku_codes_match_today() -> None:
    from app.services.catalog_categories import CATEGORY_GROUPS, CATEGORY_LABELS
    from app.services.hsn_suggest import HSN_BY_CATEGORY
    from app.services.sku_help import CATEGORY_CODES

    reg = cr.registry()
    assert {r.slug: r.label for r in reg.categories} == dict(CATEGORY_LABELS)
    assert {r.slug: r.group for r in reg.categories} == dict(CATEGORY_GROUPS)
    assert {r.slug: r.hsn for r in reg.categories if r.hsn} == dict(HSN_BY_CATEGORY)
    # no one heading fits every kind of clothing
    assert [r.slug for r in reg.categories if r.hsn is None] == ["other_clothing"]
    assert {r.slug: r.sku_code for r in reg.categories} == dict(CATEGORY_CODES)


def test_package_ranges_and_size_profiles_match_today() -> None:
    from app.services.package_sense import RANGES
    from app.services.size_profiles import load

    by_id = {"apparel": RANGES["tshirts"], "lamps": RANGES["home_decor_lamps"]}
    reg = cr.registry()
    assert {r.slug: by_id[r.package_range] for r in reg.categories} == dict(RANGES)
    profiles = load()
    assert {r.slug: r.size_profile for r in reg.categories if r.size_profile} == {
        s: s for s in profiles
    }
    assert all(r.size_profile in profiles for r in reg.categories if r.size_profile)


def test_honesty_words_match_today_in_order() -> None:
    from app.services.category_honesty import GROUP_WORDS

    words = cr.group_words(cr.registry())
    assert list(words) == list(GROUP_WORDS)
    assert words == dict(GROUP_WORDS)


def test_adapter_facts_match_today() -> None:
    from app.adapters.amazon import constants as amazon
    from app.adapters.flipkart import constants as flipkart

    reg = cr.registry()
    assert {t: v.name for t, v in reg.product_types.amazon.items()} == dict(
        amazon.PRODUCT_TYPE_NAMES
    )
    assert {t: v.name for t, v in reg.product_types.flipkart.items()} == dict(
        flipkart.PRODUCT_TYPE_NAMES
    )
    audience = {t for t, v in reg.product_types.amazon.items() if v.audience}
    assert audience == amazon.AUDIENCE_PRODUCT_TYPES
    amazon_needs = {r.slug: r.extra_needs.amazon for r in reg.categories if r.extra_needs.amazon}
    assert amazon_needs == {k: v for k, v in amazon.EXTRA_NEEDS.items() if k is not None}
    assert not [r.slug for r in reg.categories if r.extra_needs.flipkart]
    assert set(flipkart.EXTRA_NEEDS) == {None}


def test_marketplace_types_and_versions_match_the_templates() -> None:
    reg = cr.registry()
    current = {
        (e["template"]["marketplace"], e["template"]["category"]): (e["product_type"], e["version"])
        for e in TEMPLATES
    }
    shown = {
        (mp, r.slug): (
            getattr(r.marketplaces, mp).product_type,
            getattr(r.marketplaces, mp).version,
        )
        for r in reg.categories
        for mp in cr.MARKETPLACES
    }
    assert shown == current


def test_rule_index_matches_the_seeded_rule_ids() -> None:
    pattern = re.compile(r"^5eed0000-0000-4000-8000-000[12]([0-9a-f]{4})[0-9a-f]{4}$")
    seen: dict[str, set[int]] = {}
    for rule_set in RULES:
        for rule in rule_set["rules"]:
            match = pattern.fullmatch(rule["id"])
            if match:
                seen.setdefault(rule_set["category"], set()).add(int(match.group(1), 16))
    assert {r.slug: {r.rule_index} for r in cr.registry().categories} == seen


# W3C-08: the generator dispatches on `family`, so each row's family must be the builder that
# emits its templates today. A mark each family's Amazon template alone carries pins it, before
# and after the generator reads the registry. The general family alone names no marketplace field, so
# it carries no mark.
FAMILY_MARKS = {
    "kurta": "kurta_type",
    "tshirt": "product_weight",
    "lamp": "lamp_type",
    "bottomwear": "rise",
}


def test_family_is_the_builder_of_todays_templates() -> None:
    from app.db.seed_templates import BOTTOMWEAR_CATEGORIES

    reg = cr.registry()
    amazon = {
        e["template"]["category"]: e["template"]
        for e in TEMPLATES
        if e["template"]["marketplace"] == "amazon"
    }
    for r in reg.categories:
        specs = amazon[r.slug]["specs"]
        mapped = any(s["marketplace_field"] for s in specs.values())
        assert mapped is (r.family != "general"), r.slug
        if mapped:
            assert [f for f, key in FAMILY_MARKS.items() if key in specs] == [r.family], r.slug
    assert {r.slug: r.family for r in reg.categories} == {
        "ethnic_wear_kurta_sets": "kurta",
        "tshirts": "tshirt",
        "home_decor_lamps": "lamp",
        "jeans": "bottomwear",
        "trousers": "bottomwear",
        "track_pants": "bottomwear",
        "shorts": "bottomwear",
        "skirts": "bottomwear",
        "other_clothing": "general",
    }
    assert {r.slug for r in reg.categories if r.family == "bottomwear"} == BOTTOMWEAR_CATEGORIES
    assert set(cr.FAMILIES) == {*FAMILY_MARKS, "general"}


# ---- the picker group vocabulary ----


def test_groups_equal_every_copy_of_the_picker_group_list() -> None:
    from app.api.v1.schemas.catalog import CategoryGroup as WireGroup
    from app.services.catalog_categories import CategoryGroup

    assert set(cr.GROUPS) == set(get_args(CategoryGroup)) == set(get_args(WireGroup))
    assert set(get_args(cr.Group)) == set(cr.GROUPS)
    sql = (API / "alembic/sql/0041/01_category_suggestion_flags.up.sql").read_text("utf-8")
    (listed,) = re.findall(r"\(p ->> 'looks_like'\) NOT IN \(([^)]*)\)", sql)
    assert set(re.findall(r"'([a-z]+)'", listed)) == set(cr.GROUPS)
    assert set(get_args(cr.Family)) == set(cr.FAMILIES)
    assert set(get_args(cr.PackageRangeId)) == set(cr.PACKAGE_RANGES)


# ---- one bad file per rule ----

BAD_ROWS: list[tuple[str, dict[str, Any]]] = [
    ("slug", {"slug": "Bad Slug"}),
    ("slug", {"slug": "x"}),
    ("label", {"label": ""}),
    ("label", {"label": "x" * 41}),
    ("label", {"label": "  "}),
    ("label", {"label": "Kurta\nsets"}),
    ("group", {"group": "footwear"}),
    ("family", {"family": "saree"}),
    ("package_range", {"package_range": "shoes"}),
    ("hsn", {"hsn": "610"}),
    ("hsn", {"hsn": "61O9"}),
    ("sku_code", {"sku_code": "KU"}),
    ("sku_code", {"sku_code": "kur"}),
    ("rule_index", {"rule_index": 0}),
    ("switch", {"switch": "Not A Field"}),
    ("health_scored", {"health_scored": "yes"}),
    ("extra", {"colour": "red"}),
    ("family_args", {"family_args": {"sizes": ["M"], "extra_keys": [], "recommended": []}}),
    ("family_args", {"family": "bottomwear", "family_args": None}),
    ("sku_code", {"sku_code": "GEN"}),
    ("extra_needs", {"extra_needs": {"amazon": ["gender", "gender"], "flipkart": []}}),
    ("extra_needs", {"extra_needs": {"amazon": ["gender", ""], "flipkart": []}}),
    ("extra_needs", {"extra_needs": {"amazon": ["gender", "Not Real"], "flipkart": []}}),
    ("extra_needs", {"extra_needs": {"amazon": ["gender"], "flipkart": ["gendre"]}}),
]


@pytest.mark.parametrize(
    ("rule", "change"), BAD_ROWS, ids=[f"{r}-{i}" for i, (r, _) in enumerate(BAD_ROWS)]
)
def test_a_bad_row_is_refused(rule: str, change: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match=rule if rule != "extra" else "colour"):
        cr.parse(_row(**change))


def _with(mutate: Any) -> dict[str, Any]:
    data = copy.deepcopy(SHIPPED)
    mutate(data)
    return data


BAD_FILES: list[tuple[str, Any]] = [
    ("slug repeats", lambda d: d["categories"][1].update(slug=d["categories"][0]["slug"])),
    ("sku_code repeats", lambda d: d["categories"][1].update(sku_code="KUR")),
    ("rule_index repeats", lambda d: d["categories"][1].update(rule_index=1)),
    ("rules_from must name", lambda d: d["categories"][1].update(rules_from="not_a_row")),
    ("rules_from must name", lambda d: d["categories"][1].update(rules_from="tshirts")),
    ("rules_from must name", lambda d: d["categories"][1].update(rules_from="jeans")),
    (
        "amazon product type",
        lambda d: d["categories"][0]["marketplaces"]["amazon"].update(product_type="SAREE"),
    ),
    (
        "flipkart product type",
        lambda d: d["categories"][0]["marketplaces"]["flipkart"].update(product_type="saree"),
    ),
    ("version", lambda d: d["categories"][0]["marketplaces"]["amazon"].update(version=0)),
    ("audience", lambda d: d["categories"][0]["extra_needs"].update(amazon=[])),
    ("groups must list", lambda d: d["groups"].pop()),
    ("groups must list", lambda d: d["groups"].append({"group": "home", "words": []})),
    ("lower-case words", lambda d: d["groups"][0]["words"].append("Jeans")),
    ("words repeat", lambda d: d["groups"][0]["words"].append("jeans")),
    ("in more than one group", lambda d: d["groups"][1]["words"].append("jeans")),
    (
        "amazon product type key",
        lambda d: d["product_types"]["amazon"].update({"": {"name": "X", "audience": False}}),
    ),
    (
        "amazon product type key",
        lambda d: d["product_types"]["amazon"].update({"Kurta": {"name": "X", "audience": False}}),
    ),
    (
        "flipkart product type key",
        lambda d: d["product_types"]["flipkart"].update({"": {"name": "X"}}),
    ),
    (
        "flipkart product type key",
        lambda d: d["product_types"]["flipkart"].update({"KURTA": {"name": "X"}}),
    ),
    ("send", lambda d: d["product_types"]["amazon"]["KURTA"].update(send="open")),
    ("sizes", lambda d: d["categories"][3]["family_args"].update(sizes=[])),
    ("sizes repeat", lambda d: d["categories"][3]["family_args"].update(sizes=["M", "M"])),
    (
        "extra_keys repeat",
        lambda d: d["categories"][3]["family_args"].update(extra_keys=["wash", "wash"]),
    ),
    ("categories", lambda d: d.update(categories=[])),
    ("version", lambda d: d.update(version=0)),
]


@pytest.mark.parametrize(
    ("rule", "mutate"), BAD_FILES, ids=[f"{r}-{i}" for i, (r, _) in enumerate(BAD_FILES)]
)
def test_a_bad_file_is_refused(rule: str, mutate: Any) -> None:
    with pytest.raises(ValueError, match=rule):
        cr.parse(_with(mutate))


def test_no_type_coercion() -> None:
    with pytest.raises(ValueError, match="rule_index"):
        cr.parse(_row(rule_index="1"))
    with pytest.raises(ValueError, match="health_scored"):
        cr.parse(_row(health_scored=1))


def test_nan_and_infinity_are_refused(tmp_path: Path) -> None:
    for token in ("NaN", "Infinity", "-Infinity"):
        path = tmp_path / "registry.json"
        path.write_text(
            cr.REGISTRY_PATH.read_text("utf-8").replace('"version": 1,', f'"version": {token},', 1)
        )
        with pytest.raises(ValueError, match=token):
            cr.load_file(path)
    with pytest.raises(ValueError):
        cr.parse(_with(lambda d: d.update(version=float("nan"))))


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('"hsn": "6109",', '"hsn": "6109", "hsn": "9999",'),
        ('"KURTA": {', '"KURTA": {"name": "Other", "audience": false}, "KURTA": {'),
        ('"version": 1,', '"version": 1, "version": 2,'),
    ],
    ids=["row-hsn", "product-type", "top-level"],
)
def test_a_repeated_json_key_is_refused(tmp_path: Path, old: str, new: str) -> None:
    text = cr.REGISTRY_PATH.read_text("utf-8")
    assert old in text
    path = tmp_path / "registry.json"
    path.write_text(text.replace(old, new, 1), encoding="utf-8")
    with pytest.raises(ValueError, match="repeated key"):
        cr.load_file(path)


def test_the_cached_registry_cannot_be_changed_in_place() -> None:
    reg = cr.registry()
    for types in (reg.product_types.amazon, reg.product_types.flipkart):
        with pytest.raises(TypeError):
            types["X"] = types[next(iter(types))]  # type: ignore[index]
    assert "X" not in reg.product_types.amazon and "X" not in reg.product_types.flipkart


def test_the_registry_dumps_and_reads_back() -> None:
    reg = cr.registry()
    assert cr.parse(json.loads(reg.model_dump_json())) == reg
    assert reg.model_dump()["product_types"] == SHIPPED["product_types"]


def test_boundaries_accepted() -> None:
    assert cr.parse(_row(label="x" * 40)).categories[0].label == "x" * 40
    assert cr.parse(_row(label="Kurtī")).categories[0].label == "Kurtī"
    assert cr.parse(_row(hsn="61091000")).categories[0].hsn == "61091000"
    assert cr.parse(_row(size_profile=None)).categories[0].size_profile is None
