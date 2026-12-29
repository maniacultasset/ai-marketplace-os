"""v2-6 W3CA-19: the neutral market DTOs (`app.adapters.market`) and the pure Amazon parsers
(`app.adapters.amazon.market`). Fixtures are built from the SP-API model fields recorded in the
v2-6 CODE-PLAN (MX-2 getCompetitivePricing v0, MX-4 Catalog Items 2022-04-01).

Proved: a full item; no salesRanks; the product type only from this marketplace's
`productTypes`; a non-INR price kept as given with `cannot_measure: currency`; exact amounts
(`499.50` stays `499.50`; a float, exponent or over-precise amount is no price, never rewritten);
long titles capped and control characters dropped; seller and offer ids never reach a DTO; the
DTO caps and reasons equal the competitor models'; the neutral module is stdlib-only and names no
marketplace."""

from __future__ import annotations

import ast
import dataclasses
import json
from decimal import Decimal
from pathlib import Path
from typing import Any, get_args

import pytest
from app.adapters import market as m
from app.adapters.amazon.market import (
    parse_catalog_item,
    parse_competitive_pricing,
    parse_keyword_results,
)
from app.api.v1.schemas import competitors as schema
from tests.support.fake_marketplace import catalog_attributes, catalog_images

MARKET = "A21TJRUUN4KGV"
OTHER_MARKET = "A1F83G8C2ARO7P"
ASIN = "B0ABCDEF12"
SELLER_ID = "A3FAKESELLER9"


def catalog_item(**over: Any) -> dict[str, Any]:
    item: dict[str, Any] = {
        "asin": ASIN,
        "summaries": [
            {"marketplaceId": OTHER_MARKET, "itemName": "Wrong market", "brand": "Nope"},
            {"marketplaceId": MARKET, "itemName": "Cotton Kurta", "brand": "Acme"},
        ],
        "productTypes": [
            {"marketplaceId": OTHER_MARKET, "productType": "SHIRT"},
            {"marketplaceId": MARKET, "productType": "KURTA"},
        ],
        "classifications": [
            {
                "marketplaceId": MARKET,
                "classifications": [
                    {
                        "displayName": "Kurtas",
                        "classificationId": "1968255031",
                        "parent": {"displayName": "Women", "classificationId": "1953602031"},
                    }
                ],
            }
        ],
        "salesRanks": [
            {
                "marketplaceId": MARKET,
                "classificationRanks": [
                    {"classificationId": "1968255031", "title": "Kurtas", "rank": 42}
                ],
                "displayGroupRanks": [{"websiteDisplayGroup": "apparel", "rank": 9000}],
            }
        ],
    }
    item.update(over)
    return item


def price_entry(
    asin: str = ASIN,
    *,
    amount: Any = Decimal("499.50"),
    currency: str = "INR",
    status: str = "Success",
    prices: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    buy_box = {
        "CompetitivePriceId": "1",
        "condition": "New",
        "offerType": "B2C",
        "sellerId": SELLER_ID,
        "belongsToRequester": False,
        "Price": {
            "ListingPrice": {"CurrencyCode": currency, "Amount": amount},
            "LandedPrice": {"CurrencyCode": currency, "Amount": Decimal("549.50")},
            "Shipping": {"CurrencyCode": currency, "Amount": Decimal("50.00")},
        },
    }
    return {
        "status": status,
        "ASIN": asin,
        "Product": {
            "Identifiers": {"MarketplaceASIN": {"MarketplaceId": MARKET, "ASIN": asin}},
            "CompetitivePricing": {
                "CompetitivePrices": prices if prices is not None else [buy_box],
                "NumberOfOfferListings": [{"condition": "New", "Count": 3}],
            },
        },
    }


def _item(item: Any, **kw: Any) -> m.CatalogItemRead:
    read = parse_catalog_item(item, marketplace_id=MARKET, **kw)
    assert read is not None
    return read


def _pricing(*entries: dict[str, Any], asins: tuple[str, ...] = (ASIN,)) -> dict[str, Any]:
    return parse_competitive_pricing({"payload": list(entries)}, asins=asins, currency="INR")


# ---- the catalog item ----


def test_full_item() -> None:
    read = parse_catalog_item(catalog_item(), marketplace_id=MARKET)
    assert read == m.CatalogItemRead(
        asin=ASIN,
        title="Cotton Kurta",
        brand="Acme",
        product_type="KURTA",
        browse_node="1968255031",
        sales_rank=42,
    )


def test_no_sales_ranks() -> None:
    read = parse_catalog_item(catalog_item(salesRanks=None), marketplace_id=MARKET)
    assert read is not None and read.sales_rank is None
    assert read.cannot_measure == ("sales_rank",)


def test_rank_for_the_anchor_node_only() -> None:
    item = catalog_item()
    assert _item(item, rank_node="999").sales_rank is None
    assert _item(item, rank_node="1968255031").sales_rank == 42


@pytest.mark.parametrize("rank", [0, -1, True, 4.0, "42", None])
def test_unreadable_rank_is_none(rank: Any) -> None:
    item = catalog_item()
    item["salesRanks"][0]["classificationRanks"][0]["rank"] = rank
    assert _item(item).sales_rank is None


def test_product_type_only_from_this_marketplace() -> None:
    """Guard-must-fail: take the first `productTypes` entry and this sees SHIRT."""
    only_other = catalog_item(productTypes=[{"marketplaceId": OTHER_MARKET, "productType": "X"}])
    read = parse_catalog_item(only_other, marketplace_id=MARKET)
    assert read is not None and read.product_type is None
    assert "product_type" in read.cannot_measure
    assert _item(catalog_item()).product_type == "KURTA"


def test_product_type_never_from_summaries() -> None:
    item = catalog_item(productTypes=None)
    item["summaries"][1]["productType"] = "KURTA"
    assert _item(item).product_type is None


@pytest.mark.parametrize("value", ["kurta", "KURTA-1", "K" * 65, "", 7])
def test_product_type_must_fit_the_pattern(value: Any) -> None:
    item = catalog_item(productTypes=[{"marketplaceId": MARKET, "productType": value}])
    assert _item(item).product_type is None


def family(*rows: Any, market: str = MARKET) -> list[dict[str, Any]]:
    return [{"marketplaceId": market, "relationships": list(rows)}]


def variation(*parents: Any, **over: Any) -> dict[str, Any]:
    return {"type": "VARIATION", "parentAsins": list(parents), **over}


def test_the_parent_of_a_size_or_colour() -> None:
    theme = {"attributes": ["color", "size"], "theme": "SIZE/COLOR"}
    item = catalog_item(
        relationships=[
            *family(variation("B0WRONGMKT"), market=OTHER_MARKET),
            *family(
                {"type": "PACKAGE_HIERARCHY", "parentAsins": ["B0THEBOX01"]},
                variation("not an asin", "B0PARENT01", "B0PARENT02", variationTheme=theme),
            ),
        ]
    )
    assert _item(item).parent_asin == "B0PARENT01"
    # and nothing else of the read changes
    assert dataclasses.replace(_item(item), parent_asin=None) == _item(catalog_item())


@pytest.mark.parametrize(
    "relationships",
    [
        None,
        "x",
        [],
        [None, 3],
        family(),
        family(None, "x"),
        [{"marketplaceId": MARKET, "relationships": "x"}],
        family(variation("B0PARENT01"), market=OTHER_MARKET),
        family({"type": "PACKAGE_HIERARCHY", "parentAsins": ["B0THEBOX01"]}),
        family({"parentAsins": ["B0PARENT01"]}),
        family({"type": "VARIATION", "childAsins": ["B0CHILD001"]}),
        family({"type": "VARIATION", "parentAsins": "B0PARENT01"}),
        family(variation(None, 7, "b0parent01", "B0PARENT012")),
    ],
)
def test_guard_no_readable_parent_is_todays_item(relationships: Any) -> None:
    """Guard: true before the family was read too. Anything but a variation parent of this
    marketplace gives exactly the item without relationships, and never raises."""
    assert _item(catalog_item(relationships=relationships)) == _item(catalog_item())


def test_a_bad_parent_is_refused() -> None:
    with pytest.raises(ValueError, match="refused parent ASIN"):
        m.CatalogItemRead(asin=ASIN, title="Kurta", parent_asin="b0parent01")


def test_leaf_node_not_the_parent() -> None:
    read = parse_catalog_item(catalog_item(), marketplace_id=MARKET)
    assert read is not None and read.browse_node == "1968255031"


def test_long_title_capped_and_cleaned() -> None:
    item = catalog_item()
    item["summaries"][1]["itemName"] = "‮A\x07" + "k" * 600
    item["summaries"][1]["brand"] = "Café   Co"
    read = parse_catalog_item(item, marketplace_id=MARKET)
    assert read is not None and read.title is not None
    assert len(read.title) == schema.TITLE_MAX
    assert read.title.startswith("Ak") and "‮" not in read.title and "\x07" not in read.title
    assert read.brand == "Café Co"  # NFC, spaces folded


@pytest.mark.parametrize("asin", [None, "", "b0abcdef12", "B0ABCDEF1", 12])
def test_item_without_a_readable_asin_is_none(asin: Any) -> None:
    assert parse_catalog_item(catalog_item(asin=asin), marketplace_id=MARKET) is None


@pytest.mark.parametrize("body", [None, [], "x", {"asin": ASIN, "summaries": "x"}, {"asin": ASIN}])
def test_catalog_parser_is_total(body: Any) -> None:
    read = parse_catalog_item(body, marketplace_id=MARKET)
    assert read is None or read.title is None


# ---- the facts and the image count (V2 week 2 T20) ----


def _facts(images: Any = None, **attributes: Any) -> dict[str, str]:
    over = {"attributes": catalog_attributes(**attributes)}
    return _read(over if images is None else {**over, "images": images})


def _read(over: dict[str, Any]) -> dict[str, str]:
    read = parse_catalog_item(catalog_item(**over), marketplace_id=MARKET)
    assert read is not None
    assert len(read.attributes) == len(dict(read.attributes))  # each name once
    assert set(dict(read.attributes)) <= set(m.FACT_NAMES)
    return dict(read.attributes)


def test_the_short_list_of_facts_and_the_image_count() -> None:
    facts = _facts(
        catalog_images(6),
        target_gender="male",
        department="Men",
        age_range_description="Adult",
        fit_type="Oversized",
        fabric_type="100% Cotton",
        sleeve_length_description="Half Sleeve",
        pattern="Solid",
        neck_style="Round Neck",
        color="Black",
        bullet_point=["Heavy 220 GSM fabric", "Wash cold"],
        list_price=999,
        manufacturer="RiverTee Mills",
    )
    assert facts == {
        "gender": "men",
        "fit": "Oversized",
        "fabric": "100% Cotton",
        "sleeve": "Half Sleeve",
        "pattern": "Solid",
        "gsm": "220",
        "neck": "Round Neck",
        "color": "Black",
        "image_count": "6",
    }


def test_the_swatch_and_the_second_size_of_a_picture_are_not_counted() -> None:
    images = catalog_images(6)
    assert len(images[0]["images"]) == 14
    assert _read({"images": images}) == {"image_count": "6"}
    assert _read({"images": catalog_images(0)}) == {}  # only the swatch: not known, never 0


@pytest.mark.parametrize(
    "images",
    [
        None,
        "x",
        [],
        [{"marketplaceId": MARKET}],
        [{"marketplaceId": MARKET, "images": []}],
        [{"marketplaceId": MARKET, "images": [None, "x", {"variant": 7}, {"variant": " "}]}],
        [{"marketplaceId": OTHER_MARKET, "images": [{"variant": "MAIN"}]}],
    ],
)
def test_no_readable_picture_is_not_known_never_zero(images: Any) -> None:
    assert _read({"images": images}) == {}


def test_no_image_link_is_kept() -> None:
    read = parse_catalog_item(catalog_item(images=catalog_images(3)), marketplace_id=MARKET)
    assert read is not None and "http" not in json.dumps(dataclasses.asdict(read))


@pytest.mark.parametrize(
    ("said", "want"),
    [
        (("female", "Women", "Adult"), "women"),
        (("female", "womens", None), "women"),
        ((None, "Men's", None), "men"),
        (("male", "Boys", "Kid"), "boys"),
        (("female", "Girls", "Kid"), "girls"),
        (("unisex", "unisex-adult", "Adult"), "unisex"),
        (("unisex", None, "Kid"), "kids"),
        (("unisex", "Baby", "Baby"), "baby"),
        (("male", "baby-boys", "Infant"), "baby"),
        # sellers write `Girls` on women's wear: the age decides, and with none it stays open
        (("female", "Girls", "Adult"), "women"),
        (("female", "Girls", None), "female"),
        (("male", None, None), "male"),
        # two things said: not known
        (("male", "Women", "Adult"), None),
        (("unisex", "Men", "Adult"), None),
        (("female", "Women", "Kid"), "female"),
        ((None, None, "Adult"), None),
        (("all", "Everyone", "n/a"), None),
    ],
)
def test_who_it_is_for(said: tuple[str | None, ...], want: str | None) -> None:
    names = ("target_gender", "department", "age_range_description")
    given = {n: v for n, v in zip(names, said, strict=True) if v is not None}
    assert _facts(**given).get("gender") == want


@pytest.mark.parametrize(
    ("texts", "want"),
    [
        (["180 GSM cotton"], "180"),
        (["Made of 240gsm terry"], "240"),
        (["180 GSM", "Our 180 gsm fabric"], "180"),
        (["180 GSM", "220 GSM"], None),
        (["180-200 GSM"], None),
        (["180 to 200 GSM"], None),
        (["180 \N{EN DASH} 200 GSM"], None),
        (["220 GSM +/- 10 GSM"], "220"),
        (["220 +/- 10 GSM"], None),
        (["1800 GSM", "2,180 GSM", "1.80 GSM", "5 GSM"], None),
        (["GSM is high"], None),
        (["Weight 180 g"], None),
    ],
)
def test_the_fabric_weight_is_the_one_number_said_as_gsm(texts: list[str], want: Any) -> None:
    assert _facts(bullet_point=texts).get("gsm") == want


def test_only_a_short_plain_value_is_a_fact() -> None:
    """A long value is another seller's sentence: it is left out, never cut and kept."""
    assert _facts(fabric_type="Soft and airy cotton that you will love all summer") == {}
    assert _facts(fabric_type="C" * 51) == {}
    assert _facts(pattern="N/A", color="-", fit_type="  ", neck_style="") == {}
    assert _facts(fit_type=7, color=True) == {}
    # the material stands in when the fabric says nothing
    assert _facts(fabric_type="N/A", material="Cotton")["fabric"] == "Cotton"
    assert _facts(fabric_type="60% Cotton, 40% Linen", material="x")["fabric"].startswith("60%")


def test_two_values_of_one_fact_are_both_kept() -> None:
    assert _facts(material=["Cotton", "cotton", "Polyester"])["fabric"] == "Cotton, Polyester"


def test_only_this_marketplace_and_english_are_read() -> None:
    rows = [
        {"value": "Slim", "marketplace_id": OTHER_MARKET},
        {"value": "\u0928\u093f\u092f\u092e\u093f\u0924", "language_tag": "hi_IN"},
        {"value": "Regular", "language_tag": "en_IN", "marketplace_id": MARKET},
    ]
    assert _read({"attributes": {"fit_type": rows}}) == {"fit": "Regular"}


@pytest.mark.parametrize(
    "attributes",
    [
        None,
        [],
        "x",
        {"fit_type": None, "color": "Red", "pattern": {"value": "Solid"}},
        {"fit_type": [None, "Slim", {}, {"value": None}, {"value": ["Slim"]}, {"value": {}}]},
    ],
)
def test_unreadable_attributes_give_no_fact(attributes: Any) -> None:
    assert _read({"attributes": attributes}) == {}


def test_long_texts_are_read_in_bounded_time() -> None:
    import time

    begun = time.monotonic()
    noisy = ["1" * 200_000, "180 " * 50_000, "180" + " " * 200_000, "180 to " * 50_000] * 20
    _facts(bullet_point=noisy, product_description="9" * 1_000_000)
    assert time.monotonic() - begun < 2


def test_keyword_results_keep_order_and_drop_repeats_and_junk() -> None:
    other = catalog_item(asin="B0ZZZZZZ99")
    body = {"items": [catalog_item(), "junk", {"asin": "bad"}, other, catalog_item()]}
    reads = parse_keyword_results(body, marketplace_id=MARKET, rank_node="1968255031")
    assert [r.asin for r in reads] == [ASIN, "B0ZZZZZZ99"]
    assert parse_keyword_results(None, marketplace_id=MARKET) == ()


# ---- the competitive price ----


def test_price_exactly_as_given() -> None:
    (read,) = _pricing(price_entry()).values()
    assert read.price == m.MarketAmount("499.50", "INR")
    assert read.cannot_measure == ()


def test_listing_price_is_used_never_landed_or_a_sum() -> None:
    (read,) = _pricing(price_entry()).values()
    assert read.price is not None and read.price.amount == "499.50"  # not 549.50 nor 549.5


@pytest.mark.parametrize(
    ("amount", "text"),
    [
        (Decimal("499"), "499"),
        (499, "499"),
        (Decimal("0.5"), "0.5"),
        (Decimal("1234.123456"), "1234.123456"),
        (Decimal("999999999999.99"), "999999999999.99"),
    ],
)
def test_exact_amount_texts(amount: Any, text: str) -> None:
    (read,) = _pricing(price_entry(amount=amount)).values()
    assert read.price is not None and read.price.amount == text


@pytest.mark.parametrize(
    "amount",
    [
        499.5,  # a float has lost Amazon's text
        True,
        Decimal("-1.00"),
        Decimal("-0"),
        Decimal("1E+3"),
        Decimal("0.0000001"),
        Decimal("1.1234567"),
        Decimal("1000000000000"),
        Decimal("NaN"),
        Decimal("Infinity"),
        "499.50",
        None,
    ],
)
def test_unusable_amount_is_no_price_never_rewritten(amount: Any) -> None:
    (read,) = _pricing(price_entry(amount=amount)).values()
    assert read.price is None and read.cannot_measure == ("price",)


def test_non_inr_kept_as_given_with_currency_reason() -> None:
    (read,) = _pricing(price_entry(currency="USD", amount=Decimal("5.99"))).values()
    assert read.price == m.MarketAmount("5.99", "USD")
    assert read.cannot_measure == ("currency",)


@pytest.mark.parametrize("currency", ["inr", "IN", "RUPEE", None])
def test_unreadable_currency_is_no_price(currency: Any) -> None:
    entry = price_entry()
    entry["Product"]["CompetitivePricing"]["CompetitivePrices"][0]["Price"]["ListingPrice"][
        "CurrencyCode"
    ] = currency
    (read,) = _pricing(entry).values()
    assert read.price is None and read.cannot_measure == ("price",)


@pytest.mark.parametrize("status", ["success", "ClientError", "", None])
def test_status_other_than_success_is_no_price(status: Any) -> None:
    (read,) = _pricing(price_entry(status=status)).values()
    assert read.price is None and read.cannot_measure == ("price",)


def test_used_buy_box_is_ignored() -> None:
    used = {
        "CompetitivePriceId": "2",
        "condition": "Used",
        "Price": {"ListingPrice": {"CurrencyCode": "INR", "Amount": Decimal("10.00")}},
    }
    (read,) = _pricing(price_entry(prices=[used])).values()
    assert read.price is None


@pytest.mark.parametrize(
    "over",
    [
        {"condition": "Used"},
        {"condition": "New", "offerType": "B2B"},
        {},  # CODE-PLAN T12: `condition == "New"`; only offerType may be absent (fail closed)
        {"condition": None},
        {"condition": "new"},
    ],
)
def test_new_b2c_entry_only(over: dict[str, Any]) -> None:
    entry = {
        "CompetitivePriceId": "1",
        "Price": {"ListingPrice": {"CurrencyCode": "INR", "Amount": Decimal("10.00")}},
        **over,
    }
    (read,) = _pricing(price_entry(prices=[entry])).values()
    assert read.price is None


def test_new_entry_without_offer_type_counts() -> None:
    entry = {
        "CompetitivePriceId": "1",
        "condition": "New",
        "Price": {"ListingPrice": {"CurrencyCode": "INR", "Amount": Decimal("10.00")}},
    }
    (read,) = _pricing(price_entry(prices=[entry])).values()
    assert read.price == m.MarketAmount("10.00", "INR")


def test_every_requested_asin_answered_and_others_ignored() -> None:
    reads = _pricing(
        price_entry("B0ZZZZZZ99", amount=Decimal("1.00")),
        price_entry("B0NOTASKED", amount=Decimal("2.00")),
        asins=(ASIN, "B0ZZZZZZ99"),
    )
    assert list(reads) == [ASIN, "B0ZZZZZZ99"]
    assert reads[ASIN].price is None and reads[ASIN].cannot_measure == ("price",)
    assert reads["B0ZZZZZZ99"].price == m.MarketAmount("1.00", "INR")


@pytest.mark.parametrize("body", [None, [], {"payload": "x"}, {"payload": [None, 3, {}]}])
def test_pricing_parser_is_total(body: Any) -> None:
    reads = parse_competitive_pricing(body, asins=[ASIN], currency="INR")
    assert reads[ASIN].price is None


def test_ids_never_reach_a_dto() -> None:
    """Guard-must-fail: copy `sellerId` onto a DTO and the scan finds it."""
    reads = [
        *_pricing(price_entry()).values(),
        parse_catalog_item(catalog_item(), marketplace_id=MARKET),
    ]
    text = json.dumps([dataclasses.asdict(r) for r in reads if r is not None])
    for word in ("sellerId", "SellerId", "offerIdentifier", "belongsToRequester", SELLER_ID):
        assert word not in text, word


# ---- the DTOs equal the competitor models ----


def test_caps_and_reasons_equal_the_models() -> None:
    assert m.TITLE_MAX == schema.TITLE_MAX
    assert m.TEXT_MAX == schema.TEXT_MAX
    assert m.NAME_MAX == schema.NAME_MAX
    assert m.PRODUCT_TYPE_MAX == schema.PRODUCT_TYPE_MAX
    assert m.MAX_ATTRIBUTES == schema.MAX_ATTRIBUTES
    assert get_args(m.CannotMeasure) == get_args(schema.CannotMeasure)


def test_every_parsed_value_fits_the_models() -> None:
    raw = catalog_item(
        attributes=catalog_attributes(fit_type="Slim", color="\u202eRed\x07", pattern="S" * 300),
        images=catalog_images(9),
    )
    item = parse_catalog_item(raw, marketplace_id=MARKET)
    (price,) = _pricing(price_entry()).values()
    assert item is not None and item.title is not None and price.price is not None
    model = schema.ComparableItem(
        asin=item.asin,
        title=item.title,
        brand=item.brand,
        product_type=item.product_type,
        sales_rank=item.sales_rank,
        browse_node=item.browse_node,
        price=schema.MarketAmount(amount=price.price.amount, currency=price.price.currency),
        attributes=[{"name": n, "value": v} for n, v in item.attributes],
        cannot_measure=[*item.cannot_measure, *price.cannot_measure],
    )
    kept = {a.name: a.value for a in model.attributes}
    assert kept == {"fit": "Slim", "color": "Red", "image_count": "9"}
    assert model.price is not None and model.price.amount == "499.50"


def test_amount_pattern_equals_the_model() -> None:
    field = schema.MarketAmount.model_fields["amount"]
    (pattern,) = [x.pattern for x in field.metadata if getattr(x, "pattern", None)]
    assert pattern == f"^{m.AMOUNT_PATTERN.pattern}$"


@pytest.mark.parametrize(("amount", "currency"), [("1e3", "INR"), ("-1", "INR"), ("1", "inr")])
def test_market_amount_refuses_bad_text(amount: str, currency: str) -> None:
    with pytest.raises(ValueError):
        m.MarketAmount(amount, currency)


# ---- the neutral module stays neutral ----


def test_neutral_module_is_stdlib_only_and_names_no_marketplace() -> None:
    import sys

    source = Path(m.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    roots = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            roots.add(node.module.split(".")[0])
    assert roots <= set(sys.stdlib_module_names) | {"__future__"}, roots
    lowered = source.lower()
    for name in ("amazon", "flipkart", "myntra", "ajio", "meesho", "sp-api"):
        assert name not in lowered, name
