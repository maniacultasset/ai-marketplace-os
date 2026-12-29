"""V2 week 2 T22: how many similar products show each fact, and their usual number of pictures.
The brands and titles are made up (`tests/support/research_example.py`)."""

from __future__ import annotations

from typing import Any

import pytest
from app.services.market_data.product_words import (
    LOOSE,
    is_product_word,
    phrases,
    places,
    tokens,
    without_names,
)
from app.services.market_data.shown_facts import (
    found_items,
    most_show,
    shown_facts,
    usual_images,
)
from tests.support.research_example import ASINS, five, item


def _counts(rows: list[dict[str, Any]]) -> dict[str, tuple[int, int]]:
    return {s.name: (len(s.products), s.of) for s in shown_facts(found_items(rows))}


def test_the_clients_example_gives_its_four_facts_and_6_images() -> None:
    items = found_items(five())
    common = most_show(shown_facts(items))
    assert {s.name for s in common} == {"fit", "fabric", "sleeve", "pattern"}
    fabric = next(s for s in common if s.name == "fabric")
    assert (fabric.products, fabric.of) == ((ASINS[0], ASINS[1], ASINS[2], ASINS[4]), 5)
    images = usual_images(items)
    assert images is not None and (images.count, images.products, images.of) == (6, ASINS, 5)


def test_a_fact_few_show_is_counted_and_is_not_common() -> None:
    assert _counts(five())["gsm"] == (1, 5)


@pytest.mark.parametrize(
    ("title", "says", "fact"),
    [
        ("Slim Fit Tee", {}, "fit"),
        ("Tee", {"fit": "Boxy"}, "fit"),  # a value we cannot name is shown all the same
        ("Tee", {"fabric": "60% Cotton, 40% Polyester"}, "fabric"),  # so is a mix
        ("Slim Fit Tee", {"fit": "Relaxed Fit"}, "fit"),  # and a value the two disagree on
        ("Tee 240 GSM", {}, "gsm"),
        ("Round Neck Tee", {}, "neck"),
        ("Navy Blue Tee", {}, "color"),
    ],
)
def test_a_product_shows_a_fact(title: str, says: dict[str, str], fact: str) -> None:
    assert _counts([item(1, title, None, **says)]) == {fact: (1, 1)}


def test_a_brand_name_is_no_fact() -> None:
    assert _counts([item(1, "Black Cotton King Tee", "Black Cotton King")]) == {}


def test_half_of_them_or_only_one_is_not_most() -> None:
    two = [item(1, "Slim Fit Tee", None), item(2, "Tee", None)]
    assert most_show(shown_facts(found_items(two))) == ()
    assert most_show(shown_facts(found_items(two[:1]))) == ()


def test_an_older_research_has_no_image_count_and_no_zero() -> None:
    rows = [item(n, "Cotton Tee", None) for n in (1, 2, 3)]
    assert usual_images(found_items(rows)) is None
    assert _counts(rows) == {"fabric": (3, 3)}


@pytest.mark.parametrize(
    ("counts", "usual", "known"),
    [(["6", "4"], 4, 2), (["6"], None, 1), (["0", "x", "6"], None, 1), (["1", "9", "9"], 9, 3)],
)
def test_the_usual_count_is_one_a_product_has(
    counts: list[str], usual: int | None, known: int
) -> None:
    rows = [item(n, "Tee", None, image_count=c) for n, c in enumerate(counts, 1)]
    found = usual_images(found_items(rows))
    assert (None if found is None else found.count) == usual
    if found is not None:
        assert len(found.products) == known


@pytest.mark.parametrize("row", [None, 7, {}, {"asin": "x", "title": "Tee"}, {"asin": ASINS[0]}])
def test_a_row_that_cannot_be_read_is_left_out(row: Any) -> None:
    assert found_items([row]) == ()


# ---- the words ----


def test_phrases_the_longest_first_and_no_half_ones() -> None:
    words = tokens("Navy-Blue Half Sleeves Slim T-Shirt, Round Neck")
    said = {(" ".join(words[a:b]), means[0]) for a, b, means in phrases(words)}
    assert said == {
        ("navy blue", ("color", "navy blue")),
        ("half sleeves", ("sleeve_length", "short sleeve")),
        ("t shirt", ("kind", "t-shirt")),
        ("round neck", ("neckline", "round neck")),
    }
    assert {"slim", "half", "round", "neck", "sleeve"} <= LOOSE
    assert not {"cotton", "black", "oversized"} & LOOSE


@pytest.mark.parametrize(
    ("title", "name"),
    [
        ("RiverTee Cotton Tee", "River Tee"),
        ("River Tee Cotton Tee", "RiverTee"),
        ("river-tee's Cotton Tee", "RIVERTEE"),
        ("H&M Cotton Tee", "H & M"),
        ("Levi\N{RIGHT SINGLE QUOTATION MARK}s Cotton Tee", "Levi's"),
    ],
)
def test_a_brand_name_goes_however_it_is_written(title: str, name: str) -> None:
    assert [w for w in without_names(tokens(title), [name]) if w] == ["cotton", "tee"]


def test_places_skip_a_negation() -> None:
    words = tokens("Cotton look, not cotton, soft cotton")
    assert places(words, ["cotton"]) == [0, 5]


@pytest.mark.parametrize(
    ("name", "plain"), [("Cotton", True), ("Slim Fit", True), ("Cotton King", False), ("", False)]
)
def test_a_brand_named_by_a_plain_word(name: str, plain: bool) -> None:
    assert is_product_word(name) is plain
