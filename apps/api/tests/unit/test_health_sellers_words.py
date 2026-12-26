"""A listing's details reach the health engine in the seller's own words (`seller_truth`), so a
detail Kuinn itself wrote from the seller's facts is never called wrong, and a changed one still is.

The live listings here are the real Amazon payload of a product, read back by the real builder."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from app.adapters.amazon.mapping import item_payload
from app.adapters.base import AdapterItem, AdapterListing
from app.adapters.registry import snapshot_index, snapshot_sent, snapshot_value_index
from app.adapters.snapshots import SnapshotRow
from app.core.resolved_facts import (
    Commercial,
    Compliance,
    Identifier,
    Identity,
    Package,
    PartyFacts,
    ProductFacts,
    ResolvedFact,
)
from app.db.seed_templates import seed_templates
from app.services.composition import normalized, parse_composition
from app.services.listing_health.builder import (
    build_draft_health_listing,
    build_health_listing,
)
from app.services.listing_health.seller_truth import (
    NO_FACT_SENT,
    seller_truth_of,
    with_seller_truth,
)
from app.services.seller_facts import seller_facts, seller_overlay
from mkos_schemas.health import HealthListing
from tests.adapters.amazon_support import listing as canonical
from tests.adapters.amazon_support import template

KURTA = "ethnic_wear_kurta_sets"
AMAZON = sorted({s.template.category for s in seed_templates()})
KURTA_SET = {
    "color": "Navy Blue",
    "fabric_type": "Cotton Spandex",
    "size": "2XL",
    "sleeve_length": "3/4",
    "fit": "Regular Fit",
    "neckline": "V Neck",
    "pattern": "Printed",
    "number_of_pieces": 3,
    "kurta_type": "Anarkali",
}
T_SHIRT = {
    "color": "navy",
    "fabric_type": "Cotton",
    "size": "L",
    "sleeve_length": "Short Sleeve",
    "fit": "Slim",
    "neckline": "Crew Neck",
}
JEANS = {
    "color": "Blue",
    "fabric_type": "Denim",
    "size": "32",
    "fit": "Slim",
    "leg_style": "Tapered",
}
PRODUCTS = [
    (KURTA, KURTA_SET, "Cotton 60% / Viscose 40%"),
    ("tshirts", T_SHIRT, "100% cotton"),
    ("jeans", JEANS, "98% Cotton + 2% Elastane"),
]


def _product(attributes: dict[str, Any], fibres: str) -> ProductFacts:
    """A product as the API stores it: typed values, no normalised form."""
    said = {k: ResolvedFact(key=k, value=v, source="seller") for k, v in attributes.items()}
    said["fiber_composition"] = ResolvedFact(
        key="fiber_composition",
        value=fibres,
        normalized=normalized(parse_composition(fibres)),
        source="seller",
    )
    return ProductFacts(
        product_id=uuid.uuid4(),
        sku="SKU-1",
        level="standalone",
        identity=Identity(title="A name", brand_name="Acme", style_number="ST-1", gender="women"),
        commercial=Commercial(mrp="999.00", selling_price="499.00", currency="INR"),
        package=Package(length_cm="30", breadth_cm="20", height_cm="5", weight_g=400),
        product_weight_g=180,
        compliance=Compliance(
            country_of_origin="IN",
            manufacturer=PartyFacts(legal_name="Acme Mills", address="1 Mill Road"),
        ),
        identifier=Identifier(type="ean", value="4006381333931", status="provided"),
        attributes=said,
    )


def _live(category: str, raw: dict[str, Any]) -> HealthListing:
    row = SnapshotRow(
        id=uuid.uuid4(),
        listing_id=uuid.uuid4(),
        marketplace="amazon",
        product_type="X",
        content={"title": "A name"},
        attributes=raw,
        price=None,
        fetched_at=datetime.now(UTC),
    )
    index = snapshot_value_index("amazon", snapshot_index("amazon", template(category).template))
    return build_health_listing(row, attribute_index=index, category=category)[0]


def _sent(category: str, facts: ProductFacts) -> tuple[dict[str, Any], HealthListing]:
    """The product's real Amazon attributes, and its draft."""
    pinned = template(category)
    typed = {k: f.value for k, f in facts.attributes.items() if k != "fiber_composition"}
    body = canonical().model_copy(update={"product_id": facts.product_id, "attributes": typed})
    draft = seller_overlay(body, facts, pinned.template)
    unit = AdapterItem(facts.product_id, "SKU-1", "standalone")
    whole = AdapterListing(
        listing_id=uuid.uuid4(),
        seller_sku="SKU-1",
        idempotency_key="k",
        listing=draft,
        items=(unit,),
        variation_theme=None,
        template=pinned,
        unit_facts={facts.product_id: seller_facts(facts)},
        image_refs={i.image_id: f"https://i.example.test/{i.image_id}.jpg" for i in draft.images},
    )
    health, _ = build_draft_health_listing(
        draft, listing_id=uuid.uuid4(), listing_version_id=uuid.uuid4(), category=category
    )
    return dict(item_payload(whole, unit, pinned).payload["attributes"]), health


def _wrong(listing: HealthListing) -> dict[str, Any]:
    """The details the engine would find no fact for, or another value in the facts."""
    facts = listing.facts or {}
    wrong = {k: v for k, v in listing.attributes.items() if facts.get(k) != v}
    if str(wrong.get("gender", "")).casefold() == facts.get("gender"):
        del wrong["gender"]  # "Women" for women: the engine ignores the case
    return {k: v for k, v in wrong.items() if k != "brand_name"}  # compared only when a fact


@pytest.mark.parametrize(("category", "attributes", "fibres"), PRODUCTS)
def test_what_kuinn_wrote_from_the_sellers_facts_is_never_wrong(
    category: str, attributes: dict[str, Any], fibres: str
) -> None:
    facts = _product(attributes, fibres)
    raw, draft = _sent(category, facts)
    truth = seller_truth_of(facts, None, marketplace="amazon", template=template(category).template)
    live = with_seller_truth(_live(category, raw), truth)
    assert {"color", "style", "fiber_composition", "gender"} <= set(live.attributes)
    assert _wrong(live) == {}
    drafted = with_seller_truth(draft, truth)
    assert "style" in drafted.attributes and _wrong(drafted) == {}
    assert not NO_FACT_SENT & (set(live.attributes) | set(drafted.attributes))


@pytest.mark.parametrize("category", AMAZON)
def test_every_word_kuinn_translates_for_amazon_comes_back_as_the_sellers(category: str) -> None:
    """The guard for the whole class: each value of each mapped detail, in each category."""
    made = template(category).template
    tried = 0
    for key, spec in made.specs.items():
        for typed in {*spec.value_map, *(spec.allowed_values or ())}:
            entries = snapshot_sent("amazon", made, key, typed)
            if not entries or key in NO_FACT_SENT or key == "country_of_origin":
                continue
            facts = _product({"color": "Red", key: typed}, "100% Cotton")
            truth = seller_truth_of(facts, None, marketplace="amazon", template=made)
            live = with_seller_truth(_live(category, {str(spec.marketplace_field): entries}), truth)
            assert live.attributes[key] == typed, (key, typed, entries)
            tried += 1
    if any(spec.marketplace_field for spec in made.specs.values()):
        assert tried > 5
    else:  # no Amazon field is known for it yet, so Kuinn translates nothing for Amazon
        assert (category, tried) == ("other_clothing", 0)


@pytest.mark.parametrize(
    ("field", "now", "key"),
    [
        ("color", "Red", "color"),
        ("neck_style", "Round Neck", "neckline"),
        ("style", "Festive", "style"),
        ("fabric_type", "100% Silk", "fiber_composition"),
        ("fabric_type", "40% Cotton, 60% Viscose", "fiber_composition"),
        ("department", "Men", "gender"),
    ],
)
def test_a_detail_changed_on_the_marketplace_is_still_found(field: str, now: str, key: str) -> None:
    facts = _product(KURTA_SET, "60% Cotton, 40% Viscose")
    raw, _ = _sent(KURTA, facts)
    fields = {str(s.marketplace_field): k for k, s in template(KURTA).template.specs.items()}
    field = next((f for f, k in fields.items() if k == key), field)
    assert field in raw, sorted(raw)
    raw[field] = [{"value": now}]
    truth = seller_truth_of(facts, None, marketplace="amazon", template=template(KURTA).template)
    assert _wrong(with_seller_truth(_live(KURTA, raw), truth)) == {key: now}


def test_a_style_the_seller_typed_is_kept_and_an_ai_read_makes_none() -> None:
    made = template(KURTA).template
    typed = _product({**KURTA_SET, "style": "Festive"}, "100% Cotton")
    truth = seller_truth_of(typed, None, marketplace="amazon", template=made)
    assert truth.facts is not None and truth.facts["style"] == "Festive"
    read = typed.model_copy(
        update={
            "attributes": {"kurta_type": ResolvedFact(key="kurta_type", value="A", source="ai")}
        }
    )
    said = seller_truth_of(read, None, marketplace="amazon", template=made).facts
    assert said is not None and "style" not in said


def test_the_weight_is_no_fact_so_it_vouches_for_no_other_number() -> None:
    truth = seller_truth_of(_product(T_SHIRT, "100% Cotton"), None)
    assert truth.facts is not None and 180 not in truth.facts.values()
