"""W3CA-23 and W3CA-24: the pure comparable selection and price position
(`app.services.market_data.comparables`; PLAN AC6, D7, D8).

Anchor: standalone, else the first child by SKU with an ASIN, never a parent. Query: at most 3
terms, the listing's search terms first, then primary high/medium, then title words. Selection: same product
type only (typeless dropped; no target keeps nothing), own ASIN and own brand out, duplicates out,
sales rank then ASIN, at most 10. Price position: plain min/median/max in one currency, below,
within or above, else one closed reason; no fee, margin or band anywhere.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path
from typing import get_args

import pytest
from app.adapters.market import CannotMeasure, CatalogItemRead, MarketAmount
from app.api.v1.schemas import competitors as models
from app.services.market_data import comparables as c
from app.services.market_data.title_facts import TitleFacts
from hypothesis import given, settings
from hypothesis import strategies as st

PT = "PANTS"


@dataclass(frozen=True)
class Item:
    item_role: str
    seller_sku: str
    external_id: str | None = None


def _cand(
    asin: str,
    *,
    rank: int | None = None,
    brand: str | None = "Other",
    product_type: str | None = PT,
    title: str | None = "A pair of trousers",
) -> CatalogItemRead:
    return CatalogItemRead(
        asin=asin, title=title, brand=brand, product_type=product_type, sales_rank=rank
    )


def _inr(amount: str) -> MarketAmount:
    return MarketAmount(amount, "INR")


# ---- the pins ----


def test_caps_and_reasons_equal_the_models() -> None:
    assert c.MAX_COMPARABLES == models.MAX_COMPARABLES
    assert c.MAX_QUERY_TERMS == models.MAX_QUERY_TERMS
    assert set(get_args(CannotMeasure)) == set(get_args(models.CannotMeasure))
    assert set(c.CANNOT_MEASURE_ALWAYS) == {"reviews", "ratings"}
    assert set(get_args(c.PricePlace)) == set(get_args(models.PricePlace))


def test_the_module_names_no_fee_margin_band_or_float() -> None:
    source = Path(c.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert "float" not in names
    code = "\n".join(
        line for line in source.splitlines() if not line.lstrip().startswith(("#", '"', "-"))
    )
    body = code[code.index("__all__") :]
    for word in ("fee", "margin", "band", "threshold", "paise"):
        assert word not in body.lower(), word


# ---- anchor (D8) ----


def test_anchor_is_the_standalone_item() -> None:
    standalone = Item("standalone", "S-1")
    assert c.anchor_item([Item("child", "A", "B000000001"), standalone]) is standalone


def test_anchor_is_the_first_child_by_sku_with_an_asin() -> None:
    items = [
        Item("parent", "P", "B0000000P0"),
        Item("child", "C", "B000000003"),
        Item("child", "A"),
        Item("child", "B", "B000000002"),
    ]
    anchor = c.anchor_item(items)
    assert anchor is not None and anchor.seller_sku == "B"


def test_anchor_of_a_draft_family_is_the_first_child_by_sku() -> None:
    anchor = c.anchor_item([Item("parent", "P"), Item("child", "Z"), Item("child", "M")])
    assert anchor is not None and anchor.seller_sku == "M"


def test_only_parents_give_no_anchor() -> None:
    assert c.anchor_item([Item("parent", "P", "B0000000P0")]) is None
    assert c.anchor_item([]) is None


def test_target_type_is_the_anchor_asin_else_the_template() -> None:
    assert c.target_product_type("PANTS", "SHORTS") == "PANTS"
    assert c.target_product_type(None, "SHORTS") == "SHORTS"  # a draft (no ASIN)
    assert c.target_product_type(" ", None) is None
    assert c.target_product_type(None, None) is None


# ---- query (max 3 terms) ----


def _cluster(kind: str, *terms: tuple[str, str]) -> dict[str, object]:
    return {"kind": kind, "terms": [{"term": t, "relevance": r} for t, r in terms]}


def test_a_listings_own_search_terms_come_before_the_category_names() -> None:
    """The primary cluster holds bare category names. Searching by them first would compare a
    women's listing with men's products, so a keyword set changes no search the listing's own
    terms can make."""
    clusters = [_cluster("primary", ("shorts", "high"))]
    own = ["women denim shorts", "high waist shorts"]
    assert c.build_query(clusters, own, "Women Denim Shorts") == tuple(own)
    assert c.build_query(clusters, own, None) == c.build_query(None, own, None)


def test_without_search_terms_the_query_is_the_primary_high_and_medium_terms() -> None:
    clusters = [
        _cluster("material", ("linen", "high")),
        _cluster(
            "primary",
            ("cotton trousers", "high"),
            ("chinos", "low"),
            ("formal pants", "medium"),
            ("wrong one", "wrong"),
            ("Cotton Trousers", "high"),
            ("slim pants", "high"),
            ("fourth", "high"),
        ),
    ]
    assert c.build_query(clusters, [" "], "Title words") == (
        "cotton trousers",
        "formal pants",
        "slim pants",
    )


def test_query_falls_back_to_title_words() -> None:
    low_only = [_cluster("primary", ("chinos", "low"))]
    assert c.build_query(low_only, ["a", " ", "b", "A", "c", "d"], "t") == ("a", "b", "c")
    assert c.build_query(low_only, [], "Navy chinos") == ("Navy", "chinos")
    assert c.build_query(None, [], "  Men's   slim​ chinos navy ") == (
        "Men's",
        "slim",
        "chinos",
    )
    assert c.build_query(None, None, None) == ()


def _client_takes(term: str) -> bool:
    """`SpApiClient.search_catalog_keywords`' own keyword check."""
    from app.adapters.amazon.client import KEYWORD_MAX_LENGTH

    return (
        term.isprintable()
        and bool(term.strip())
        and len(term) <= KEYWORD_MAX_LENGTH
        and ("," not in term)
    )


def test_query_terms_fit_the_keyword_search() -> None:
    """A comma, a term over 100 characters or an unprintable character would make the client
    refuse the whole search (a bare ValueError the job cannot map)."""
    from app.adapters.amazon.client import KEYWORD_MAX_LENGTH

    assert c.QUERY_TERM_MAX == KEYWORD_MAX_LENGTH
    assert c.build_query(None, [], "Denim, Slim Fit Jeans") == ("Denim", "Slim", "Fit")
    assert c.build_query(None, ["Denim, slim fit", "x" * 150], None) == (
        "Denim",
        "slim fit",
        "x" * 100,
    )
    assert c.build_query(None, [",", " , ,"], "Linen\ue000 shirt") == ("Linen", "shirt")
    assert c.build_query(None, ["\ue000"], None) == ()


@settings(max_examples=300, deadline=None)
@given(
    st.lists(st.text(max_size=160), max_size=6),
    st.lists(st.text(max_size=160), max_size=6),
    st.text(max_size=300),
)
def test_every_query_term_is_one_the_client_takes(
    primary: list[str], terms: list[str], title: str
) -> None:
    clusters = [_cluster("primary", *((t, "high") for t in primary))]
    for term in c.build_query(clusters, terms, title):
        assert _client_takes(term), term


def test_query_ignores_malformed_cluster_json() -> None:
    clusters: list[object] = [
        "x",
        {"kind": "primary", "terms": "nope"},
        {"kind": "primary", "terms": [1, {"term": 5, "relevance": "high"}]},
    ]
    assert c.build_query(clusters, ["kept"], None) == ("kept",)  # type: ignore[arg-type]


# ---- selection (AC6) ----


def test_same_product_type_only_and_typeless_dropped() -> None:
    out = c.select_comparables(
        [_cand("B000000001"), _cand("B000000002", product_type="SHORTS"),
         _cand("B000000003", product_type=None)],
        own_asins=[], own_brand=None, product_type=PT,
    )  # fmt: skip
    assert [i.asin for i in out.items] == ["B000000001"]
    assert out.cannot_measure == ()


def test_no_target_type_keeps_nothing_and_says_why() -> None:
    out = c.select_comparables(
        [_cand("B000000001")], own_asins=[], own_brand=None, product_type=None
    )
    assert out.items == ()
    assert out.cannot_measure == ("product_type",)


def test_own_asin_and_anchor_are_out() -> None:
    out = c.select_comparables(
        [_cand("B000000001"), _cand("B000000002"), _cand("B000000003")],
        own_asins=["B000000001", None, "B000000003"], own_brand=None, product_type=PT,
    )  # fmt: skip
    assert [i.asin for i in out.items] == ["B000000002"]


@pytest.mark.parametrize(
    ("own", "theirs"),
    [("NIKE", "nike"), (" Allen  Solly ", "allen solly"), ("कुइन", "कुइन"), ("Straße", "STRASSE")],
)
def test_own_brand_is_out_case_folded(own: str, theirs: str) -> None:
    out = c.select_comparables(
        [_cand("B000000001", brand=theirs), _cand("B000000002", brand=None)],
        own_asins=[], own_brand=own, product_type=PT,
    )  # fmt: skip
    assert [i.asin for i in out.items] == ["B000000002"]


def test_a_candidate_without_a_title_cannot_be_stored_and_is_dropped() -> None:
    out = c.select_comparables(
        [_cand("B000000001", title=None)], own_asins=[], own_brand=None, product_type=PT
    )
    assert out.items == ()


def test_rank_order_none_last_then_asin_and_duplicates_out() -> None:
    out = c.select_comparables(
        [
            _cand("B000000009"),
            _cand("B000000005", rank=30),
            _cand("B000000004", rank=7),
            _cand("B000000006", rank=7),
            _cand("B000000001"),
            _cand("B000000005", rank=2),  # a repeat: its best rank wins, once
        ],
        own_asins=[], own_brand=None, product_type=PT,
    )  # fmt: skip
    assert [i.asin for i in out.items] == [
        "B000000005",
        "B000000004",
        "B000000006",
        "B000000001",
        "B000000009",
    ]
    assert out.items[0].sales_rank == 2


def test_at_most_ten_and_a_short_list_is_kept_whole() -> None:
    many = [_cand(f"B{n:09d}", rank=n + 1) for n in range(25)]
    out = c.select_comparables(many, own_asins=[], own_brand=None, product_type=PT)
    assert [i.asin for i in out.items] == [f"B{n:09d}" for n in range(10)]
    few = c.select_comparables(many[:4], own_asins=[], own_brand=None, product_type=PT)
    assert len(few.items) == 4


def test_deterministic_whatever_the_input_order() -> None:
    items = [_cand(f"B{n:09d}", rank=(n % 3) or None) for n in range(15)]
    first = c.select_comparables(items, own_asins=[], own_brand=None, product_type=PT)
    again = c.select_comparables(items[::-1], own_asins=[], own_brand=None, product_type=PT)
    assert first == again


def test_selection_fits_the_frozen_set_model() -> None:
    items = [_cand(f"B{n:09d}", rank=n + 1) for n in range(12)]
    own = "B000000000"
    out = c.select_comparables(items, own_asins=[own], own_brand=None, product_type=PT)
    models.ComparableSetOut.model_validate(
        {
            "id": "00000000-0000-0000-0000-000000000001",
            "fetched_at": "2026-12-14T10:00:00Z",
            "anchor_asin": own,
            "items": [{"asin": i.asin, "title": i.title} for i in out.items],
            "pricing": "ok",
            "partial": False,
        }
    )


OWN_FACTS = TitleFacts(gender="men", fit="oversized", fabric="cotton", sleeve="short sleeve")
RIVER = "RiverTee Men's Oversized Cotton T-Shirt"
FOUND = [
    _cand("B0SIZE0001", brand="RiverTee", title=f"{RIVER} (Small)", rank=10),
    _cand("B0SIZE0002", brand="RiverTee", title=f"{RIVER} (Medium)", rank=11),
    _cand("B0SIZE0003", brand="RiverTee", title=f"{RIVER} (Large)", rank=12),
    _cand("B0WOMEN001", brand="Hill", rank=1,
          title="Hill Women's Oversized Cotton T-Shirt Half Sleeve"),
    _cand("B0ONEFACT1", brand="Lake", title="Lake Men's Cotton Polo Shirt", rank=2),
    _cand("B0THREE001", brand="Peak", rank=900,
          title="Peak Men's Oversized Cotton T-Shirt Half Sleeve"),
]  # fmt: skip


def test_gender_then_shared_facts_then_rank_one_per_family() -> None:
    """V2 week 2 T12: with the product's facts, the most similar products come first."""
    out = c.select_comparables(
        FOUND, own_asins=[], own_brand="Mine", product_type=PT, own_facts=OWN_FACTS
    )
    assert [i.asin for i in out.items] == ["B0THREE001", "B0SIZE0001", "B0ONEFACT1"]


def test_without_the_products_facts_the_order_is_the_sales_rank() -> None:
    out = c.select_comparables(FOUND, own_asins=[], own_brand="Mine", product_type=PT)
    assert [i.sales_rank for i in out.items] == [1, 2, 10, 11, 12, 900]


def test_the_facts_loosen_no_other_rule() -> None:
    """Own ASIN, own brand, another type, no title and a repeat stay out, however alike."""
    title = "Men's Oversized Cotton T-Shirt Half Sleeve"
    out = c.select_comparables(
        [
            _cand("B000000001", title=title),
            _cand("B000000002", title=title, brand="MINE"),
            _cand("B000000003", title=title, product_type="SHORTS"),
            _cand("B000000004", title=None),
            _cand("B000000005", title=title, brand=None, rank=9),
            _cand("B000000005", title=title, brand=None, rank=3),
        ],
        own_asins=["B000000001"], own_brand="Mine", product_type=PT, own_facts=OWN_FACTS,
    )  # fmt: skip
    assert [(i.asin, i.sales_rank) for i in out.items] == [("B000000005", 3)]
    none = c.select_comparables(
        FOUND, own_asins=[], own_brand=None, product_type=None, own_facts=OWN_FACTS
    )
    assert none == c.Selection((), ("product_type",))


def test_sizes_are_joined_before_the_ten_are_counted() -> None:
    sizes = [_cand(f"B0SIZE{n:04d}", title=f"Men's Tee Size {n}", rank=n + 1) for n in range(30)]
    others = [_cand(f"B0MORE{n:04d}", title=f"Men's Tee No {n}", rank=n + 99) for n in range(12)]
    out = c.select_comparables(
        [*sizes, *others], own_asins=[], own_brand=None, product_type=PT, own_facts=TitleFacts()
    )
    assert [i.asin for i in out.items] == ["B0SIZE0000", *(f"B0MORE{n:04d}" for n in range(9))]


ASINS = st.from_regex(r"B0000000[0-9A-C]{2}", fullmatch=True)
CANDIDATES = st.lists(
    st.builds(
        _cand,
        ASINS,
        rank=st.none() | st.integers(1, 50),
        brand=st.none() | st.sampled_from(["Own", "own", "Other", "x"]),
        product_type=st.none() | st.sampled_from([PT, "SHORTS"]),
        title=st.none() | st.just("t"),
    ),
    max_size=40,
)


@settings(max_examples=200, deadline=None)
@given(CANDIDATES, st.none() | st.sampled_from([PT, "SHORTS"]), st.lists(ASINS, max_size=3))
def test_property_never_raises_and_stays_a_sorted_subset(
    candidates: list[CatalogItemRead], target: str | None, own: list[str]
) -> None:
    out = c.select_comparables(candidates, own_asins=own, own_brand="OWN", product_type=target)
    assert len(out.items) <= 10
    assert all(i in candidates for i in out.items)
    asins = [i.asin for i in out.items]
    assert len(asins) == len(set(asins)) and not set(asins) & set(own)
    keys = [(i.sales_rank is None, i.sales_rank or 0, i.asin) for i in out.items]
    assert keys == sorted(keys)
    assert all(i.product_type == target and i.brand not in ("Own", "own") for i in out.items)


# ---- price position (W3CA-24) ----


def test_below_within_and_above() -> None:
    prices = [_inr("400"), _inr("500.00"), _inr("650.5")]
    for own, place in (("399.99", "below"), ("400", "within"), ("650.50", "within"),
                       ("650.51", "above"), ("450", "within")):  # fmt: skip
        position, reasons = c.price_position(_inr(own), prices, currency="INR")
        assert reasons == ()
        assert position is not None and position.own == place, own
        assert (position.min, position.median, position.max) == tuple(prices)


def test_amounts_are_returned_exactly_as_given() -> None:
    prices = [_inr("1299.000"), _inr("499.50"), _inr("999")]
    position, _ = c.price_position(_inr("10"), prices, currency="INR")
    assert position is not None
    assert (position.min.amount, position.median.amount, position.max.amount) == (
        "499.50",
        "999",
        "1299.000",
    )


def test_even_count_median_is_the_lower_middle_given_price() -> None:
    prices = [_inr("100"), _inr("300"), _inr("200"), _inr("400")]
    position, _ = c.price_position(_inr("250"), prices, currency="INR")
    assert position is not None and position.median == _inr("200")


def test_fewer_than_two_priced_gives_no_position() -> None:
    position, reasons = c.price_position(_inr("100"), [_inr("100"), None], currency="INR")
    assert position is None and reasons == ("too_few_prices",)


def test_a_left_out_foreign_price_is_reported_beside_too_few() -> None:
    position, reasons = c.price_position(
        _inr("100"), [_inr("100"), None, MarketAmount("9", "USD")], currency="INR"
    )
    assert position is None and reasons == ("currency", "too_few_prices")


def test_all_comparables_in_another_currency_name_currency() -> None:
    usd = [MarketAmount("1", "USD"), MarketAmount("2", "USD"), MarketAmount("3", "USD")]
    position, reasons = c.price_position(_inr("2"), usd, currency="INR")
    assert position is None and reasons == ("currency", "too_few_prices")


def test_non_inr_prices_are_never_compared() -> None:
    usd = [MarketAmount("1", "USD"), MarketAmount("2", "USD"), _inr("5"), _inr("7")]
    position, reasons = c.price_position(_inr("6"), usd, currency="INR")
    assert position is not None and (position.min, position.max) == (_inr("5"), _inr("7"))
    assert reasons == ("currency",)  # a price was left out, and the position says so
    position, reasons = c.price_position(MarketAmount("6", "USD"), usd, currency="INR")
    assert position is None and reasons == ("currency",)


def test_no_own_price_beside_a_foreign_price_names_both() -> None:
    prices = [_inr("1"), _inr("2"), MarketAmount("3", "USD")]
    position, reasons = c.price_position(None, prices, currency="INR")
    assert position is None and reasons == ("price", "currency")


def test_no_own_price_gives_no_position() -> None:
    position, reasons = c.price_position(None, [_inr("1"), _inr("2")], currency="INR")
    assert position is None and reasons == ("price",)


def test_position_fits_the_frozen_model() -> None:
    prices = [_inr("400"), _inr("500"), _inr("650")]
    position, _ = c.price_position(_inr("700"), prices, currency="INR")
    assert position is not None
    out = models.PricePositionOut.model_validate(
        {
            "min": {"amount": position.min.amount, "currency": position.min.currency},
            "median": {"amount": position.median.amount, "currency": position.median.currency},
            "max": {"amount": position.max.amount, "currency": position.max.currency},
            "own": position.own,
        }
    )
    assert out.own == "above"


AMOUNTS = st.decimals(min_value=0, max_value=10**6, places=2, allow_nan=False).map(
    lambda d: _inr(str(d))
)


@settings(max_examples=200, deadline=None)
@given(st.none() | AMOUNTS, st.lists(st.none() | AMOUNTS, max_size=12))
def test_property_position_is_ordered_and_given(
    own: MarketAmount | None, prices: list[MarketAmount | None]
) -> None:
    from decimal import Decimal

    position, reasons = c.price_position(own, prices, currency="INR")
    order = list(get_args(CannotMeasure))
    assert len(set(reasons)) == len(reasons)
    assert [order.index(r) for r in reasons] == sorted(order.index(r) for r in reasons)
    if position is None:
        assert reasons
        return
    assert reasons == ()  # every generated price is INR, so nothing was left out
    assert {position.min, position.median, position.max} <= set(prices)
    low, mid, high = (Decimal(p.amount) for p in (position.min, position.median, position.max))
    assert low <= mid <= high
