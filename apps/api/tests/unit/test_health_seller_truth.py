"""The seller's facts and brand voice on the health engine's input (`seller_truth`)."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.resolved_facts import CellFacts, FamilySummary, ProductFacts, ResolvedFact
from app.services.listing_health import seller_truth as truth_module
from app.services.listing_health.seller_truth import (
    NO_TRUTH,
    SellerTruth,
    brand_name_of,
    load_seller_truth,
    product_name_of,
    seller_truth_of,
    varies_by_of,
    with_seller_truth,
)
from app.services.listing_health.store import input_digest
from mkos_schemas.health import MAX_HEALTH_ATTRIBUTES, EvaluateRequest, HealthListing
from tests.unit.test_health_digest_pin import BASE, PINNED
from tests.unit.test_photo_targets import _facts

VOICE = {"audience": "Working women", "words_to_avoid": ["cheap"]}


def _fact(key: str, value: Any, **over: Any) -> ResolvedFact:
    return ResolvedFact(key=key, value=value, normalized=value, **{"source": "seller", **over})


def _listing(**over: Any) -> HealthListing:
    return HealthListing(source="kuinn_draft", marketplace="amazon", title="Navy Kurta", **over)


def _request(listing: HealthListing) -> EvaluateRequest:
    data = json.loads(json.dumps(BASE))
    data["listing"] = {
        **data["listing"],
        **listing.model_dump(mode="json", include={"facts", "product_name", "varies_by"}),
    }
    return EvaluateRequest.model_validate(data)


def test_seller_and_confirmed_values_are_sent_and_an_unconfirmed_ai_read_is_not() -> None:
    facts = _facts(
        fabric=_fact("fabric", "Cotton"),
        neckline=_fact("neckline", "V-neck", source="ai"),
        color=_fact("color", "Navy", source="ai", confirmed_at="2026-12-20T00:00:00Z"),
    )
    truth = seller_truth_of(facts, VOICE)
    assert truth.facts == {"color": "Navy", "fabric": "Cotton"}
    assert truth.brand_profile is not None and set(truth.brand_profile) == {"brand_voice"}
    assert truth.brand_profile["brand_voice"]["words_to_avoid"] == ["cheap"]


def test_gender_and_origin_columns_are_sent_under_the_names_the_engine_reads() -> None:
    facts = _facts(fabric=_fact("fabric", "Cotton"))
    facts = facts.model_copy(
        update={
            "identity": facts.identity.model_copy(update={"gender": "women"}),
            "compliance": facts.compliance.model_copy(update={"country_of_origin": "IN"}),
        }
    )
    assert seller_truth_of(facts, None).facts == {
        "country_of_origin": "IN",
        "fabric": "Cotton",
        "gender": "women",
    }


def test_a_marketplace_value_is_sent_only_once_the_seller_confirms_it() -> None:
    color = _fact("color", "Navy", source="marketplace")
    fabric = _fact("fabric", "Cotton", source="marketplace", confirmed_at="2026-12-20T00:00:00Z")
    assert seller_truth_of(_facts(color=color, fabric=fabric), None).facts == {"fabric": "Cotton"}
    assert seller_truth_of(_facts(color=color), None) == NO_TRUTH


def test_nothing_stored_is_no_truth_and_leaves_the_listing_alone() -> None:
    assert seller_truth_of(None, None) == NO_TRUTH
    assert seller_truth_of(_facts(), None) == NO_TRUTH
    listing = _listing()
    assert with_seller_truth(listing, NO_TRUTH) is listing


def test_a_value_the_contract_would_refuse_is_left_out_and_the_rest_is_sent() -> None:
    facts = _facts(
        **{
            "Bad Key": _fact("Bad Key", "x"),
            "blank": _fact("blank", ""),
            "care": _fact("care", '{"password": "x"}'),
            "fabric": _fact("fabric", "Cotton"),
            "huge": _fact("huge", "x" * (truth_module.FACTS_BUDGET + 1)),
        }
    )
    assert seller_truth_of(facts, None).facts == {"fabric": "Cotton"}


def test_too_many_facts_are_cut_to_the_contract_cap() -> None:
    many = {f"k{i:03}": _fact(f"k{i:03}", "x") for i in range(MAX_HEALTH_ATTRIBUTES + 5)}
    truth = seller_truth_of(_facts(**many), None)
    assert truth.facts is not None and len(truth.facts) == MAX_HEALTH_ATTRIBUTES
    assert with_seller_truth(_listing(), truth).facts == truth.facts


def test_a_voice_with_a_secret_named_key_is_left_out() -> None:
    voice = {**VOICE, "audience": '{"password": "x"}'}
    assert seller_truth_of(None, voice).brand_profile is None


def test_the_listing_keeps_every_other_field() -> None:
    listing = _listing(attributes={"color": "Red"}, backend_terms=["kurta"])
    got = with_seller_truth(listing, SellerTruth({"color": "Navy"}, {"brand_voice": VOICE}))
    assert got.facts == {"color": "Navy"} and got.attributes == {"color": "Red"}
    assert got.model_dump(exclude={"facts", "brand_profile"}) == listing.model_dump(
        exclude={"facts", "brand_profile"}
    )


def test_a_refused_truth_never_fails_the_scan() -> None:
    listing = _listing()
    assert with_seller_truth(listing, SellerTruth({"Bad Key": "x"})) is listing


def test_facts_move_the_digest_and_their_absence_does_not() -> None:
    bare = input_digest(_request(_listing()))
    assert bare.hex() == PINNED["golden"]
    assert input_digest(_request(_listing(facts={"color": "Navy"}))) != bare


@pytest.mark.parametrize("product", [None, uuid.uuid4()])
async def test_an_imported_listing_reads_nothing(product: uuid.UUID | None) -> None:
    reads: list[str] = []

    async def resolve(product_id: uuid.UUID) -> Any:
        reads.append("facts")
        return _facts(fabric=_fact("fabric", "Cotton"))

    async def for_prompt() -> dict[str, Any]:
        reads.append("brand")
        return {"brand_voice": None, "brand_names": ["Acme"]}

    uow: Any = SimpleNamespace(
        product_facts=SimpleNamespace(resolve=resolve),
        brand_profile=SimpleNamespace(for_prompt=for_prompt),
    )
    truth = await load_seller_truth(uow, product)
    if product is None:
        assert truth == NO_TRUTH and reads == []
    else:
        assert truth == SellerTruth({"fabric": "Cotton"}, None) and reads == ["brand", "facts"]


# ---- the colour and size of a variant ----


def _variant(**attrs: ResolvedFact) -> ProductFacts:
    return _facts("variant", **attrs).model_copy(update={"colour_key": "navy", "size_key": "m"})


def _style(theme: str, cells: list[tuple[str | None, str | None]], **attrs: Any) -> ProductFacts:
    family = FamilySummary(
        theme=theme,
        colours=["red", "navy", "green"],
        size_run=["s", "m", "xl"],
        cells=[CellFacts(colour_key=colour, size_key=size) for colour, size in cells],
    )
    return _facts("style", **attrs).model_copy(update={"family": family})


def test_a_variants_own_colour_and_size_are_sent() -> None:
    assert seller_truth_of(_variant(), None).facts == {"color": "navy", "size": "m"}
    # its own attribute keeps the seller's value; one inherited from the style is not its colour
    held = _variant(
        color=_fact("color", "Red", inherited_from="style"), size=_fact("size", "Medium")
    )
    assert seller_truth_of(held, None).facts == {"color": "navy", "size": "Medium"}
    blank = _variant(size=_fact("size", ""))
    assert seller_truth_of(blank, None).facts == {"color": "navy", "size": "m"}


def test_a_style_sends_what_its_available_variants_are_sold_in() -> None:
    cells: list[tuple[str | None, str | None]] = [("navy", "m"), ("navy", "s"), ("red", "m")]
    both = seller_truth_of(_style("size_color", cells), None).facts
    assert both == {"color": ["red", "navy"], "size": ["s", "m"]}  # green and xl are not sold
    # an attribute that is not sent (nobody confirmed it) does not hold the list back
    read = _fact("color", "Maroon", source="ai")
    assert seller_truth_of(_style("size_color", cells, color=read), None).facts == both
    blank = _fact("color", "")  # nor does an empty one
    assert seller_truth_of(_style("size_color", cells, color=blank), None).facts == both
    held = _fact("color", "Navy")
    one = seller_truth_of(_style("size", [(None, "m"), (None, "s")], color=held), None).facts
    assert one == {"color": "Navy", "size": ["s", "m"]}  # one colour: the style's own attribute


@pytest.mark.parametrize("own", ["Navy", "Multicolor"])
def test_a_styles_own_colour_is_never_replaced_by_the_colours_it_is_sold_in(own: str) -> None:
    cells: list[tuple[str | None, str | None]] = [("navy", "m"), ("red", "m")]
    held = _fact("color", own)
    both = seller_truth_of(_style("size_color", cells, color=held), None).facts
    assert both == {"color": own, "size": ["m"]}
    colours: list[tuple[str | None, str | None]] = [("navy", None), ("red", None)]
    assert seller_truth_of(_style("color", colours, color=held), None).facts == {"color": own}


@pytest.mark.parametrize("facts", [_facts(), _style("size", []), _facts("style")])
def test_a_product_with_no_variant_sends_no_colour_or_size(facts: ProductFacts) -> None:
    assert seller_truth_of(facts, None).facts is None


def test_a_variants_size_moves_the_digest() -> None:
    before = seller_truth_of(_style("size", [(None, "s")]), None)
    after = seller_truth_of(_style("size", [(None, "s"), (None, "m")]), None)
    digests = [input_digest(_request(with_seller_truth(_listing(), t))) for t in (before, after)]
    assert digests[0] != digests[1]


# ---- the brand name ----


def _branded(name: str | None) -> ProductFacts:
    facts = _facts()
    identity = facts.identity.model_copy(update={"brand_name": name})
    return facts.model_copy(update={"identity": identity})


def test_a_draft_carries_the_brand_and_a_snapshot_keeps_the_marketplaces() -> None:
    truth = seller_truth_of(_branded(" Pure Threads "), None)
    assert with_seller_truth(_listing(), truth).brand == "Pure Threads"
    live = HealthListing(source="live_snapshot", marketplace="amazon", brand="PURE THREADS")
    assert with_seller_truth(live, truth) is live
    with_facts = SellerTruth({"color": "Navy"}, None, "Pure Threads")
    assert with_seller_truth(live, with_facts).brand == "PURE THREADS"


@pytest.mark.parametrize(
    ("name", "sent"),
    [(None, None), ("  ", None), ("x" * 250, "x" * 200), ('{"password": "x"}', None)],
)
def test_a_brand_the_contract_would_refuse_is_cut_or_left_out(
    name: str | None, sent: str | None
) -> None:
    assert brand_name_of(_branded(name)) == sent


# ---- the product's name ----


def _named(title: str | None) -> ProductFacts:
    facts = _facts()
    identity = facts.identity.model_copy(update={"title": title})
    return facts.model_copy(update={"identity": identity})


@pytest.mark.parametrize("source", ["kuinn_draft", "live_snapshot"])
def test_the_sellers_name_for_the_product_is_sent_beside_the_facts(source: str) -> None:
    truth = seller_truth_of(_named(" Printed Cotton Kurta Set "), None)
    listing = HealthListing(source=source, marketplace="amazon", title="Blue Kurta Set")
    sent = with_seller_truth(listing, truth)
    assert sent.product_name == "Printed Cotton Kurta Set"
    assert sent.title == "Blue Kurta Set"
    assert "Printed Cotton Kurta Set" not in (sent.facts or {}).values()  # a name, not a fact


@pytest.mark.parametrize(
    ("title", "sent"),
    [(None, None), ("  ", None), ("x" * 600, "x" * 500), ('{"password": "x"}', None)],
)
def test_a_name_the_contract_would_refuse_is_cut_or_left_out(
    title: str | None, sent: str | None
) -> None:
    assert product_name_of(_named(title)) == sent


def test_the_products_name_moves_the_digest_and_its_absence_does_not() -> None:
    assert input_digest(_request(_listing(product_name=None))).hex() == PINNED["golden"]
    named = input_digest(_request(_listing(product_name="Printed Cotton Kurta Set")))
    assert named.hex() != PINNED["golden"]


# ---- a listing brought in from the marketplace, and what the variants differ in ----


@pytest.mark.parametrize(
    ("brought_in", "sent"),
    [
        (set(), "Printed Kurta Set"),
        ({"Printed Kurta Set"}, None),  # the marketplace's own title: the copy vouched for itself
        ({"  Printed Kurta Set "}, None),
        ({"PRINTED  kurta set"}, None),  # another case and spacing state nothing new
        ({"Printed Kurta"}, "Printed Kurta Set"),  # the seller has changed it since
    ],
)
async def test_a_title_brought_in_from_the_marketplace_is_not_the_sellers_name(
    brought_in: set[str], sent: str | None
) -> None:
    asked: list[uuid.UUID] = []

    async def titles(product_id: uuid.UUID) -> set[str]:
        asked.append(product_id)
        return brought_in

    async def for_prompt() -> dict[str, Any]:
        return {}

    uow: Any = SimpleNamespace(
        listings=SimpleNamespace(brought_in_titles=titles),
        brand_profile=SimpleNamespace(for_prompt=for_prompt),
    )
    product = uuid.uuid4()
    truth = await load_seller_truth(uow, product, facts=_named("Printed Kurta Set"))
    assert truth.product_name == sent and asked == [product]


def _sold_in(theme: str | None, colours: list[str], sizes: list[str]) -> ProductFacts:
    family = FamilySummary(theme=theme, colours=colours, size_run=sizes, cells=[])
    return _facts("style").model_copy(update={"family": family})


@pytest.mark.parametrize(
    ("theme", "colours", "sizes", "axes"),
    [
        ("size_color", ["navy"], ["m", "l"], {"color", "size"}),  # one colour, and still the axis
        ("size", ["navy"], ["m"], {"size"}),
        ("color", ["navy"], ["m"], {"color"}),
        (None, ["navy", "red"], ["m"], {"color"}),
        (None, ["navy"], ["m"], set()),
        ("size", ["navy", "red"], [], {"color"}),
        ("size_color", [], [], set()),
    ],
)
def test_a_style_says_what_its_variants_differ_in(
    theme: str | None, colours: list[str], sizes: list[str], axes: set[str]
) -> None:
    """The engine takes the same axes out of a main title (its `test_family_fix` holds this table)."""
    facts = _sold_in(theme, colours, sizes)
    assert set(varies_by_of(facts) or ()) == axes
    sent = with_seller_truth(_listing(), seller_truth_of(facts, None))
    assert set(sent.varies_by or ()) == axes and sent.varies_by != []


def test_one_product_and_one_variant_differ_in_nothing() -> None:
    assert varies_by_of(None) is None and varies_by_of(_facts()) is None
    assert varies_by_of(_variant()) is None


def test_what_the_variants_differ_in_moves_the_digest() -> None:
    assert input_digest(_request(_listing(varies_by=None))).hex() == PINNED["golden"]
    assert input_digest(_request(_listing(varies_by=["size"]))).hex() != PINNED["golden"]
