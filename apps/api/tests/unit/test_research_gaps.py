"""V2 week 2 T30: what our product lacks beside what most similar products show. Three results:
not in the text, not told, does not apply. Never a value of another product."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from app.services.market_data.gaps import fact_states, gaps
from app.services.market_data.own_product import OwnFact, OwnProduct, own_product
from app.services.market_data.shown_facts import ShownFact, found_items, most_show, shown_facts
from tests.support.research_example import ASINS, TOLD_AT, item, product_facts, told

NOW = datetime(2026, 12, 29, tzinfo=UTC)
SHIRT = frozenset({"fit", "fabric_type", "sleeve_length", "pattern", "neckline", "color"})
JEANS = frozenset({"fit", "fabric_type", "pattern", "color", "rise"})
TEXT = "Men's oversized cotton tee. Half sleeves, plain black."


def _own(applies: frozenset[str] | None = SHIRT, sizes: Any = (), **says: Any) -> OwnProduct:
    facts = product_facts(**(says or {"season": "Summer"}))
    return own_product(facts, saved_at=NOW, sizes=sizes, applies=applies)


def _shown(name: str) -> ShownFact:
    return ShownFact(name, ASINS[:4], 5)


def _result(name: str, own: OwnProduct, text: str | None = TEXT) -> str | None:
    found = gaps([_shown(name)], own, text)
    return found[0].result if found else None


def test_four_of_five_show_gsm_and_we_do_not() -> None:
    rows = [item(n, "Tee", None, gsm="240") for n in range(1, 5)] + [item(5, "Tee", None)]
    common = most_show(shown_facts(found_items(rows)))
    (gap,) = gaps(common, _own(), TEXT)
    assert (gap.name, gap.result) == ("gsm", "not_told")
    assert gap.text == (
        "4 of 5 similar products show GSM. You did not tell us yours. Add it if you know it."
    )
    assert "240" not in gap.text
    (gap,) = gaps(common, _own(gsm=220), TEXT)
    assert gap.result == "not_in_text"
    assert gap.text == (
        "4 of 5 similar products show GSM. You told us yours, but the listing text does not"
        " say it. Add it to the text."
    )
    assert gaps(common, _own(gsm=220), "Heavy 220 GSM tee") == ()


@pytest.mark.parametrize(
    ("name", "says", "want"),
    [
        ("fabric", {"fabric_type": "Cotton"}, None),
        ("fabric", {"fabric_type": "Linen"}, "not_in_text"),
        ("fabric", {"fiber_composition": [{"fibre": "linen", "percent": 100}]}, "not_in_text"),
        ("fabric", {"fabric_type": "Unnamed weave"}, "not_in_text"),  # a value we cannot name
        ("sleeve", {"sleeve_length": "Short Sleeve"}, None),
        ("sleeve", {"sleeve_length": "  "}, "not_told"),
        ("sleeve", {"sleeve_length": "none"}, "not_told"),
        ("sleeve", {"sleeve_length": "N/A"}, "not_applicable"),
        ("fit", {"fit": told("Slim", source="ai")}, "not_told"),
        ("fit", {"fit": told("Oversized", source="ai", confirmed_at="2026-12-28")}, None),
        ("neck", {}, "not_told"),
    ],
)
def test_each_result(name: str, says: dict[str, Any], want: str | None) -> None:
    assert _result(name, _own(**says)) == want


@pytest.mark.parametrize(
    ("name", "says", "text"),
    [
        ("fabric", {"fabric_type": "100% Bamboo"}, "Bamboo T-Shirt for Men"),
        ("color", {"color": "Black, White"}, "Black and white tee"),
        ("neck", {"neckline": "Polo"}, "Men's Polo T-Shirt"),
        ("neck", {"neckline": "Polo Neck"}, "Navy polo tees for men"),
        ("neck", {"neckline": "Collared"}, "Shirt with a collar"),
        ("pattern", {"pattern": "Graphic Print"}, "Graphic printed tee"),
        ("fit", {"fit": "Boxy Fit"}, "Boxy tee for men"),
    ],
)
def test_no_gap_when_the_text_says_it_in_other_words(
    name: str, says: dict[str, Any], text: str
) -> None:
    assert gaps([_shown(name)], _own(**says), text) == ()
    assert _result(name, _own(**says), "A tee for men") == "not_in_text"


@pytest.mark.parametrize(
    ("name", "says", "text"),
    [
        ("neck", {"neckline": "Polo"}, "Polo Assn round neck T-shirt"),  # a brand, not a neck
        ("neck", {"neckline": "Collared"}, "Shirt without collar"),
        ("neck", {"neckline": "Collared"}, "Round neck tee"),
        ("pattern", {"pattern": "Graphic Print"}, "Floral printed tee"),
        ("fit", {"fit": "Boxy Fit"}, "Not boxy, a slim fit tee"),
        ("fit", {"fit": "Boxy Fit"}, "Regular fit tee"),
    ],
)
def test_a_gap_stays_when_the_text_says_something_else(
    name: str, says: dict[str, Any], text: str
) -> None:
    assert _result(name, _own(**says), text) == "not_in_text"


def test_a_value_read_from_a_photo_is_asked_to_be_checked() -> None:
    (gap,) = gaps([_shown("fit")], _own(fit=told("Slim", source="ai")), TEXT)
    assert gap.text == (
        "4 of 5 similar products show the fit. Kuinn read yours from a photo, and you did not"
        " confirm it yet. Check it on the product."
    )


@pytest.mark.parametrize(
    ("name", "applies", "want"),
    [
        ("sleeve", JEANS, "not_applicable"),
        ("neck", JEANS, "not_applicable"),
        ("gsm", JEANS, "not_told"),  # no template lists GSM: it goes with the fabric
        ("gsm", frozenset({"color", "lamp_type"}), "not_applicable"),
        ("sleeve", None, "not_told"),  # the template is not known: nothing is ruled out
    ],
)
def test_what_the_category_does_not_take(
    name: str, applies: frozenset[str] | None, want: str
) -> None:
    assert _result(name, _own(applies)) == want


def test_a_product_with_no_text_misses_nothing_from_it() -> None:
    own = _own(fabric_type="Linen", fit="Slim")
    common = [_shown("fabric"), _shown("fit"), _shown("gsm")]
    assert [(g.name, g.result) for g in gaps(common, own, None)] == [("gsm", "not_told")]
    assert fact_states(common, own, None) == {
        "fabric": "no_text",
        "fit": "no_text",
        "gsm": "not_told",
    }


def test_the_state_of_each_fact_with_a_text() -> None:
    own = _own(fabric_type="Cotton", fit="Slim")
    common = [_shown("fabric"), _shown("fit")]
    assert fact_states(common, own, TEXT) == {"fabric": "in_text", "fit": "not_in_text"}


# ---- what the seller told ----


def _size(colour: str | None = None, **says: Any) -> Any:
    return SimpleNamespace(
        attributes={k: {"value": v, "source": "seller"} for k, v in says.items()},
        variant_attributes={} if colour is None else {"color": colour, "size": "m"},
        updated_at=NOW,
    )


def test_the_time_is_the_facts_own_else_the_products() -> None:
    own = _own(fit="Slim", pattern=told("Solid", updated_at="soon"))
    assert own.facts["fit"] == OwnFact("told", ("Slim",), TOLD_AT)
    assert own.facts["pattern"] == OwnFact("told", ("Solid",), NOW)


def test_the_sizes_say_what_the_style_does_not() -> None:
    sizes = [_size("Black", gsm=200), _size("White", gsm=200)]
    own = _own(sizes=sizes)
    assert own.facts["gsm"] == OwnFact("told", ("200 GSM",), NOW)
    assert own.facts["color"] == OwnFact("varies", ("Black", "White"), NOW)
    assert _result("color", own) is None  # no one text can say them all
    assert _own(sizes=sizes, gsm=180).facts["gsm"].values == ("180 GSM",)


def test_only_some_sizes_say_it() -> None:
    own = _own(sizes=[_size(gsm=200), _size()])
    (gap,) = gaps([_shown("gsm")], own, TEXT)
    assert gap.result == "not_told"
    assert gap.text == (
        "4 of 5 similar products show GSM. You told us yours for some sizes or colours only. Add"
        " the others if you know them."
    )
