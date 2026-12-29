"""V2 week 2 T31: the advice of a research, as fixed sentences for the client's five kinds, each with
its products. All brands and titles are made up."""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters.market import MarketAmount
from app.api.v1.schemas.competitors import SENTENCE_MAX
from app.services.market_data import advice as advice_module
from app.services.market_data.advice import Advice, OwnPhotos, advice, own_photos, special_facts
from app.services.market_data.comparables import PriceRange, price_range
from app.services.market_data.own_product import own_product
from app.services.market_data.shown_facts import found_items
from tests.support.research_example import ASINS, TOLD_AT, five, item, product_facts, told

NOW = datetime(2026, 12, 29, tzinfo=UTC)
SHIRT = frozenset({"fit", "fabric_type", "sleeve_length", "pattern", "neckline", "color"})
VIEWS = ("front", "back", "close_up", "lifestyle", "size_chart")
NO_PHOTOS = OwnPhotos(0, VIEWS)


def _inr(amount: str) -> MarketAmount:
    return MarketAmount(amount, "INR")


def _prices(rows: list[dict[str, Any]]) -> dict[str, MarketAmount]:
    return {r["asin"]: _inr(r["price"]["amount"]) for r in rows if "price" in r}


def _advice(
    rows: list[dict[str, Any]] | None = None,
    *,
    own: str | None = "699.00",
    text: str | None = None,
    photos: OwnPhotos | None = NO_PHOTOS,
    prices: dict[str, MarketAmount] | None = None,
    **says: Any,
) -> dict[str, list[Advice]]:
    rows = five() if rows is None else rows
    given = _prices(rows) if prices is None else prices
    out: dict[str, list[Advice]] = {}
    for line in advice(
        found_items(rows),
        own_product(product_facts(**says), saved_at=NOW, applies=SHIRT),
        text=text,
        prices=given,
        spread=price_range(given.values(), currency="INR"),
        own_price=None if own is None else _inr(own),
        photos=photos,
    ):
        out.setdefault(line.kind, []).append(line)
    return out


def test_the_clients_example_gives_all_five_kinds() -> None:
    found = _advice()
    assert list(found) == ["price", "facts", "photos", "words", "stand_out"]
    assert {kind: [line.text for line in lines] for kind, lines in found.items()} == {
        "price": [
            "Your price of ₹699 is in the range, above the median. Similar products cost ₹499 to"
            " ₹899, and the median is ₹649. Show in the photos and the text what makes yours"
            " worth it."
        ],
        "facts": [
            "Most similar products show the fit and the fabric. You told us yours: say it clearly"
            " in the title and the text.",
            "Most similar products show the sleeve length and the pattern. You did not tell us"
            " yours. Add it to the product if you know it.",
        ],
        "photos": [
            "Similar products usually have 6 pictures. Yours has none in Kuinn yet. Add photos that show"
            " the front, the back, the fabric up close, the fit when worn and the size chart."
        ],
        "words": [
            "These words come back in similar titles and are true for your product: men, cotton,"
            " oversized, t-shirt, tee. Use them naturally in the title and the details."
        ],
        "stand_out": [
            "Stand out with what is real in your product: 240 GSM, colour Black. Do not copy the"
            " text or the photos of other sellers."
        ],
    }
    assert all(line.products for lines in found.values() for line in lines)
    assert found["price"][0].products == ASINS
    assert found["facts"][0].products == ASINS  # each shows one of the two
    assert [line.action for lines in found.values() for line in lines] == [
        None,
        None,
        "product_facts",
        "photos",
        None,
        None,
    ]


# ---- price ----


@pytest.mark.parametrize(
    ("own", "says"),
    [
        ("699", "Your price of ₹699 is in the range, above the median."),
        ("649.0", "Your price of ₹649 is in the range, at the median."),
        ("600.50", "Your price of ₹600.50 is in the range, below the median."),
        ("499.00", "Your price of ₹499 is in the range, below the median."),
        ("450", "Your price of ₹450 is below the range."),
        ("1250", "Your price of ₹1,250 is above the range."),
        ("125000", "Your price of ₹1,25,000 is above the range."),
        (None, "Kuinn does not know your price yet."),
    ],
)
def test_where_the_price_sits(own: str | None, says: str) -> None:
    (line,) = _advice(own=own)["price"]
    assert line.text.startswith(says + " Similar products cost ₹499 to ₹899, and the median is")


def test_no_price_line_without_a_range_or_in_another_currency() -> None:
    assert "price" not in _advice(prices={ASINS[0]: _inr("499")})
    dollars = {asin: MarketAmount("5.00", "USD") for asin in ASINS}
    assert "price" not in _advice(prices=dollars)


def test_only_the_products_of_the_range_stand_behind_the_price() -> None:
    prices = {**_prices(five()), ASINS[0]: MarketAmount("5.00", "USD")}
    (line,) = _advice(prices=prices)["price"]
    assert line.products == ASINS[1:]


# ---- facts ----


TEXT = "Oversized cotton tee for men. T-shirt with half sleeves in a plain black."


def test_with_a_text_only_what_is_missing_from_it() -> None:
    told_all: dict[str, Any] = {
        "fit": "Slim Fit",
        "fabric_type": "Cotton",
        "sleeve_length": "Short Sleeve",
        "pattern": "Solid",
    }
    (line,) = _advice(text=TEXT, **told_all)["facts"]
    assert line.text == (
        "Most similar products show the fit. You told us yours, but the listing text does not say"
        " it. Add it to the text."
    )
    assert line.action == "listing_text"
    assert "facts" not in _advice(text=TEXT, **{**told_all, "fit": "Oversized"})


def test_what_is_not_confirmed_is_not_called_untold() -> None:
    lines = _advice(text=TEXT, fit=told("Slim", source="ai"), fabric_type="Cotton")["facts"]
    assert "Kuinn does not have yours for sure yet. Check the product" in lines[0].text


# ---- photos ----


@pytest.mark.parametrize(
    ("photos", "says"),
    [
        (
            OwnPhotos(2, ("back", "size_chart")),
            "Yours has 2 in Kuinn. Add photos that show the back and the",
        ),
        (
            OwnPhotos(4, ()),
            "Yours has 4 in Kuinn. Add more photos of real details of your product.",
        ),
        (OwnPhotos(7, ("back",)), "Yours has 7 in Kuinn. Add photos that show the back."),
        (
            OwnPhotos(1, ("back",), by_colour=True),
            "Your colour with the fewest photos has 1 in Kuinn. Add",
        ),
        (OwnPhotos(6, ()), None),
        (None, None),
    ],
)
def test_the_photo_advice(photos: OwnPhotos | None, says: str | None) -> None:
    lines = _advice(photos=photos).get("photos", [])
    assert (says in lines[0].text) if says else lines == []


def test_no_photo_advice_when_the_usual_count_is_not_known() -> None:
    assert "photos" not in _advice([item(n, "Tee", "Oak") for n in (1, 2, 3)])


def _photo(slot: str = "secondary", colour: int | None = None, status: str = "passed") -> Any:
    return SimpleNamespace(slot=slot, colourway_id=colour, compliance_status=status)


@pytest.mark.parametrize(
    ("photos", "colours", "count", "by_colour"),
    [
        ([_photo("main"), _photo(), _photo("size_chart")], 0, 3, False),
        ([_photo("main"), _photo("packaging_label"), _photo(status="failed")], 0, 1, False),
        ([_photo("size_chart"), _photo(colour=1), _photo(colour=1), _photo(colour=2)], 2, 2, True),
        ([_photo("size_chart"), _photo(colour=1)], 2, 1, True),  # the other colour has none
        ([_photo("main"), _photo()], 2, 2, False),  # photos of the style are every colour's
    ],
)
def test_our_own_photos_are_counted_as_a_buyer_sees_them(
    photos: list[Any], colours: int, count: int, by_colour: bool
) -> None:
    found = own_photos(photos, None, colours=colours)
    assert (found.count, found.by_colour, found.missing) == (count, by_colour, None)


def test_the_views_still_missing_in_the_clients_order() -> None:
    states = [
        SimpleNamespace(rule=SimpleNamespace(view=view), status=status)
        for view, status in (
            ("front", "present"),
            ("back", "missing"),
            ("close_up", "invalid"),
            ("size_chart", "missing"),
            ("lifestyle", "missing"),
            ("packaging_label", "missing"),
        )
    ]
    assert own_photos([], states).missing == ("back", "close_up", "lifestyle", "size_chart")


# ---- words and what stands out ----


def test_only_true_words_that_the_text_does_not_use() -> None:
    (line,) = _advice(text="Cotton T-Shirts for men")["words"]
    assert ": oversized, tee. Your text does not use them yet." in line.text
    assert "premium" not in line.text and line.action == "listing_text"
    assert "words" not in _advice(text="Oversized cotton tee, a T-shirt for men")


def test_what_few_similar_products_have_is_special() -> None:
    own = own_product(product_facts(), saved_at=NOW, applies=SHIRT)
    found = special_facts(found_items(five()), own)
    assert [(s.name, s.value, s.products, s.at) for s in found] == [
        ("gsm", "240 GSM", (ASINS[3],), TOLD_AT),
        ("color", "Black", (), TOLD_AT),
    ]


def _five(title: str = "Tee for Men", **says: str) -> list[dict[str, Any]]:
    return [item(n, title, f"Maker{n}", **says) for n in range(1, 6)]


SHARES = "60% Cotton, 40% Polyester"
FIBRES = [{"fibre": "Cotton", "percent": 95}, {"fibre": "Elastane", "percent": 5}]


@pytest.mark.parametrize(
    ("rows", "says"),
    [
        # the title alone says it
        (_five("Men Round Neck T-Shirt"), {"neckline": "Round Neck"}),
        (_five("Men Tee 240 GSM"), {"gsm": 240}),
        (_five("Men Tee, GSM: 240"), {"gsm": 240}),
        # the same text, in words the lists cannot read
        (_five(fabric=SHARES), {"fabric_type": SHARES}),
        (_five(fabric="95% cotton / 5% elastane"), {"fiber_composition": FIBRES}),
        (_five(fit="Boxy Fit", pattern="Graphic Print"), {"fit": "Boxy Fit"}),
        (_five(fit="Boxy Fit", pattern="Graphic Print"), {"pattern": "graphic print"}),
        (_five("Slim Fit Tee", fit="Regular Fit"), {"fit": "Regular Fit"}),
        (_five(color="Black, White"), {"color": "Black, White"}),
    ],
)
def test_what_every_similar_product_has_too_is_not_special(
    rows: list[dict[str, Any]], says: dict[str, Any]
) -> None:
    own = own_product(product_facts(**says), saved_at=NOW, applies=SHIRT)
    assert special_facts(found_items(rows), own) == ()
    (line,) = _advice(rows, **says)["stand_out"]
    assert line.text.startswith("What you told us is also on many similar products.")


@pytest.mark.parametrize(
    ("rows", "says"),
    [
        (_five("Boxy Tee"), {"fit": "Boxy Fit"}),  # ours is in no list: it cannot be compared
        (_five(fabric="Cotton"), {"fabric_type": SHARES}),
        (_five(fabric="95% Cotton, 5% Elastane"), {"fabric_type": "Cotton"}),  # theirs is a mix
        (_five(neck="Ribbed collar"), {"neckline": "Round Neck"}),
        (_five(gsm="180-240"), {"gsm": 240}),
        (_five("Black and White Tee"), {"color": "Black"}),
    ],
)
def test_what_cannot_be_compared_is_not_called_special_or_common(
    rows: list[dict[str, Any]], says: dict[str, Any]
) -> None:
    own = own_product(product_facts(**says), saved_at=NOW, applies=SHIRT)
    assert special_facts(found_items(rows), own) == ()
    (line,) = _advice(rows, **says)["stand_out"]
    assert line.text == (
        "Kuinn cannot tell yet what is special about your product. Add one more real feature."
        " Do not copy the text or the photos of other sellers."
    )
    assert line.action == "product_facts"


def test_a_fact_that_few_titles_say_is_special_and_names_them() -> None:
    rows = [
        item(1, "Round Neck Tee 240 GSM", "Oak"),
        item(2, "Tee 240 GSM", "Elm", neck="Round Neck"),
        item(3, "V Neck Tee 180 GSM", "Ash"),
        item(4, "V Neck Tee", "Fir", gsm="180"),
        item(5, "V Neck Tee", "Yew"),
    ]
    own = own_product(product_facts(gsm=240, neckline="Round Neck"), saved_at=NOW, applies=SHIRT)
    assert [(s.name, s.products) for s in special_facts(found_items(rows), own)] == [
        ("gsm", ASINS[:2]),
        ("neck", ASINS[:2]),
    ]


def test_the_sentence_names_three_facts_at_most_and_always_fits() -> None:
    known = {
        "fit": "Slim",
        "sleeve_length": "Sleeveless",
        "pattern": "Floral",
        "neckline": "V-Neck",
        "color": "Black",
    }
    long: dict[str, Any] = {key: f"{value}, " + "x" * 180 for key, value in known.items()}
    long |= {"gsm": 240}
    (line,) = _advice(**long)["stand_out"]
    assert len(line.text) < SENTENCE_MAX
    assert "240 GSM" not in line.text and "fit Slim, x" in line.text  # the first three, in order


@pytest.mark.parametrize(
    ("says", "text"),
    [
        ({"fabric_type": "Cotton"}, "What you told us is also on many similar products."),
        ({"season": "Summer"}, "Tell us what is special about your product."),
    ],
)
def test_nothing_special_yet_asks_for_a_real_feature(says: dict[str, Any], text: str) -> None:
    (line,) = _advice(**says)["stand_out"]
    assert line.text.startswith(text) and line.action == "product_facts"


def test_no_products_no_advice() -> None:
    assert _advice([]) == {}


def test_no_sentence_tells_to_ask_less_and_none_has_an_em_dash() -> None:
    """Every string of the modules that write to the seller, not only the ones made here."""
    folder = Path(advice_module.__file__).parent
    for name in ("gaps", "advice", "brief", "insights"):
        path = folder / f"{name}.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {
            id(node.body[0].value)
            for node in ast.walk(tree)
            if isinstance(node, ast.Module | ast.FunctionDef | ast.ClassDef)
            and node.body
            and isinstance(node.body[0], ast.Expr)
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
                continue
            if id(node) in docs:
                continue
            text = node.value.lower()
            assert not {"\N{EM DASH}", "\N{EN DASH}"} & set(text), (name, node.value)
            assert not any(w in text for w in ("lower", "reduce", "cheaper", "discount")), text


def test_the_range_is_the_one_shown() -> None:
    assert isinstance(price_range(_prices(five()).values(), currency="INR"), PriceRange)
