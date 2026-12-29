"""V2 week 2 T12: which found products are most like the seller's own (`similar`): who they are
for, the facts they share, their sales rank, and one of each when only the size differs. All
titles and brands are made up."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.adapters.market import CatalogItemRead
from app.core.resolved_facts import Classification, Identity, ProductFacts, ResolvedFact
from app.services.market_data.similar import closest, family_key, own_facts
from app.services.market_data.title_facts import TitleFacts

OWN = TitleFacts(gender="men", fit="oversized", fabric="cotton", sleeve="short sleeve")


def _item(
    asin: str,
    title: str,
    *,
    brand: str | None = "RiverTee",
    rank: int | None = None,
    parent: str | None = None,
    **says: str,
) -> CatalogItemRead:
    """A found item; `says`: the facts its attributes give (T20)."""
    return CatalogItemRead(
        asin=asin,
        title=title,
        brand=brand,
        product_type="SHIRT",
        sales_rank=rank,
        parent_asin=parent,
        attributes=tuple(says.items()),
    )


def _order(own: TitleFacts, *items: CatalogItemRead) -> list[str]:
    forward = closest(items, own)
    assert forward == closest(items[::-1], own)  # never the order found in
    return [sizes[0].asin for sizes in forward]


def _facts(
    gender: str | None = "men", *, provenance: dict[str, ResolvedFact] | None = None, **values: Any
) -> ProductFacts:
    rows = {
        k: v if isinstance(v, ResolvedFact) else ResolvedFact(key=k, value=v, source="seller")
        for k, v in values.items()
    }
    return ProductFacts(
        product_id=uuid.uuid4(),
        sku="SKU-1",
        level="standalone",
        identity=Identity(gender=gender),
        classification=Classification(category="tshirts"),
        attributes=rows,
        provenance=provenance or {},
    )


# ---- the seller's own facts ----


def test_own_facts_have_the_words_a_title_is_read_in() -> None:
    found = own_facts(
        _facts(fit="Oversize", fabric_type="100% Cotton", sleeve_length="Half", pattern="Plain")
    )
    assert found == TitleFacts("men", "oversized", "cotton", "short sleeve", "solid")


@pytest.mark.parametrize("gender", ["men", "women", "unisex", "boys", "girls", "baby"])
def test_every_gender_a_product_can_have_is_known(gender: str) -> None:
    assert own_facts(_facts(gender)).gender == gender


@pytest.mark.parametrize("gender", [None, "", "N/A", "everyone"])
def test_a_gender_that_says_nothing_is_not_known(gender: str | None) -> None:
    assert own_facts(_facts(gender)).gender is None


@pytest.mark.parametrize(
    ("fabric", "want"),
    [
        ("Cotton", "cotton"),
        ("Cotton 100 %", "cotton"),
        ("Cotton Blend", "cotton blend"),
        ("60% Cotton Blend", "cotton blend"),
        ("95% Cotton, 5% Lycra", "cotton lycra"),
        # a part is not the pure fabric, and a mix we have no word for is not known
        ("60% Cotton", None),
        ("60% Pure Cotton", None),
        ("Cotton Silk", None),
        ("Premium", None),
        ("Pure Cotton", "cotton"),
        ("100% Pure Cotton", "cotton"),
        ("Premium Cotton Fabric", "cotton"),
        ("95% Cotton, 5% Elastane", None),
        ("Soft and airy", None),
        ("N/A", None),
        ("100% " * 60 + "Cotton", None),
        (7, None),
    ],
)
def test_the_own_fabric(fabric: object, want: str | None) -> None:
    assert own_facts(_facts(fabric_type=fabric)).fabric == want


def test_a_guess_nobody_confirmed_is_not_known() -> None:
    def read(key: str, value: str, at: str | None = None) -> ResolvedFact:
        return ResolvedFact(key=key, value=value, source="ai", confirmed_at=at)

    guessed = own_facts(
        _facts(
            provenance={"gender": read("gender", "men")},
            fit=read("fit", "oversized"),
            fabric_type=read("fabric_type", "Cotton"),
            sleeve_length=read("sleeve_length", "full sleeve"),
            pattern=read("pattern", "solid"),
        )
    )
    assert guessed == TitleFacts()
    said = own_facts(_facts(fit=read("fit", "oversized", "2026-12-01T00:00:00Z")))
    assert said.fit == "oversized"


def test_no_facts_are_nothing_known() -> None:
    assert own_facts(None) == TitleFacts()


# ---- who it is for ----


def test_a_clear_other_gender_is_out_and_an_unknown_one_comes_after_the_same() -> None:
    assert _order(
        OWN,
        _item("B0WOMEN001", "Women's Shirt", rank=1),
        _item("B0UNKNOWN1", "Shirt", rank=2),
        _item("B0UNISEX01", "Unisex Shirt", rank=3),
        _item("B0BOYS0001", "Boys Shirt", rank=4),
        _item("B0MEN00001", "Men's Shirt", rank=900),
    ) == ["B0MEN00001", "B0UNKNOWN1", "B0UNISEX01", "B0BOYS0001"]


@pytest.mark.parametrize(
    ("own", "young", "same", "other"),
    [("women", "Girls", "Women's", "Men's"), ("men", "Boys", "Men's", "Women's")],
)
def test_girls_on_womens_wear_and_boys_on_mens_wear_stay(
    own: str, young: str, same: str, other: str
) -> None:
    """Sellers write `Girls` on women's wear and `Boys` on men's. A stated age is children's."""
    items = (
        _item("B0YOUNG001", f"{young} Slim Jeans", rank=1),
        _item("B0AGED0001", f"{young} Jeans 5-6 Years", rank=2),
        _item("B0AGED0002", f"{young} Jeans (6 to 12 Months)", rank=3),
        _item("B0AGED0003", f"{young} 8 Yrs Denim Jeans", rank=4),
        _item("B0AGED0004", f"{young} Jeans 5-6Y", rank=5),
        _item("B0OTHER001", f"{other} Jeans", rank=6),
        _item("B0SAME0001", f"{same} Jeans", rank=900),
    )
    assert _order(TitleFacts(gender=own), *items) == ["B0SAME0001", "B0YOUNG001"]


@pytest.mark.parametrize(("own", "title"), [("girls", "Women's Jeans"), ("boys", "Men's Jeans")])
def test_grown_up_wear_is_out_for_children(own: str, title: str) -> None:
    assert _order(TitleFacts(gender=own), _item("B0GROWN001", title)) == []


@pytest.mark.parametrize(
    ("own", "title"),
    [
        ("men", "Baby Boys Cotton Shirt"),
        ("men", "Kids Boys Shirt"),
        ("men", "Toddler Boys Shirt"),
        ("men", "Kids Shirt"),
        ("women", "Infant Girls Frock"),
        ("women", "Baby Girl Dress"),
        ("women", "KIDS Girls Top"),
    ],
)
def test_childrens_wear_never_sets_an_adult_products_prices(own: str, title: str) -> None:
    kept = _order(
        own_facts(_facts(own)), _item("B0CHILD001", title, rank=1), _item("B0OTHER001", "Shirt")
    )
    assert kept == ["B0OTHER001"]


@pytest.mark.parametrize(
    "title",
    [
        "Baby Pink Top for Girls",
        "Baby Blue Kurti",
        "Baby Doll Dress for Girls",
        "Girls Crop Baby Tee",
    ],
)
def test_baby_in_a_colour_or_a_cut_is_no_child_word(title: str) -> None:
    assert _order(own_facts(_facts("women")), _item("B0WOMEN001", title)) == ["B0WOMEN001"]


def test_a_childrens_product_keeps_childrens_wear() -> None:
    assert _order(own_facts(_facts("boys")), _item("B0CHILD001", "Kids Boys Shirt")) == [
        "B0CHILD001"
    ]


@pytest.mark.parametrize("own", [TitleFacts(), TitleFacts(gender="unisex")])
def test_an_unknown_or_unisex_own_gender_puts_nobody_out(own: TitleFacts) -> None:
    found = _order(own, _item("B0WOMEN001", "Women's Shirt"), _item("B0MEN00001", "Men's Shirt"))
    assert found == ["B0MEN00001", "B0WOMEN001"]


def test_a_baby_product_is_not_the_other_of_boys_or_girls() -> None:
    items = (
        _item("B0BABYBOY1", "Baby Boys Romper"),
        _item("B0INFANT01", "Infant Romper"),
        _item("B0WOMEN001", "Women Romper"),
    )
    assert _order(TitleFacts(gender="baby"), *items) == ["B0INFANT01", "B0BABYBOY1"]
    assert _order(TitleFacts(gender="girls"), *items) == ["B0INFANT01"]


# ---- what they share ----


def test_more_shared_facts_come_before_a_better_rank() -> None:
    assert _order(
        OWN,
        _item("B0NONE0001", "Men's Shirt", rank=1),
        _item("B0ONE00001", "Men's Cotton Shirt", rank=50),
        _item("B0THREE001", "Men's Oversized Cotton Shirt Half Sleeve", rank=900),
        _item("B0THREE002", "Men's Oversized Cotton Shirt Short Sleeve"),
    ) == ["B0THREE001", "B0THREE002", "B0ONE00001", "B0NONE0001"]


def test_a_missing_fact_is_never_counted_as_different() -> None:
    """Nothing said and something else said weigh the same: only what is shared counts."""
    silent = _item("B0SILENT01", "Men's Cotton Shirt", rank=2)
    other = _item("B0OTHER001", "Men's Slim Fit Cotton Shirt", rank=3)
    assert _order(OWN, silent, other) == ["B0SILENT01", "B0OTHER001"]
    # what the seller has not said is never held against a product
    assert _order(TitleFacts(gender="men"), silent, other) == ["B0SILENT01", "B0OTHER001"]


def test_the_pattern_alone_can_decide_the_order() -> None:
    own = TitleFacts(gender="men", pattern="striped")
    solid = _item("B0SOLID001", "Men's Solid Shirt", rank=1)
    striped = _item("B0STRIPE01", "Men's Striped Shirt", rank=900)
    assert _order(own, solid, striped) == ["B0STRIPE01", "B0SOLID001"]


def test_the_brands_own_name_is_not_a_fact() -> None:
    named = _item("B0NAMED001", "Cotton Barn Men's Shirt", brand="Cotton Barn", rank=1)
    real = _item("B0REAL0001", "Men's Cotton Shirt", rank=2)
    assert _order(OWN, named, real) == ["B0REAL0001", "B0NAMED001"]


# ---- one of each when only the size differs ----


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("Men's Tee (Small)", "Men's Tee (Large)"),
        ("Men's Tee (Black, L)", "Men's Tee (Black, XXL)"),
        ("Men's Tee [Black/2XL]", "Men's Tee [Black/S]"),
        ("Men's Tee - Small", "Men's Tee - X-Large"),
        ("Men's Tee, M", "Men's Tee, Extra Large"),
        ("Men's Tee Black M", "Men's Tee Black Free Size"),
        ("Men's Tee 3X-Large", "Men's Tee 2X Large"),
        ("Men's Tee S/M", "Men's Tee L/XL"),
        ("Men's Tee Size 38 Black", "Men's Tee Size 40 Black"),
        ("Men's Tee Size: M", "Men's Tee (Size-L)"),
        ("Men's Jeans (32)", "Men's Jeans (34)"),
        ("Boys Tee 2-3 Years", "Boys Tee 11 to 12 Years"),
        ("Boys Tee (6-12 Months)", "Boys Tee"),
        ("Men\u2019s Tee | L", "MEN'S  TEE"),
    ],
)
def test_two_sizes_are_one_product(one: str, other: str) -> None:
    assert family_key("RiverTee", one) == family_key(" rivertee ", other) is not None


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("Men's Tee (Black)", "Men's Tee (Navy)"),
        ("Men's Tee Black M", "Men's Tee Navy M"),
        ("Women's Kurta Large Floral Print", "Women's Kurta Small Floral Print"),
        ("Women's Kurta (Large Floral Print)", "Women's Kurta (Small Floral Print)"),
        ("Plus Size Large Check Shirt", "Plus Size Small Check Shirt"),
        ("Men's Vest Pack of 32", "Men's Vest Pack of 34"),
        ("Men's Vest (Pack of 2)", "Men's Vest (Pack of 3)"),
        ("Men's Vest (2)", "Men's Vest (3)"),
        ("Men's Vest Pack of 2 XL", "Men's Vest Pack of 3 XL"),
        ("Men's Vest Pack of 2 X-Large", "Men's Vest Pack of 5 X-Large"),
        ("Men's Vest Set of 2 X Large", "Men's Vest Set of 3 X Large"),
        ("Men's Vest Combo 2 X-Large", "Men's Vest Combo 3 X-Large"),
        ("Boys Vest Pack of 2 3 Years", "Boys Vest Pack of 3 3 Years"),
        ("Boys Vest Pack of 2-5 Years", "Boys Vest Pack of 3-5 Years"),
        ("Men's Tee Style 38", "Men's Tee Style 40"),
        ("Men's Tee V-Neck", "Men's Tee"),
    ],
)
def test_two_products_stay_two(one: str, other: str) -> None:
    assert family_key("RiverTee", one) != family_key("RiverTee", other)


@pytest.mark.parametrize("brand", [None, "", "  ", "Generic", " GENERIC "])
def test_no_brand_is_never_joined(brand: str | None) -> None:
    assert family_key(brand, "Men's Tee (Small)") is None
    items = (_item("B0A0000001", "Tee (S)", brand=brand), _item("B0A0000002", "Tee", brand=brand))
    assert _order(TitleFacts(), *items) == ["B0A0000001", "B0A0000002"]


@pytest.mark.parametrize("title", [None, "", "XL", "(Small)", "Size 32", " - "])
def test_a_title_that_is_only_a_size_is_never_joined(title: str | None) -> None:
    assert family_key("RiverTee", title) is None


def test_the_best_one_of_the_sizes_stays_and_another_brand_is_another_product() -> None:
    assert _order(
        OWN,
        _item("B0SIZE0001", "Men's Tee (Small)", rank=12),
        _item("B0SIZE0002", "Men's Tee (Medium)", rank=10),
        _item("B0SIZE0003", "Men's Tee (Large)"),
        _item("B0OTHER001", "Men's Tee (Medium)", brand="Hill", rank=11),
    ) == ["B0SIZE0002", "B0OTHER001"]


def test_the_other_sizes_follow_the_one_that_stands_for_them_each_asin_once() -> None:
    small, large = _item("B0SIZE0001", "Tee (S)", rank=2), _item("B0SIZE0002", "Tee (L)", rank=1)
    again = _item("B0SIZE0001", "Tee (S)", rank=9)
    assert closest([small, again, large], TitleFacts()) == [(large, small)]


# ---- the marketplace's own families ----


def _families(*items: CatalogItemRead) -> list[list[str]]:
    forward = closest(items, TitleFacts())
    assert forward == closest(items[::-1], TitleFacts())  # never the order found in
    return [[i.asin for i in sizes] for sizes in forward]


def test_sizes_and_colours_under_one_parent_are_one_product() -> None:
    """Titles no rule could join: another colour, other words."""
    assert _families(
        _item("B0BLACK001", "Men's Tee Black", rank=3, parent="B0PARENT01"),
        _item("B0NAVY0001", "Navy Everyday Tee for Men", rank=1, parent="B0PARENT01"),
        _item("B0OTHER001", "Men's Polo", rank=2, parent="B0PARENT02"),
    ) == [["B0NAVY0001", "B0BLACK001"], ["B0OTHER001"]]


def test_the_parent_itself_is_the_same_product_when_it_was_found() -> None:
    assert _families(
        _item("B0PARENT01", "Everyday Tee", rank=1),
        _item("B0NAVY0001", "Men's Tee Navy", rank=2, parent="B0PARENT01"),
    ) == [["B0PARENT01", "B0NAVY0001"]]


@pytest.mark.parametrize("other", ["Hill", None, "Generic"])
def test_guard_two_brands_under_one_parent_stay_two(other: str | None) -> None:
    """Guard: the title rule never joins two brands, and neither may the parent."""
    assert _families(
        _item("B0RIVER001", "Men's Tee", rank=1, parent="B0PARENT01"),
        _item("B0OTHER001", "Men's Tee", rank=2, parent="B0PARENT01", brand=other),
    ) == [["B0RIVER001"], ["B0OTHER001"]]
    # nor when the parent itself carries the other brand
    assert _families(
        _item("B0PARENT01", "Men's Tee", rank=1, brand=other),
        _item("B0RIVER001", "Men's Tee", rank=2, parent="B0PARENT01"),
    ) == [["B0PARENT01"], ["B0RIVER001"]]


@pytest.mark.parametrize("brand", [None, "Generic"])
def test_items_without_a_brand_are_joined_by_their_parent_only(brand: str | None) -> None:
    assert _families(
        _item("B0SIZE0001", "Tee (S)", brand=brand, rank=1, parent="B0PARENT01"),
        _item("B0SIZE0002", "Tee (M)", brand=brand, rank=2, parent="B0PARENT01"),
        _item("B0SIZE0003", "Tee (L)", brand=brand, rank=3),
    ) == [["B0SIZE0001", "B0SIZE0002"], ["B0SIZE0003"]]


def test_a_size_without_a_parent_joins_the_family_that_has_its_title() -> None:
    """The size with the best rank has no parent and only the black one has its title: all three
    are one product, whatever the ranks are."""
    assert _families(
        _item("B0BLACK00S", "Men's Tee Black (S)", rank=1),
        _item("B0NAVY0001", "Men's Tee Navy (M)", rank=2, parent="B0PARENT01"),
        _item("B0BLACK00L", "Men's Tee Black (L)", rank=3, parent="B0PARENT01"),
    ) == [["B0BLACK00S", "B0NAVY0001", "B0BLACK00L"]]


def test_two_families_with_one_title_stay_two() -> None:
    assert _families(
        _item("B0FIRST001", "Men's Tee (S)", rank=2, parent="B0PARENT01"),
        _item("B0SECOND01", "Men's Tee (M)", rank=3, parent="B0PARENT02"),
        _item("B0LOOSE001", "Men's Tee (L)", rank=4),
    ) == [["B0FIRST001", "B0LOOSE001"], ["B0SECOND01"]]


def test_guard_with_no_parent_only_the_title_joins() -> None:
    """Guard: what the rule gave before the marketplace was asked for families."""
    assert _families(
        _item("B0SIZE0001", "Men's Tee Black (S)", rank=3),
        _item("B0SIZE0002", "Men's Tee Black (M)", rank=1),
        _item("B0NAVY0001", "Men's Tee Navy (M)", rank=2),
        _item("B0NOBRAND1", "Men's Tee Black (M)", brand=None, rank=4),
    ) == [["B0SIZE0002", "B0SIZE0001"], ["B0NAVY0001"], ["B0NOBRAND1"]]


# ---- what the item's own attributes say (T27) ----


def test_the_attributes_decide_when_the_titles_name_no_fact() -> None:
    """The proof of T27: fails with the titles alone, where the better rank wins."""
    slim = _item("B0SLIM0001", "Everyday Shirt", rank=1, fabric="Polyester", fit="Slim")
    ours = _item("B0OURS0001", "Weekend Shirt", rank=900, fabric="100% Cotton", fit="Oversized")
    assert _order(OWN, slim, ours) == ["B0OURS0001", "B0SLIM0001"]


@pytest.mark.parametrize(
    ("own", "out", "kept"),
    [
        ("men", ("women", "female", "girls", "boys", "kids", "baby"), ("men", "male", "unisex")),
        ("women", ("men", "male", "girls", "boys", "kids", "baby"), ("women", "female", "unisex")),
        ("boys", ("women", "female", "girls", "men"), ("boys", "male", "kids", "baby", "unisex")),
        ("girls", ("men", "male", "boys", "women"), ("girls", "female", "kids", "baby")),
        ("baby", ("men", "women"), ("baby", "boys", "girls", "kids", "male", "female")),
        ("unisex", (), ("men", "women", "kids", "unisex")),
        (None, (), ("men", "women", "kids", "unisex")),
    ],
)
def test_a_clear_other_gender_in_the_attributes_is_out(
    own: str | None, out: tuple[str, ...], kept: tuple[str, ...]
) -> None:
    """With no gender word in any title."""
    items = [
        _item(f"B0{g.upper():0>8}", f"Shirt No {n}", gender=g) for n, g in enumerate((*out, *kept))
    ]
    found = _order(TitleFacts(gender=own), *items)
    assert sorted(found) == sorted(f"B0{g.upper():0>8}" for g in kept)


def test_the_same_gender_in_the_attributes_comes_first() -> None:
    assert _order(
        OWN,
        _item("B0UNKNOWN1", "Cotton Shirt", rank=1),
        _item("B0MALE0001", "Everyday Shirt", rank=2, gender="male"),
        _item("B0MEN00001", "Weekend Shirt", rank=900, gender="men"),
    ) == ["B0MEN00001", "B0UNKNOWN1", "B0MALE0001"]


def test_the_attributes_never_bring_back_what_the_title_puts_out() -> None:
    items = (
        _item("B0WOMEN001", "Women's Shirt", gender="men"),
        _item("B0CHILD001", "Kids Shirt", gender="men"),
        _item("B0MEN00001", "Shirt", gender="men"),
    )
    assert _order(OWN, *items) == ["B0MEN00001"]


def test_when_the_title_clearly_says_ours_the_attributes_alone_put_nobody_out() -> None:
    """Two things said about who it is for: it stays, after the ones that are clear."""
    mixed = _item("B0MIXED001", "Men's Shirt", rank=1, gender="women")
    clear = _item("B0CLEAR001", "Men's Tee", rank=900)
    assert _order(OWN, mixed, clear) == ["B0CLEAR001", "B0MIXED001"]
    # `Unisex` fits a man too, but a child's item in the attributes is a child's
    both = _item("B0UNISEX01", "Unisex Tee", gender="women")
    child = _item("B0CHILD001", "Unisex Shirt", gender="kids")
    assert _order(OWN, both, child) == ["B0UNISEX01"]
    # `Girls` in a title is not clear: women's wear carries it too
    grown = _item("B0GROWN001", "Girls Top", gender="women")
    young = _item("B0YOUNG001", "Girls Top", gender="girls")
    assert _order(TitleFacts(gender="girls"), grown, young) == ["B0YOUNG001"]
    assert _order(TitleFacts(gender="women"), grown, young) == ["B0GROWN001"]


@pytest.mark.parametrize(
    ("title", "says", "shared"),
    [
        ("Shirt", {"fabric": "Cotton"}, True),
        ("Shirt", {"fabric": "100% Cotton Jersey"}, True),
        ("Cotton Shirt", {}, True),
        ("Cotton Shirt", {"fabric": "100% COTTON"}, True),
        # the attributes name a mix, or something we have no word for: the title alone is in doubt
        ("Cotton Shirt", {"fabric": "60% Cotton, 40% Polyester"}, False),
        ("Cotton Shirt", {"fabric": "Polyester"}, False),
        ("Cotton Shirt", {"fabric": "Fleece"}, False),
        ("Shirt", {"fabric": "60% Cotton"}, False),
        ("Shirt", {"fabric": "Poly Cotton"}, False),
        ("Shirt", {"fit": "Oversized Fit"}, True),
        ("Oversized Shirt", {"fit": "Regular"}, False),
        ("Oversized Shirt", {"fit": "Athletic"}, True),
        ("Shirt", {"sleeve": "half_sleeve"}, True),
        ("Shirt", {"sleeve": "Long Sleeve"}, False),
        ("Shirt", {"pattern": "Floral Print"}, True),
        ("Printed Shirt", {"pattern": "Floral"}, True),
        ("Floral Print Shirt", {"pattern": "Printed"}, True),
        ("Floral Print Shirt", {"pattern": "Solid"}, False),
        ("Shirt", {"gsm": "220"}, True),
        ("Shirt", {"gsm": "180"}, False),
        ("Shirt", {"gsm": "heavy"}, False),
        # what we do not compare says nothing
        ("Shirt", {"neck": "Round Neck", "color": "Black", "image_count": "6"}, False),
    ],
)
def test_what_counts_as_shared(title: str, says: dict[str, str], shared: bool) -> None:
    own = TitleFacts(None, "oversized", "cotton", "short sleeve", "floral", 220)
    silent = _item("B0SILENT01", "Shirt", rank=1)
    item = _item("B0THEIRS01", title, rank=2, **says)
    assert (_order(own, silent, item)[0] == "B0THEIRS01") is shared


def test_a_missing_attribute_is_not_known_never_different() -> None:
    silent = _item("B0SILENT01", "Everyday Shirt", rank=2, gender="men", fabric="Cotton")
    other = _item("B0OTHER001", "Weekend Shirt", rank=3, gender="men", fabric="Cotton", fit="Slim")
    assert _order(OWN, other, silent) == ["B0SILENT01", "B0OTHER001"]
    # what the seller has not said is never held against a product
    assert _order(TitleFacts(gender="men"), other, silent) == ["B0SILENT01", "B0OTHER001"]


@pytest.mark.parametrize(
    ("said", "want"),
    [(220, 220), (220.0, 220), ("220", 220), (" 220 GSM ", 220), ("180-200", None), (0, None),
     (True, None), ("heavy", None), (None, None), (float("nan"), None), (float("inf"), None), (-180, None)],
)  # fmt: skip
def test_the_own_fabric_weight(said: object, want: int | None) -> None:
    assert own_facts(_facts(gsm=said)).gsm == want


def test_a_guessed_fabric_weight_is_not_known() -> None:
    guessed = ResolvedFact(key="gsm", value=220, source="ai", confirmed_at=None)
    assert own_facts(_facts(gsm=guessed)).gsm is None
