"""v2-1 T29 (AC11; B2, B6, D17): the `HealthListing` builder from a stored snapshot. Pure: a
Kuinn snapshot is `live_snapshot`, an imported one `imported`; content is cut to the v2-0 caps
and never raises; raw Amazon attributes land under their Kuinn key through the attribute index
(image, content, keyword, variant and price paths left out); the price is the row's."""

from __future__ import annotations

import ast
import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.adapters.amazon.mapping import reverse_index
from app.adapters.amazon.snapshot import normalise_item
from app.adapters.base import PRICE_PATHS
from app.adapters.snapshots import SnapshotRow
from app.services.listing_health import builder
from app.services.listing_health.builder import build_health_listing
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from mkos_schemas.health import HealthListing, HealthListingRef
from tests.adapters.amazon_support import template

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "snapshots" / "kurta_live.json"
SNAPSHOT = uuid.UUID("00000000-0000-4000-8000-0000000000d1")
LISTING = uuid.UUID("00000000-0000-4000-8000-0000000000d2")
FETCHED = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
INDEX = reverse_index(template().template)


def _row(listing_id: uuid.UUID | None = LISTING, **over: Any) -> SnapshotRow:
    read = normalise_item(
        json.loads(FIXTURE.read_text()), marketplace_id="A21TJRUUN4KGV", secrets=()
    )
    assert read is not None
    values: dict[str, Any] = {
        "id": SNAPSHOT,
        "listing_id": listing_id,
        "marketplace": "amazon",
        "product_type": read.product_type,
        "content": read.content,
        "attributes": read.attributes,
        "price": read.price,
        "fetched_at": FETCHED,
    }
    values.update(over)
    return SnapshotRow(**values)


def _build(
    row: SnapshotRow, category: str | None = "ethnic_wear_kurta_sets"
) -> tuple[HealthListing, HealthListingRef]:
    return build_health_listing(row, attribute_index=INDEX, category=category)


# ---- 1, 2: the source and the ref ----


def test_kuinn_snapshot_is_live_snapshot_with_both_ids() -> None:
    listing, ref = _build(_row())
    assert listing.source == ref.source == "live_snapshot"
    assert (ref.snapshot_id, ref.listing_id, ref.marketplace) == (SNAPSHOT, LISTING, "amazon")
    assert ref.category == "ethnic_wear_kurta_sets" and ref.fetched_at == FETCHED


def test_imported_snapshot_has_no_listing() -> None:
    listing, ref = _build(_row(listing_id=None), category=None)
    assert listing.source == ref.source == "imported"
    assert ref.listing_id is None and ref.category is None and ref.snapshot_id == SNAPSHOT


def test_content_from_the_fixture() -> None:
    listing, _ = _build(_row())
    assert listing.title == "Navy Cotton Kurta for Women"
    assert listing.bullets == [
        "100% cotton, breathable for daily wear",
        "Hand block printed in Jaipur",
    ]
    assert listing.description == "A straight-cut navy kurta."
    assert listing.backend_terms == ["kurta", "cotton", "navy"]
    assert listing.brand == "Test Brand" and listing.product_type == "KURTA"
    assert listing.price == Decimal("499.00")


# ---- 3, 4: empty and over-cap content ----


def test_empty_content_is_all_none() -> None:
    listing, _ = _build(_row(content={}, attributes={}, price=None, product_type=None))
    assert (listing.title, listing.bullets, listing.description, listing.backend_terms) == (
        None,
    ) * 4
    assert (listing.brand, listing.product_type, listing.price) == (None, None, None)
    assert listing.attributes == {}


def test_over_cap_content_is_cut_never_raised() -> None:
    content = {
        "title": "T" * 600,
        "bullets": [f"bullet {i} " + "b" * 1_200 for i in range(12)] + ["   "],
        "description": "d" * 6_000,
        "backend_terms": " ".join(f"term{i}" + "k" * 300 for i in range(60)),
        "brand": "B" * 300,
    }
    listing, _ = _build(_row(content=content))
    assert listing.title is not None and len(listing.title) == 500
    assert listing.bullets is not None and len(listing.bullets) == 10
    assert all(len(b) <= 1_000 for b in listing.bullets)
    assert listing.description is not None and len(listing.description) == 5_000
    assert listing.backend_terms is not None and len(listing.backend_terms) == 50
    assert all(len(t) <= 256 for t in listing.backend_terms)
    assert listing.brand is not None and len(listing.brand) == 200


# ---- 5: the price ----


@pytest.mark.parametrize(
    ("price", "expected"),
    [
        (None, None),
        (Decimal("499"), Decimal("499.00")),
        (Decimal("499.005"), Decimal("499.01")),
        (Decimal("-1"), None),
        (Decimal("NaN"), None),
        (Decimal("Infinity"), None),
        (Decimal("1e12"), None),
    ],
)
def test_price(price: Decimal | None, expected: Decimal | None) -> None:
    listing, _ = _build(_row(price=price))
    assert listing.price == expected


def test_no_b2c_inr_offer_gives_no_price() -> None:
    """The row's price is the normaliser's pick (T14): a B2B, USD or non-finite offer is none."""
    body = json.loads(FIXTURE.read_text())
    for offer in (
        {
            "marketplaceId": "A21TJRUUN4KGV",
            "offerType": "B2B",
            "price": {"currencyCode": "INR", "amount": "1"},
        },
        {
            "marketplaceId": "A21TJRUUN4KGV",
            "offerType": "B2C",
            "price": {"currencyCode": "USD", "amount": "1"},
        },
        {
            "marketplaceId": "A21TJRUUN4KGV",
            "offerType": "B2C",
            "price": {"currencyCode": "INR", "amount": "NaN"},
        },
    ):
        read = normalise_item(
            {**body, "offers": [offer]}, marketplace_id="A21TJRUUN4KGV", secrets=()
        )
        assert read is not None and read.price is None
        listing, _ = _build(_row(price=read.price))
        assert listing.price is None


# ---- 6: attributes through the index ----


def test_attributes_land_under_their_kuinn_key() -> None:
    listing, _ = _build(_row())
    # mapped template attributes and identity facts, under the key after `attributes.`/`facts.`
    assert listing.attributes["color"] == "Navy"
    assert listing.attributes["brand_name"] == "Test Brand"
    assert listing.attributes["package_weight"] == {"unit": "grams", "value": 250}
    # unmapped, image, content, keyword and offer attributes are absent
    keys = set(listing.attributes)
    assert "made_up_attribute" not in keys
    assert not {"main_product_image_locator", "item_name", "bullet_point", "generic_keyword"} & keys
    assert not {"mrp", "selling_price", "purchasable_offer"} & keys


def test_skipped_price_paths_match_the_adapter_base() -> None:
    assert set(PRICE_PATHS) == builder.SKIPPED_PATHS


def test_attribute_count_is_capped() -> None:
    attributes = {f"attr_{i:03d}": [{"value": i}] for i in range(300)}
    index = {name: (f"attributes.{name}",) for name in attributes}
    listing, _ = build_health_listing(
        _row(attributes=attributes), attribute_index=index, category=None
    )
    assert len(listing.attributes) == 128


def test_bad_category_is_dropped_from_the_ref() -> None:
    _, ref = _build(_row(), category="Not A Slug!")
    assert ref.category is None


# ---- 7: the output round-trips ----


def test_round_trip() -> None:
    listing, ref = _build(_row())
    assert HealthListing.model_validate_json(listing.model_dump_json()) == listing
    assert HealthListingRef.model_validate_json(ref.model_dump_json()) == ref


# ---- 8: (property) never raises ----

_text = st.text(max_size=40) | st.text(alphabet=st.characters(), min_size=0, max_size=8)
_value = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | _text,
    lambda ch: st.lists(ch, max_size=3) | st.dictionaries(st.text(max_size=8), ch, max_size=3),
    max_leaves=15,
)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    content=st.dictionaries(
        st.sampled_from(["title", "bullets", "description", "backend_terms", "brand", "x"]),
        _value,
        max_size=6,
    ),
    attributes=st.dictionaries(st.text(max_size=10), _value, max_size=6),
    index_keys=st.lists(st.text(max_size=20), max_size=6),
    product_type=st.none() | st.text(max_size=80),
    price=st.none() | st.decimals(allow_nan=True, allow_infinity=True),
    category=st.none() | st.text(max_size=70),
    listing_id=st.none() | st.just(LISTING),
)
def test_property_never_raises(
    content: dict[str, Any],
    attributes: dict[str, Any],
    index_keys: list[str],
    product_type: str | None,
    price: Decimal | None,
    category: str | None,
    listing_id: uuid.UUID | None,
) -> None:
    index = {name: tuple(index_keys) for name in attributes}
    row = _row(
        listing_id=listing_id,
        content=content,
        attributes=attributes,
        product_type=product_type,
        price=price,
    )
    listing, ref = build_health_listing(row, attribute_index=index, category=category)
    assert listing.source == ref.source


# ---- 9: the builder's imports ----


def test_builder_imports_only_schemas_stdlib_and_the_neutral_snapshot() -> None:
    import sys

    tree = ast.parse(Path(builder.__file__).read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
    allowed_app = {"app.adapters.snapshots"}
    for name in found:
        top = name.split(".")[0]
        assert (
            name in allowed_app
            or top == "mkos_schemas"
            or top in sys.stdlib_module_names
            or name == "__future__"
        ), name
