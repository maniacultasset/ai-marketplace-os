"""V2 week 2 T32: the brief in fixed fields, and what may never stand in the fields for the writer:
another brand's name, or another seller's sentence. All brands and titles are made up."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from app.services.market_data.brief import Brief, BriefRefused, make_brief, refused
from app.services.market_data.own_product import own_product
from app.services.market_data.shown_facts import found_items
from tests.support.research_example import TOLD_AT, five, item, product_facts

NOW = datetime(2026, 12, 29, tzinfo=UTC)
SHIRT = frozenset({"fit", "fabric_type", "sleeve_length", "pattern", "neckline", "color"})


def _brief(rows: list[dict[str, Any]] | None = None, **says: Any) -> Brief | BriefRefused:
    own = own_product(product_facts(**says), saved_at=NOW, applies=SHIRT)
    return make_brief(found_items(five() if rows is None else rows), own)


def test_the_clients_example() -> None:
    brief = _brief()
    assert isinstance(brief, Brief)
    assert [(f.name, f.value, len(f.shown.products), f.at) for f in brief.facts_first] == [
        ("fit", "Oversized", 4, TOLD_AT),
        ("fabric", "Cotton", 4, TOLD_AT),
        ("sleeve", None, 4, None),  # not told: never the value of the others
        ("pattern", None, 4, None),
    ]
    assert [w.text for w in brief.allowed_words] == ["men", "cotton", "oversized", "t-shirt", "tee"]
    assert [(s.name, s.value) for s in brief.special] == [("gsm", "240 GSM"), ("color", "Black")]


def test_the_writer_gets_no_special_fact_that_the_others_have_too() -> None:
    rows = [item(n, "Men Round Neck T-Shirt", f"Maker{n}", fit="Boxy Fit") for n in range(1, 6)]
    brief = _brief(rows, neckline="Round Neck", fit="Boxy Fit")
    assert isinstance(brief, Brief)
    assert brief.special == ()


def test_a_fact_that_does_not_apply_is_not_shown_first() -> None:
    brief = _brief(sleeve_length="N/A", fit="Oversized")
    assert isinstance(brief, Brief)
    assert "sleeve" not in {f.name for f in brief.facts_first}


@pytest.mark.parametrize(
    ("says", "field", "name"),
    [
        ({"fabric_type": "RiverTee cotton"}, "facts_first", "fabric"),
        ({"fabric_type": "Same as River Tee's"}, "facts_first", "fabric"),
        ({"color": "Black, Oakmark"}, "special", "color"),
    ],
)
def test_another_brands_name_is_refused(says: dict[str, Any], field: str, name: str) -> None:
    brief = _brief(**says)
    assert isinstance(brief, BriefRefused)
    assert (brief.field, brief.name, brief.why) == (field, name, "another_brand")
    assert "holds the name of another brand" in brief.text
    assert "River" not in brief.text and "Oakmark" not in brief.text


def test_another_sellers_sentence_is_refused() -> None:
    rows = five()
    rows[0]["title"] = "Feels like a cloud all day long, cotton tee by RiverTee"
    brief = _brief(rows, fit="Like a cloud all day long")
    assert isinstance(brief, BriefRefused)
    assert (brief.field, brief.name, brief.why) == ("facts_first", "fit", "copied_text")
    assert "same words as the title of another product" in brief.text


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("RIVERTEE", "another_brand"),
        ("Best of river-tee", "another_brand"),
        ("Soft everyday wear made to last", "copied_text"),
        ("soft, EVERYDAY wear made to", "copied_text"),
        ("Not soft everyday wear made to", "copied_text"),
        ("Soft everyday wear", None),  # three words are no sentence
        ("60% cotton 40% polyester oversized fit half sleeve", None),  # facts, not a sentence
        ("Riverside", None),
        ("Kapda Lane", None),  # our own brand
        ("Black", None),  # a brand named by a plain word of clothing
        ("", None),
    ],
)
def test_what_is_refused(text: str, why: str | None) -> None:
    items = found_items(
        [
            item(1, "Soft everyday wear made to last | RiverTee", "RiverTee"),
            item(2, "60% Cotton 40% Polyester Oversized Fit Half Sleeve Tee", "Black"),
            item(3, "Kapda Lane tee", "Kapda Lane"),
            item(4, "Tee", "Generic"),
        ]
    )
    assert refused(text, items, "Kapda Lane") == why


@pytest.mark.parametrize("n", [0, 1])
def test_a_whole_short_title_is_refused_too(n: int) -> None:
    items = found_items([item(1, "Midnight Velvet Dream", None)])
    text = ["midnight velvet dream", "Midnight dream"][n]
    assert refused(text, items, None) == ["copied_text", None][n]
