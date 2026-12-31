"""V2 week 2 T24: the words that come back in similar titles, and which are true for our product.
All brands and titles are made up."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from app.api.v1.schemas.competitors import TEXT_MAX, TitleWordOut
from app.core.resolved_facts import Classification
from app.services import photo_facts
from app.services.market_data import product_words
from app.services.market_data.own_product import own_product
from app.services.market_data.own_words import text_says
from app.services.market_data.shown_facts import found_items
from app.services.market_data.title_words import (
    LONGEST,
    TitleWord,
    recurring_words,
    words_missing,
)
from tests.support.research_example import ASINS, five, item, product_facts, told

NOW = datetime(2026, 12, 29, tzinfo=UTC)


def _words(rows: list[dict[str, Any]], **attributes: Any) -> dict[str, TitleWord]:
    own = own_product(product_facts(**attributes), saved_at=NOW)
    return {w.text: w for w in recurring_words(found_items(rows), own)}


def _titles(*rows: tuple[str, str | None]) -> list[dict[str, Any]]:
    return [item(n, title, brand) for n, (title, brand) in enumerate(rows, 1)]


def test_the_words_of_the_clients_example() -> None:
    found = _words(five())
    assert {text: (len(w.products), w.of, w.in_facts) for text, w in found.items()} == {
        "men": (4, 5, True),
        "cotton": (3, 5, True),
        "oversized": (3, 5, True),  # `Oversized Fit` too
        "t-shirt": (3, 5, True),
        "tee": (2, 5, True),
        "half sleeve": (2, 5, False),  # the seller did not tell the sleeve
        "premium": (2, 5, False),
    }
    assert found["premium"].products == (ASINS[3], ASINS[4])


def test_a_word_five_times_by_one_brand_is_not_shown() -> None:
    rows = _titles(*[("Breathable Tee", "RiverTee")] * 5)
    assert _words(rows) == {}


def test_a_word_twice_in_one_title_counts_once() -> None:
    rows = _titles(("Soft Soft Tee", "RiverTee"), ("Soft Tee", "Oakmark"))
    assert _words(rows)["soft"].products == ASINS[:2]


def test_products_without_a_brand_are_no_second_brand() -> None:
    rows = _titles(("Soft Tee", None), ("Soft Tee", "Generic"), ("Soft Tee", "Oakmark"))
    assert _words(rows) == {}
    rows.append(item(4, "Soft Tee", "RiverTee"))
    assert len(_words(rows)["soft"].products) == 4


@pytest.mark.parametrize(
    "titles",
    [
        ("River Tee Soft Wear", "Soft RiverTee Style", "Soft River-Tee's Copy"),
        ("RIVERTEE Soft", "Soft like River wear", "Soft River"),
    ],
)
def test_a_brand_name_is_never_shown(titles: tuple[str, ...]) -> None:
    rows = _titles(
        (titles[0], "River Tee"), (titles[1], "Oakmark"), (titles[2], "Saltroad"), ("Soft", "Nord")
    )
    assert set(_words(rows)) <= {"soft", "wear"}


def test_our_own_brand_is_not_shown_and_a_brand_word_of_clothing_stays() -> None:
    rows = _titles(
        ("Cotton King Kapda Lane Cotton Tee", "Cotton King"),
        ("Kapda Lane Cotton Tee", "Oakmark"),
        ("Cotton Black Tee", "Black"),
        ("Black Tee", "Saltroad"),
        ("Black Tee King", "Nord"),
    )
    assert set(_words(rows)) == {"cotton", "tee", "black"}


@pytest.mark.parametrize(
    ("title", "says", "word", "true"),
    [
        ("Black Tee", {"color": "Black"}, "black", True),
        ("Black Tee", {"color": "White", "lining": "Black"}, "black", False),
        ("Cotton Tee", {"fabric_type": "Organic Cotton"}, "cotton", True),
        ("Cotton Tee", {"fabric_type": "60% Cotton 40% Polyester"}, "cotton", False),
        ("Half Sleeve Tee", {"sleeve_length": "Short Sleeve"}, "half sleeve", True),
        ("Half Sleeve Tee", {"sleeve_length": "Full Sleeve"}, "half sleeve", False),
        ("Casual Tee", {"occasion": "Casual, Party"}, "casual", True),
        ("Stretchable Tee", {"stretch": "Stretchable"}, "stretchable", True),
        ("Stretchable Tee", {"stretch": "Not stretchable"}, "stretchable", False),
        ("Black Tee", {"color": told("Black", source="ai")}, "black", False),
        ("Women Tee", {"fit": "Slim"}, "women", False),
        ("Kurta for Men", {"fit": "Slim"}, "kurta", False),
    ],
)
def test_true_for_our_product_or_not_in_our_facts(
    title: str, says: dict[str, Any], word: str, true: bool
) -> None:
    found = _words(_titles((title, "RiverTee"), (title, "Oakmark")), **says)
    assert found[word].in_facts is true


@pytest.mark.parametrize(
    ("category", "title", "word"),
    [
        ("skirts", "Cotton Skirt", "skirt"),
        ("trousers", "Cotton Trouser", "trouser"),
        ("jeans", "Cotton Jeans", "jeans"),
        ("ethnic_wear_kurta_sets", "Cotton Kurtas", "kurtas"),
    ],
)
def test_the_word_for_what_it_is_in_one_or_many(category: str, title: str, word: str) -> None:
    facts = product_facts().model_copy(update={"classification": Classification(category=category)})
    rows = found_items(_titles((title, "RiverTee"), (title, "Oakmark")))
    found = {w.text: w for w in recurring_words(rows, own_product(facts, saved_at=NOW))}
    assert found[word].in_facts is True


@pytest.mark.parametrize(
    ("text", "missing"),
    [
        ("Fit: slim", False),
        ("Slim-fit tee", False),
        ("A slim purse that will fit", True),
        ("Regular fit", True),
    ],
)
def test_a_word_the_text_has_the_other_way_round_is_used(text: str, missing: bool) -> None:
    rows = found_items(_titles(("Slim Fit", "RiverTee"), ("Slim Fit", "Oakmark")))
    words = recurring_words(rows, own_product(product_facts(), saved_at=NOW))
    assert [w.text for w in words] == ["slim fit"]
    assert bool(words_missing(words, text)) is missing


def test_what_says_nothing_alone_is_left_out() -> None:
    title = "The Round XL 32 Slim Pack of 2 not faded for 240 GSM Size L"
    assert _words(_titles((title, "RiverTee"), (title, "Oakmark"))) == {}


@pytest.mark.parametrize(
    "run", ["\N{CJK UNIFIED IDEOGRAPH-68C9}" * 240, "x" * 41], ids=["no spaces", "junk"]
)
def test_a_run_of_letters_too_long_for_a_word_is_no_word(run: str) -> None:
    """The answer refuses a word above its cap, and the whole page with it."""
    found = _words(_titles((f"Soft {run} Tee", "RiverTee"), (f"Soft Tee {run}", "Oakmark")))
    assert set(found) == {"soft", "tee"}
    assert LONGEST < TEXT_MAX
    source = {"source": "amazon_catalog", "at": NOW}
    for word in found.values():
        TitleWordOut(
            text=word.text, products=list(word.products), of=2, in_facts=False, source=source
        )


# ---- does our text say it ----


@pytest.mark.parametrize(
    ("fact", "value", "text", "says"),
    [
        ("sleeve", "Short Sleeve", "Tee with half sleeves", True),
        ("sleeve", "Half", "Sleeve: Half", True),
        ("sleeve", "Half", "Half the price", False),
        ("fit", "Slim Fit", "Slim fitted jeans", True),
        ("fit", "Slim", "A slim wallet pocket", False),
        ("fit", "Boxy", "A boxy tee", True),
        ("fabric", "100% Cotton", "Soft cotton tee", True),
        ("fabric", "100% Cotton", "It is not cotton", False),
        ("fabric", "60% cotton, 40% polyester", "Cotton tee", False),
        ("fabric", "60% cotton, 40% polyester", "Polyester and cotton tee", True),
        # a fabric the lists do not know: without its shares, and each part on its own
        ("fabric", "100% Bamboo", "Bamboo T-Shirt for Men", True),
        ("fabric", "Pure Bamboo Fabric", "Bamboo T-Shirt for Men", True),
        ("fabric", "70% Bamboo, 30% Jute", "Made of 70% bamboo and 30% jute", True),
        ("fabric", "70% Bamboo 30% Jute", "Jute and bamboo tee", True),
        ("fabric", "70% Bamboo, 30% Jute", "Bamboo tee", False),
        ("fabric", "100% Bamboo", "It is not bamboo", False),
        ("fabric", "100% Pure", "A tee for men", False),
        ("gsm", "240 GSM", "Heavy 240GSM knit", True),
        ("gsm", "240 GSM", "GSM: 240", True),
        ("gsm", "200-220 GSM", "Knit of 200-220 GSM", True),
        ("gsm", "240 GSM", "1240 GSM or 240 g", False),
        ("pattern", "Solid", "A plain tee", True),
        ("neck", "Round Neck", "Round neckline", True),
        ("neck", "Round Neck", "All year round", False),
        ("color", "Gray", "A grey tee", True),
        ("color", "Black, White", "Black and white tee", True),
        ("color", "Black And Navy", "Navy blue tee with black trim", True),
        ("color", "Black, White", "Black tee", False),
        ("color", "Black, White", "Black tee, not white", False),
        ("fit", "Slim, Regular", "In slim and regular fit", True),
        ("fit", "Slim, Regular", "A slim wallet pocket, regular fit", False),
        ("pattern", "Tie and Dye", "Tie-dye tee", True),
        ("pattern", "Tie and Dye", "Tie waist, natural dye", False),  # one name, not a list
    ],
)
def test_the_text_says_a_fact(fact: str, value: str, text: str, says: bool) -> None:
    assert text_says(text, fact, value) is says


def test_a_text_is_folded_once_for_a_read(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    real = photo_facts.fold

    def spy(text: str) -> str:
        seen.append(text)
        return real(text)

    monkeypatch.setattr(product_words, "fold", spy)
    product_words._tokens.cache_clear()
    typed = "worn on evenings and holidays"
    for _ in range(3):
        _words(five(), occasion=typed)
    assert seen.count(typed) == 1


def test_the_words_of_a_text_are_a_new_list_each_time() -> None:
    first = product_words.tokens("Slim fit")
    first.append("changed")
    assert product_words.tokens("Slim fit") == ["slim", "fit"]


def test_the_words_of_a_text_in_its_folded_form() -> None:
    text = "\N{VULGAR FRACTION ONE HALF} " * 250  # each sign folds to `1/2`
    words = product_words.tokens(text)
    assert words[:2] == ["1", "2"]
    assert len(words) * 2 <= len(text) + product_words.FOLD_ROOM
    long = "cotton " * 285 + "linen"  # 2,000 letters: a plain text keeps its last word
    assert product_words.tokens(long)[-1] == "linen"


def test_an_own_text_has_a_length_limit_and_a_normal_one_is_kept() -> None:
    def said(**attributes: Any) -> Any:
        return own_product(product_facts(**attributes), saved_at=NOW)

    assert said(occasion="Evening wear").describing["occasion"] == "Evening wear"
    assert len(said(occasion="evening " * 250).describing["occasion"]) <= 500
    halves = "\N{VULGAR FRACTION ONE HALF}" * 200
    assert len(said(fit=halves).facts["fit"].values[0]) <= 200
    assert said(fit="\N{VULGAR FRACTION ONE HALF}").facts["fit"].values == (
        "\N{VULGAR FRACTION ONE HALF}",
    )


def test_a_line_break_in_an_own_text_parts_two_words() -> None:
    own = own_product(product_facts(occasion="Breathable\nParty", fit="Slim\tfit"), saved_at=NOW)
    assert own.describing["occasion"] == "Breathable Party"
    assert own.facts["fit"].values == ("Slim fit",)
