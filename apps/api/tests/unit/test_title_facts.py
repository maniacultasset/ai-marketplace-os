"""V2 week 2 T23: the facts read from another seller's title. The 50 titles and their answers were
written before the reader. A wrong fact is a value that differs from the answer, or any value where
the answer is "the title does not say". The titles are our own: real ones are messier, so a missing
fact is "not known", never "different"."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from app.services.market_data.title_facts import FABRICS, TitleFacts, title_facts
from app.services.photo_facts import VOCAB

ROWS: list[dict[str, Any]] = json.loads(
    (Path(__file__).parents[1] / "fixtures" / "title_facts.json").read_text(encoding="utf-8")
)
FACTS = ("gender", "fit", "fabric", "sleeve", "pattern")
PACKS = Path(__file__).parents[2] / "app" / "core" / "data" / "category_packs"


def _read(row: dict[str, Any]) -> TitleFacts:
    return title_facts(row["title"], row["brand"])


def test_no_wrong_fact_in_the_50_titles() -> None:
    assert len(ROWS) == 50
    wrong = [
        (row["title"], fact, got, row[fact])
        for row in ROWS
        for fact in FACTS
        if (got := getattr(_read(row), fact)) is not None and got != row[fact]
    ]
    assert wrong == []


def test_the_share_found_is_recorded() -> None:
    """Found and stated, per fact. A change of either number is a change to look at."""
    stated = Counter(fact for row in ROWS for fact in FACTS if row[fact] is not None)
    found = Counter(fact for row in ROWS for fact in FACTS if getattr(_read(row), fact) is not None)
    assert {fact: (found[fact], stated[fact]) for fact in FACTS} == {
        "gender": (39, 39),
        "fit": (13, 13),
        "fabric": (20, 20),
        "sleeve": (9, 9),
        "pattern": (14, 14),
    }


@pytest.mark.parametrize(
    "title", [None, "", "   ", 7, "|", "with", "with cotton", "\x00", "%" * 5000]
)
def test_nothing_said_is_nothing_known(title: Any) -> None:
    assert title_facts(title) == TitleFacts()


@pytest.mark.parametrize(
    "title",
    [
        "Wonder Woman Graphic Tee",
        "Spider Man Tee",
        "Game Boy Tee",
        "Baby Pink Tee",
        "Cottonworld Tee",
        "Silky Tee",
        "Non Printed Tee",
        "Full Zip Long Regular Tee",
        "Short Plain Checks Tee",
    ],
)
def test_words_that_only_look_like_a_fact(title: str) -> None:
    assert title_facts(title) == TitleFacts()


@pytest.mark.parametrize(
    ("title", "fact", "want"),
    [
        # a mix or an imitation is not the pure fabric
        ("Men's Cotton Polyester Blend Hoodie", "fabric", None),
        ("Cotton Linen Blend Shirt", "fabric", None),
        ("Cotton Lycra Blend Leggings", "fabric", None),
        ("Poly Cotton Track Pants", "fabric", None),
        ("Cotton Rich T-Shirt", "fabric", None),
        ("Cotton Spandex Jeans", "fabric", None),
        ("Art Silk Saree", "fabric", None),
        ("Faux Silk Saree", "fabric", None),
        ("Acrylic Wool Sweater", "fabric", None),
        ("Women's Cotton Lycra Leggings", "fabric", "cotton lycra"),
        ("Cotton Blend Kurta", "fabric", "cotton blend"),
        # `printed` steps back for a named print only
        ("Women's Solid Kurta Printed Dupatta Set", "pattern", None),
        ("Solid and Printed T-Shirt Combo", "pattern", None),
        ("Embroidered Yoke Printed Kurta", "pattern", None),
        ("Floral Printed Kurta", "pattern", "floral"),
        # the length of trousers is not a sleeve
        ("Women's Three Quarter Pants", "sleeve", None),
        ("Men's Three Quarter Shorts", "sleeve", None),
        ("Three Quarter Sleeve Kurta", "sleeve", "three-quarter sleeve"),
    ],
)
def test_titles_the_review_read_wrong(title: str, fact: str, want: str | None) -> None:
    assert getattr(title_facts(title), fact) == want


@pytest.mark.parametrize("brand", [None, "", " ", "(", "[a-", "\\", 7])
def test_any_brand_text_is_safe(brand: Any) -> None:
    assert title_facts("Men Cotton Shirt", brand).fabric == "cotton"


def test_a_long_title_is_read_at_once() -> None:
    title = "cotton men slim fit full sleeve printed " * 2_000
    assert title_facts(title, "cotton men").gender is None


def test_the_values_are_the_ones_a_sellers_facts_use() -> None:
    packs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(PACKS.glob("*.json"))]
    fabrics = {
        str(value).lower()
        for pack in packs
        for row in pack.get("valid_values", [])
        if row["key"] == "fabric_type"
        for value in row["values"]
    }
    assert fabrics - set(FABRICS) == {"net"} and set(FABRICS) <= fabrics
    said = {
        (fact, getattr(_read(row), fact)) for row in ROWS for fact in ("fit", "sleeve", "pattern")
    }
    for fact, key in (("fit", "fit"), ("sleeve", "sleeve_length"), ("pattern", "pattern")):
        assert {v for f, v in said if f == fact and v is not None} <= set(VOCAB[key])
