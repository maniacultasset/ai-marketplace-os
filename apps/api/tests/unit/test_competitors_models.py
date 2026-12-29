"""W3CA-07: the competitor API models (`app.api.v1.schemas.competitors`).

The contract is frozen for Week 3: at most 10 comparables, capped third-party text, unknown keys
refused, no seller or offer id anywhere, a closed `cannot_measure` vocabulary, and
prices kept as Amazon's amount exactly as given plus its currency (A3a is open), never a float.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any, get_args

import pytest
from app.api.v1.schemas.competitors import (
    MAX_ATTRIBUTES,
    MAX_COMPARABLES,
    MAX_QUERY_TERMS,
    MAX_WORDS,
    PRODUCT_TYPE_MAX,
    TEXT_MAX,
    TITLE_MAX,
    CannotMeasure,
    ComparableItem,
    ComparableSetOut,
    CompetitorsOut,
    FactSourceOut,
    MarketAmount,
    PricePositionOut,
    PriceRangeOut,
    ProductResearchOut,
    ResearchInsightsOut,
)
from app.services.market_data.title_words import WORDS_MAX
from pydantic import BaseModel, ValidationError

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
MODELS: tuple[type[BaseModel], ...] = (
    MarketAmount,
    ComparableItem,
    PricePositionOut,
    PriceRangeOut,
    FactSourceOut,
    ComparableSetOut,
    CompetitorsOut,
    ProductResearchOut,
    ResearchInsightsOut,
)
FORBIDDEN_KEYS = ("seller", "offer", "sellerid", "offerid", "merchant", "sku")


def _item(asin: str = "B0ABCDEF12", **over: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "asin": asin,
        "title": "Cotton kurta, straight fit",
        "brand": "Other Brand",
        "product_type": "KURTA",
        "sales_rank": 1520,
        "browse_node": "1968024031",
        "price": {"amount": "499.50", "currency": "INR"},
        "attributes": [{"name": "color", "value": "Blue"}],
        "cannot_measure": ["reviews", "ratings"],
    }
    item.update(over)
    return item


def _set(**over: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": str(uuid.uuid4()),
        "fetched_at": NOW.isoformat(),
        "anchor_asin": "B0OWN00001",
        "query": ["cotton", "kurta"],
        "own": _item("B0OWN00001"),
        "items": [_item(f"B0ABCDEF{i:02d}") for i in range(3)],
        "pricing": "ok",
        "partial": False,
        "price_position": {
            "min": {"amount": "399", "currency": "INR"},
            "median": {"amount": "499.50", "currency": "INR"},
            "max": {"amount": "799.00", "currency": "INR"},
            "own": "within",
        },
        "cannot_measure": ["reviews", "ratings"],
    }
    body.update(over)
    return body


def test_a_full_body_round_trips() -> None:
    out = CompetitorsOut.model_validate(
        {"listing_id": str(uuid.uuid4()), "comparables": _set(), "cannot_measure": []}
    )
    again = CompetitorsOut.model_validate_json(out.model_dump_json())
    assert again == out
    assert out.comparables is not None
    assert out.comparables.items[0].price == MarketAmount(amount="499.50", currency="INR")


def test_no_comparables_yet_is_a_null_set() -> None:
    out = CompetitorsOut.model_validate({"listing_id": str(uuid.uuid4())})
    assert out.comparables is None
    assert out.cannot_measure == []


def test_at_most_10_items() -> None:
    assert MAX_COMPARABLES == 10
    ComparableSetOut.model_validate(_set(items=[_item(f"B0ABCDEF{i:02d}") for i in range(10)]))
    with pytest.raises(ValidationError):
        ComparableSetOut.model_validate(_set(items=[_item(f"B0ABCDEF{i:02d}") for i in range(11)]))


def test_query_has_at_most_3_terms() -> None:
    assert MAX_QUERY_TERMS == 3
    with pytest.raises(ValidationError):
        ComparableSetOut.model_validate(_set(query=["a", "b", "c", "d"]))


@pytest.mark.parametrize(
    ("field", "cap"),
    [("title", TITLE_MAX), ("brand", TEXT_MAX), ("product_type", PRODUCT_TYPE_MAX)],
)
def test_third_party_text_is_capped(field: str, cap: int) -> None:
    ComparableItem.model_validate(_item(**{field: "x" * cap}))
    with pytest.raises(ValidationError):
        ComparableItem.model_validate(_item(**{field: "x" * (cap + 1)}))


def test_attribute_caps() -> None:
    ok = [{"name": f"a{i}", "value": "v" * TEXT_MAX} for i in range(MAX_ATTRIBUTES)]
    ComparableItem.model_validate(_item(attributes=ok))
    with pytest.raises(ValidationError):
        ComparableItem.model_validate(_item(attributes=[*ok, {"name": "x", "value": "y"}]))
    with pytest.raises(ValidationError):
        ComparableItem.model_validate(_item(attributes=[{"name": "a", "value": "v" * 201}]))


@pytest.mark.parametrize(
    "asin", ["b0abcdef12", "B0ABCDEF1", "B0ABCDEF123", "B0 BCDEF12", "B0ABCDÉF12"]
)
def test_asin_shape(asin: str) -> None:
    with pytest.raises(ValidationError):
        ComparableItem.model_validate(_item(asin))


@pytest.mark.parametrize("model", MODELS)
def test_unknown_keys_are_refused(model: type[BaseModel]) -> None:
    assert model.model_config.get("extra") == "forbid"


@pytest.mark.parametrize("key", ["seller_id", "sellerId", "offer_id", "offerIdentifier"])
def test_seller_and_offer_ids_are_refused(key: str) -> None:
    with pytest.raises(ValidationError):
        ComparableItem.model_validate(_item(**{key: "A1B2C3"}))


def _schema_keys(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                found |= set(value)
            found |= _schema_keys(value)
    elif isinstance(node, list):
        for value in node:
            found |= _schema_keys(value)
    return found


def test_no_seller_or_offer_field_in_the_schema() -> None:
    keys = _schema_keys(CompetitorsOut.model_json_schema())
    assert keys  # the walk found the properties
    for key in keys:
        folded = key.lower().replace("_", "")
        assert not any(word in folded for word in FORBIDDEN_KEYS), key


def test_the_gaps_are_worked_out_and_never_in_a_stored_item() -> None:
    """V2 week 2 T30 opened the gaps field that Q14 kept for later: only inside the insights."""
    schema = ComparableSetOut.model_json_schema()
    holders = {name for name, model in schema["$defs"].items() if "gaps" in model["properties"]}
    assert holders == {"BriefOut", "ResearchInsightsOut"}
    assert "gaps" not in schema["properties"] and "insights" not in schema["required"]


def _schema_types(node: Any) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        kind = node.get("type")
        if isinstance(kind, str):
            found.add(kind)
        elif isinstance(kind, list):
            found |= set(kind)
        for value in node.values():
            found |= _schema_types(value)
    elif isinstance(node, list):
        for value in node:
            found |= _schema_types(value)
    return found


def test_no_number_in_the_schema() -> None:
    """Money is text kept exactly as Amazon gave it; counts and ranks are integers."""
    assert "number" not in _schema_types(CompetitorsOut.model_json_schema())


@pytest.mark.parametrize("amount", ["0", "499", "499.5", "499.50", "1999.999999", "100000000"])
def test_amount_is_kept_exactly(amount: str) -> None:
    value = MarketAmount.model_validate({"amount": amount, "currency": "INR"})
    assert value.amount == amount
    assert json.loads(value.model_dump_json())["amount"] == amount


@pytest.mark.parametrize(
    "amount",
    [499.5, 499, "-1", "1e3", "NaN", "Infinity", " 499", "4,99", "", "1.", ".5", "1.1234567"],
)
def test_amount_refuses_anything_but_exact_decimal_text(amount: Any) -> None:
    with pytest.raises(ValidationError):
        MarketAmount.model_validate({"amount": amount, "currency": "INR"})


@pytest.mark.parametrize("currency", ["inr", "IN", "INRS", "", "₹"])
def test_currency_is_an_iso_code(currency: str) -> None:
    with pytest.raises(ValidationError):
        MarketAmount.model_validate({"amount": "1", "currency": currency})


def test_a_non_inr_amount_is_kept_with_its_currency() -> None:
    """No conversion: the amount and currency are stored as given (the logic marks it)."""
    value = MarketAmount.model_validate({"amount": "6.99", "currency": "USD"})
    assert (value.amount, value.currency) == ("6.99", "USD")


def test_cannot_measure_is_a_closed_list() -> None:
    assert set(get_args(CannotMeasure)) == {
        "reviews",
        "ratings",
        "product_type",
        "sales_rank",
        "price",
        "currency",
        "too_few_prices",
        "pricing_role_missing",
        "marketplace_unsupported",
        "marketplace_access_pending",
    }
    for model, body in ((ComparableItem, _item()), (ComparableSetOut, _set())):
        with pytest.raises(ValidationError):
            model.model_validate({**body, "cannot_measure": ["buy_box"]})
    with pytest.raises(ValidationError):
        CompetitorsOut.model_validate({"listing_id": str(uuid.uuid4()), "cannot_measure": ["x"]})


def test_cannot_measure_has_no_repeats() -> None:
    with pytest.raises(ValidationError):
        ComparableItem.model_validate(_item(cannot_measure=["reviews", "reviews"]))


@pytest.mark.parametrize("pricing", ["ok", "partial", "role_missing"])
def test_pricing_states(pricing: str) -> None:
    body = _set(pricing=pricing, price_position=None)
    assert ComparableSetOut.model_validate(body).pricing == pricing


def test_unknown_pricing_state_is_refused() -> None:
    with pytest.raises(ValidationError):
        ComparableSetOut.model_validate(_set(pricing="missing"))


@pytest.mark.parametrize("own", ["below", "within", "above"])
def test_price_position(own: str) -> None:
    body = _set()
    body["price_position"]["own"] = own
    out = ComparableSetOut.model_validate(body)
    assert out.price_position is not None
    assert out.price_position.own == own


def test_price_position_may_be_absent() -> None:
    out = ComparableSetOut.model_validate(_set(price_position=None))
    assert out.price_position is None


def test_counts_are_integers_not_floats() -> None:
    with pytest.raises(ValidationError):
        ComparableItem.model_validate(_item(sales_rank=1.5))
    with pytest.raises(ValidationError):
        ComparableItem.model_validate(_item(sales_rank=0))


def test_fetched_at_must_carry_a_timezone() -> None:
    with pytest.raises(ValidationError):
        ComparableSetOut.model_validate(_set(fetched_at="2026-12-14T10:00:00"))


def _position(
    low: str, mid: str, high: str, *, currencies: tuple[str, ...] = ("INR",) * 3
) -> dict[str, Any]:
    return {
        "min": {"amount": low, "currency": currencies[0]},
        "median": {"amount": mid, "currency": currencies[1]},
        "max": {"amount": high, "currency": currencies[2]},
        "own": "within",
    }


@pytest.mark.parametrize(
    "currencies", [("INR", "INR", "USD"), ("USD", "INR", "INR"), ("INR", "EUR", "INR")]
)
def test_price_position_uses_one_currency(currencies: tuple[str, ...]) -> None:
    with pytest.raises(ValidationError):
        PricePositionOut.model_validate(_position("1", "2", "3", currencies=currencies))


@pytest.mark.parametrize(
    ("low", "mid", "high"),
    [("500", "400", "600"), ("100", "700", "600"), ("600", "500", "400"), ("100.01", "100", "200")],
)
def test_price_position_is_ordered(low: str, mid: str, high: str) -> None:
    with pytest.raises(ValidationError):
        PricePositionOut.model_validate(_position(low, mid, high))


@pytest.mark.parametrize(
    ("low", "mid", "high"),
    [("99.5", "100", "1000"), ("100", "100", "100"), ("100.00", "100", "100.0"), ("0", "0.5", "9")],
)
def test_price_position_compares_as_decimal_and_keeps_the_text(
    low: str, mid: str, high: str
) -> None:
    out = PricePositionOut.model_validate(_position(low, mid, high))
    assert (out.min.amount, out.median.amount, out.max.amount) == (low, mid, high)


def test_a_non_inr_position_in_one_currency_is_allowed() -> None:
    out = PricePositionOut.model_validate(_position("5", "6", "7", currencies=("USD",) * 3))
    assert out.median.currency == "USD"


def test_no_price_position_when_the_pricing_role_is_missing() -> None:
    with pytest.raises(ValidationError):
        ComparableSetOut.model_validate(_set(pricing="role_missing"))
    out = ComparableSetOut.model_validate(_set(pricing="role_missing", price_position=None))
    assert out.price_position is None


def test_items_have_unique_asins() -> None:
    with pytest.raises(ValidationError):
        ComparableSetOut.model_validate(_set(items=[_item("B0ABCDEF01"), _item("B0ABCDEF01")]))


def test_items_never_hold_the_own_asin() -> None:
    with pytest.raises(ValidationError):
        ComparableSetOut.model_validate(
            _set(anchor_asin=None, items=[_item("B0ABCDEF01"), _item("B0OWN00001")])
        )


def test_items_never_hold_the_anchor_asin() -> None:
    with pytest.raises(ValidationError):
        ComparableSetOut.model_validate(
            _set(own=None, items=[_item("B0ABCDEF01"), _item("B0OWN00001")])
        )


def test_a_draft_set_with_no_own_asin_and_no_anchor_is_allowed() -> None:
    out = ComparableSetOut.model_validate(_set(anchor_asin=None, own=None))
    assert len(out.items) == 3


def test_product_type_fits_amazon_and_the_engine() -> None:
    """Amazon product types are at most 64 (PRODUCT_TYPE_PATTERN); the engine takes at most 100."""
    assert PRODUCT_TYPE_MAX == 64


def test_attribute_names_are_unique() -> None:
    """The engine's ComparableRef takes a name -> value map, so a repeat would be lost there."""
    with pytest.raises(ValidationError):
        ComparableItem.model_validate(
            _item(
                attributes=[{"name": "color", "value": "Blue"}, {"name": "color", "value": "Red"}]
            )
        )
    out = ComparableItem.model_validate(
        _item(attributes=[{"name": "color", "value": "Blue"}, {"name": "Color", "value": "Red"}])
    )
    assert len(out.attributes) == 2


@pytest.mark.parametrize("reason", ["marketplace_unsupported", "marketplace_access_pending"])
def test_pending_access_is_told_apart_from_unsupported(reason: str) -> None:
    """W3CA-20: a `role_pending` capability is not the same as `no` or `unsupported`."""
    out = CompetitorsOut.model_validate(
        {"listing_id": str(uuid.uuid4()), "cannot_measure": [reason]}
    )
    assert out.cannot_measure == [reason]


# ---- 3.1.0: where a fact comes from, and a range without an own price (T10, T14, T15) ----

AT = "2026-12-28T10:00:00Z"
CATALOG = {"source": "amazon_catalog", "at": AT}
PRICE = {"source": "amazon_price", "at": AT}
RANGE = {
    "min": {"amount": "499", "currency": "INR"},
    "median": {"amount": "649", "currency": "INR"},
    "max": {"amount": "899", "currency": "INR"},
}


def test_an_answer_of_3_0_0_still_reads_and_the_new_fields_are_null() -> None:
    out = ComparableSetOut.model_validate(_set())
    assert out.price_range is None and out.price_position is not None
    assert out.price_position.own_price is None and out.price_position.own_source is None
    assert out.own is not None
    for item in (out.own, *out.items):
        assert item.facts_source is None and item.price_source is None


def test_every_new_field_is_optional_in_the_schema() -> None:
    defs = ComparableSetOut.model_json_schema()["$defs"]
    top = ComparableSetOut.model_json_schema()
    for schema, added in (
        (defs["ComparableItem"], {"facts_source", "price_source"}),
        (defs["PricePositionOut"], {"own_price", "own_source"}),
        (top, {"price_range", "insights"}),
    ):
        assert added <= set(schema["properties"])
        assert added.isdisjoint(schema["required"])


def test_a_fact_carries_its_source_and_time() -> None:
    body = _set(
        items=[_item(facts_source=CATALOG, price_source=PRICE)],
        price_position={
            **RANGE,
            "own": "within",
            "own_price": {"amount": "699", "currency": "INR"},
            "own_source": {"source": "kuinn", "at": AT},
        },
        price_range=RANGE,
    )
    out = ComparableSetOut.model_validate(body)
    assert ComparableSetOut.model_validate_json(out.model_dump_json()) == out
    assert out.items[0].facts_source == FactSourceOut.model_validate(CATALOG)
    assert out.price_position is not None and out.price_position.own_source is not None
    assert out.price_position.own_source.source == "kuinn"


def test_a_source_is_documented_text_and_not_a_closed_list() -> None:
    """A later source is then no major version."""
    assert FactSourceOut.model_validate({"source": "a_later_one", "at": AT}).source
    source = FactSourceOut.model_json_schema()["properties"]["source"]
    assert "enum" not in source and source["type"] == "string"
    for name in ("amazon_catalog", "amazon_price", "amazon_listing", "kuinn"):
        assert f"`{name}`" in source["description"]


@pytest.mark.parametrize(
    "over", [{"source": ""}, {"source": "x" * 65}, {"at": "2026-12-28T10:00:00"}, {"at": None}]
)
def test_a_source_needs_a_name_and_a_time_with_its_zone(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        FactSourceOut.model_validate({**CATALOG, **over})


def test_the_stored_own_price_fits_the_source_model() -> None:
    from app.services.market_data import own_price

    schema = FactSourceOut.model_json_schema()["properties"]["source"]
    assert schema["maxLength"] == own_price.SOURCE_MAX
    for name in (own_price.OWN_FROM_AMAZON, own_price.OWN_FROM_KUINN):
        assert f"`{name}`" in schema["description"]


def test_a_source_never_names_a_price_that_is_not_there() -> None:
    with pytest.raises(ValidationError):
        ComparableItem.model_validate(_item(price=None, price_source=PRICE))
    with pytest.raises(ValidationError):
        PricePositionOut.model_validate({**RANGE, "own": "within", "own_source": CATALOG})


def test_a_range_needs_no_own_price() -> None:
    out = ComparableSetOut.model_validate(_set(price_position=None, price_range=RANGE))
    assert out.price_range is not None and out.price_range.median.amount == "649"


def test_a_range_is_ordered_and_in_one_currency() -> None:
    for over in (
        {"median": {"amount": "900", "currency": "INR"}},
        {"max": {"amount": "899", "currency": "USD"}},
    ):
        with pytest.raises(ValidationError):
            PriceRangeOut.model_validate({**RANGE, **over})
    with pytest.raises(ValidationError):  # the own price is placed in the range's currency
        PricePositionOut.model_validate(
            {**RANGE, "own": "within", "own_price": {"amount": "7", "currency": "USD"}}
        )


def test_no_range_when_the_pricing_role_is_missing() -> None:
    body = _set(pricing="role_missing", price_position=None, price_range=RANGE)
    with pytest.raises(ValidationError):
        ComparableSetOut.model_validate(body)


# ---- a product with no listing (V2 week 2 T15) ----


def test_a_products_answer_names_the_product_and_no_listing() -> None:
    out = ProductResearchOut.model_validate({"product_id": str(uuid.uuid4())})
    assert out.comparables is None and out.last_refresh is None and out.cannot_measure == []
    assert "listing_id" not in ProductResearchOut.model_fields
    with pytest.raises(ValidationError):
        ProductResearchOut.model_validate({"comparables": None})  # the product is always named
    with pytest.raises(ValidationError):
        ProductResearchOut.model_validate(
            {"product_id": str(uuid.uuid4()), "listing_id": str(uuid.uuid4())}
        )


@pytest.mark.parametrize("op", ["competitors_listing_get", "competitors_product_get"])
def test_the_example_answer_names_a_source_and_a_time_for_every_fact(op: str) -> None:
    from app.api.v1.examples import SUCCESS_EXAMPLES

    found = SUCCESS_EXAMPLES[op]["comparables"]
    for item in [*found["items"], *([found["own"]] if found["own"] else [])]:
        assert item["facts_source"]["source"] == "amazon_catalog" and item["facts_source"]["at"]
        assert item["price_source"]["source"] and item["price_source"]["at"]
    place = found["price_position"]
    assert place["own_price"] and place["own_source"]["source"] and place["own_source"]["at"]
    assert found["price_range"] == {k: place[k] for k in ("min", "median", "max")}


# ---- 3.1.0: the insights (T22, T24, T30, T31, T32) ----


def test_the_word_cap_is_the_services() -> None:
    assert MAX_WORDS == WORDS_MAX


def test_the_insights_have_a_brief_or_say_why_not() -> None:
    refused = {"field": "special", "name": "color", "why": "another_brand", "text": "No brief."}
    assert ResearchInsightsOut.model_validate({"brief_refused": refused}).brief is None
    assert ResearchInsightsOut.model_validate({"brief": {"products": 5}}).brief is not None
    for body in ({}, {"brief": {"products": 5}, "brief_refused": refused}):
        with pytest.raises(ValidationError):
            ResearchInsightsOut.model_validate(body)


def test_a_value_of_the_brief_never_stands_without_its_source() -> None:
    fact = {"name": "fit", "label": "fit", "products": [], "of": 5, "source": CATALOG}
    told = {**fact, "value": "Oversized", "value_source": {"source": "kuinn", "at": AT}}
    for facts in ([fact], [told]):
        ResearchInsightsOut.model_validate({"brief": {"products": 5, "facts_first": facts}})
    with pytest.raises(ValidationError):
        body = {"brief": {"products": 5, "facts_first": [{**fact, "value": "Oversized"}]}}
        ResearchInsightsOut.model_validate(body)
