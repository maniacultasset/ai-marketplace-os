"""W3C-29: where a template's listing gets each name a definition requires (pure)."""

from __future__ import annotations

import json
from typing import Any

import pytest
from app.adapters.amazon.drift import align, render_align, required_names
from app.cli import _amazon_category_templates
from tests.support.fake_marketplace import ptd_fixture


def _schema(name: str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(ptd_fixture(name))
    return loaded


def _template(category: str) -> Any:
    return next(t for _, t in _amazon_category_templates(None) if t.category == category)


def _kind(name: str, template: Any, product_type: str = "SHIRT") -> str:
    (row,) = align({"required": [name]}, template, product_type)
    return row.kind


def _with_spec(template: Any, key: str, **update: Any) -> Any:
    spec = template.specs[key].model_copy(update=update)
    return template.model_copy(update={"specs": {**template.specs, key: spec}})


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("color", "seller_field"),  # in required_attributes
        ("style", "seller_field"),  # required through its spec only
        ("item_name", "derived"),
        ("main_product_image_locator", "derived"),
        ("purchasable_offer", "seller_fixable"),
        ("bullet_point", "derived"),  # a listing always has one
        ("manufacturer_contact_information", "seller_fixable"),
        # sent only when the listing has it, and nothing of ours asks for it first
        ("item_package_dimensions", "seller_optional"),
        ("item_package_weight", "seller_optional"),
        ("generic_keyword", "seller_optional"),
        ("other_product_image_locator_3", "seller_optional"),
        ("parentage_level", "seller_optional"),
        ("externally_assigned_product_identifier", "seller_optional"),
        ("apparel_size", "seller_optional"),
        ("chest_size", "seller_optional"),
        ("target_gender", "seller_fixable"),
        ("manufacturer", "seller_fixable"),  # an optional spec, but the check asks for the fact
        ("country_of_origin", "seller_fixable"),
        ("fit_type", "seller_optional"),
        ("item_type_keyword", "unfed"),
    ],
)
def test_each_class(name: str, kind: str) -> None:
    (row,) = align({"required": [name]}, _template("tshirts"), "SHIRT")
    assert (row.kind, row.drift) == (kind, kind in {"seller_optional", "unfed"})


def test_conditional_names_are_read_once() -> None:
    schema = {
        "required": ["color", 7],
        "allOf": [
            {"then": {"required": ["color", "battery"]}, "else": {"required": ["voltage", None]}},
            {"required": ["style"]},
            {"then": {"required": ["style"]}},
        ],
    }
    assert required_names(schema) == {
        "battery": True,
        "color": False,
        "style": False,
        "voltage": True,
    }


@pytest.mark.parametrize(
    "schema",
    [
        {},
        {"required": []},
        {"required": "color", "allOf": {"then": {"required": ["color"]}}},
        {"allOf": ["x", None, {"then": None}, {"then": {}}, {"then": {"required": "color"}}]},
    ],
)
def test_nothing_required_or_malformed_gives_no_row(schema: dict[str, Any]) -> None:
    assert align(schema, _template("tshirts"), "SHIRT") == []


def test_manufacturer_contact_needs_the_manufacturer_field() -> None:
    assert "manufacturer" not in _template("home_decor_lamps").specs
    contact = "manufacturer_contact_information"
    assert _kind(contact, _template("home_decor_lamps"), "LAMP") == "unfed"


def test_audience_is_unfed_for_a_type_that_does_not_send_it() -> None:
    assert _kind("target_gender", _template("home_decor_lamps"), "LAMP") == "unfed"


@pytest.mark.parametrize(
    ("node", "kind"), [(None, "unfed"), ("  ", "unfed"), ("abc", "unfed"), ("123", "derived")]
)
def test_browse_node_needs_a_node_id(node: str | None, kind: str) -> None:
    template = _template("tshirts").model_copy(update={"external_category_id": node})
    assert _kind("recommended_browse_nodes", template) == kind


def test_unsupported_and_conditional_specs() -> None:
    shirt = _template("tshirts")
    assert _kind("fit_type", _with_spec(shirt, "fit", requirement="unsupported")) == "unfed"
    assert _kind("fit_type", shirt.model_copy(update={"unsupported_attributes": ["fit"]})) == (
        "unfed"
    )
    # sent only when its condition holds, so it can be blank
    conditional = _with_spec(shirt, "fit", requirement="conditional")
    assert _kind("fit_type", conditional) == "seller_optional"


def test_templates_of_one_type_are_classed_apart() -> None:
    jeans = _with_spec(_template("jeans"), "wash", requirement="required")
    assert _kind("finish_type", jeans, "PANTS") == "seller_field"
    assert _kind("finish_type", _template("jeans"), "PANTS") == "seller_optional"
    assert _kind("finish_type", _template("trousers"), "PANTS") == "unfed"


def test_report_names_only_the_drift_and_no_value() -> None:
    rows = align(_schema("PANTS.align.schema.json"), _template("jeans"), "PANTS")
    text = render_align("jeans", "PANTS", rows)
    assert text.splitlines() == [
        "jeans -> PANTS: 4 required, 3 drift(s)",
        "  seller_optional finish_type",
        "  unfed item_type_keyword (only under a condition)",
        "  unfed recommended_browse_nodes",
    ]
    clean = align(_schema("SHIRT.align.schema.json"), _template("tshirts"), "SHIRT")
    assert render_align("tshirts", "SHIRT", clean) == "tshirts -> SHIRT: 9 required, 0 drift(s)"
