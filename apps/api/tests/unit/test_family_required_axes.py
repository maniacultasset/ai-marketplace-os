"""A required colour or size of a variant family is held by its variants (prod, 24 Dec: a kurta set
family of blue and green, M and L, read "Required attribute color is missing" as Critical).

The Rules Engine no longer asks the main listing for a key every variant holds; anything Amazon
refuses is still refused, by the Rules Engine or by the marketplace check of each variant."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from app.adapters.amazon.mapping import check, family_payloads
from app.core.resolved_facts import CellFacts, FamilySummary, for_rules
from app.db.seed_rules import RULES_SEED_PATH
from app.services.listing_health.findings import draft_findings
from app.services.rules_engine import evaluate
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.rules import RuleSet
from tests.adapters.amazon_support import amazon_family, listing
from tests.rules_engine_builders import listing as rules_listing
from tests.rules_engine_builders import ruleset, template
from tests.unit.test_seller_overlay import facts

MISSING_COLOUR = "Required attribute color is missing"
FOUR = tuple((colour, size) for colour in ("blue", "green") for size in ("M", "L"))


def _family(
    *cells: tuple[str | None, str | None], theme: str = "size_color", made: bool = True
) -> dict[str, Any]:
    """The `product` a rules run reads for a style with these available cells."""
    summary = FamilySummary(
        theme=theme,
        cells=[
            CellFacts(
                colour_key=colour,
                size_key=size,
                variant_product_id=uuid.uuid4() if made else None,
            )
            for colour, size in cells
        ],
    )
    return for_rules(facts(level="style", family=summary))


def _missing(product: dict[str, Any] | None, *required: str, **own: str) -> list[str]:
    tpl = template(required_attributes=list(required or ("color",)))
    report = evaluate(rules_listing(attributes=own), ruleset(), template=tpl, product=product)
    return [e.field for e in report.errors]


def test_a_family_whose_variants_hold_the_colour_is_not_missing_it() -> None:
    assert _missing(_family(*FOUR), "color", "size") == []


def test_only_the_keys_the_family_varies_on_come_from_its_variants() -> None:
    assert _missing(_family(*FOUR), "color", "fabric_type") == ["attributes.fabric_type"]
    by_size = _family((None, "M"), (None, "L"), theme="size")
    assert _missing(by_size, "color", "size") == ["attributes.color"]
    # a colour in a cell counts only when the family varies on it
    assert _missing(_family(*FOUR, theme="size"), "color", "size") == ["attributes.color"]


@pytest.mark.parametrize(
    "product",
    [
        None,
        for_rules(facts()),
        for_rules(facts(level="variant", colour_key="blue", size_key="M")),
        _family(),
        _family(*FOUR[:3], (None, "L")),
        _family(*FOUR[:3], (" ", "L")),
        _family(*FOUR, made=False),
        {"level": "style", "family": {"theme": "size_color", "cells": "blue"}},
        {"level": "style", "family": None},
    ],
    ids=["none", "standalone", "variant", "no_cells", "one_without", "blank", "not_made", "odd",
         "no_family"],
)  # fmt: skip
def test_a_colour_no_one_or_not_every_variant_holds_is_still_missing(product: Any) -> None:
    assert _missing(product) == ["attributes.color"]


SEEDED = [s for s in json.loads(RULES_SEED_PATH.read_text()) if s["category"] != "home_decor_lamps"]


@pytest.mark.parametrize("seeded", SEEDED, ids=lambda s: f"{s['marketplace']}-{s['category']}")
def test_the_loaded_category_rules_read_the_variants_too(seeded: dict[str, Any]) -> None:
    """Every category's own rules ask for a colour as well, beside the template: the listing of a
    family stayed blocked on "the color attribute is required for this category"."""
    scope = {"marketplace": seeded["marketplace"], "category": seeded["category"]}
    rules = RuleSet.model_validate(seeded)
    body = rules_listing(attributes={}, **scope)
    tpl = template(required_attributes=["color"], **scope)

    def colour(product: dict[str, Any] | None) -> list[str]:
        report = evaluate(body, rules, template=tpl, product=product)
        return [e.message for e in report.errors if e.field == "attributes.color"]

    assert colour(_family(*FOUR)) == []
    for lacking in (None, _family(*FOUR[:3], (None, "L")), _family(*FOUR, theme="size")):
        assert len(colour(lacking)) >= 1


def _without_axes() -> Any:
    body = listing()
    kept = {k: v for k, v in body.attributes.items() if k not in ("color", "size")}
    return body.model_copy(update={"attributes": kept})


def _a01(product: dict[str, Any], market: list[ErrorItem]) -> tuple[int | None, list[str]]:
    tpl = template(required_attributes=["color"])
    report = evaluate(rules_listing(attributes={}), ruleset(), template=tpl, product=product)
    schema = ErrorReport(status="failed" if market else "passed", errors=market)
    [finding] = draft_findings(report, schema, defs=["A01"]).findings
    return finding.score, [e.text for e in finding.evidence]


def test_the_health_report_passes_what_amazon_takes() -> None:
    """The parent sends no colour, each variant sends its own, and Amazon's mapping is content."""
    sent = amazon_family(_without_axes())
    assert check(sent) == []
    parent, *children = (item.payload["attributes"] for item in family_payloads(sent))
    assert "color" not in parent
    assert [c["color"][0]["value"] for c in children] == ["Navy", "Maroon", "Navy", "Maroon"]
    assert _a01(_family(*FOUR), []) == (100, ["The rules engine found no problem"])


def test_a_variant_amazon_refuses_still_fails() -> None:
    rows = [{"size": "S", "color": "navy blue"}, {"size": "M"}]
    market = check(amazon_family(_without_axes(), children=rows))
    assert {e.error_code.value for e in market} >= {"VARIATION_INVALID", "MISSING_ATTRIBUTE"}
    score, lines = _a01(_family(*FOUR), market)
    assert score == 0 and lines == ["color is required by the Amazon category mapping."]
    odd = [{"size": "S", "color": "navy blue"}, {"size": "M", "color": "ultraviolet"}]
    [refused] = check(amazon_family(_without_axes(), children=odd))
    assert refused.error_code.value == "VALUE_NOT_ALLOWED"
    assert refused.field.startswith("variants[")
