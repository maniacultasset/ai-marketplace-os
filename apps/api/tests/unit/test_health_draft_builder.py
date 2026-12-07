"""v2-3 T6 (AC1): the draft half of the `HealthListing` builder. A stored Kuinn version maps
through the contract's `health_listing_from_canonical`, with a `kuinn_draft` ref naming the
listing and the version; its attribute keys are the snapshot builder's `attributes.<key>` keys."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from app.adapters.amazon.mapping import reverse_index
from app.adapters.amazon.snapshot import normalise_item
from app.adapters.snapshots import SnapshotRow
from app.services.listing_health.builder import build_draft_health_listing, build_health_listing
from mkos_schemas.health import HealthListing, HealthListingRef, health_listing_from_canonical
from mkos_schemas.listing import CanonicalListing, ListingContent, ListingKeywords
from tests.adapters.amazon_support import template

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "snapshots" / "kurta_live.json"
LISTING = uuid.UUID("00000000-0000-4000-8000-0000000000e1")
VERSION = uuid.UUID("00000000-0000-4000-8000-0000000000e2")
PRODUCT = uuid.UUID("00000000-0000-4000-8000-0000000000e3")
CATEGORY = "ethnic_wear_kurta_sets"


def _draft() -> CanonicalListing:
    """The Kuinn version the fixture snapshot was published from (same text, same `color`)."""
    return CanonicalListing(
        listing_id=LISTING,
        product_id=PRODUCT,
        marketplace="amazon",
        category=CATEGORY,
        content=ListingContent(
            title="Navy Cotton Kurta for Women",
            bullets=["100% cotton, breathable for daily wear", "Hand block printed in Jaipur"],
            description="A straight-cut navy kurta.",
        ),
        keywords=ListingKeywords(search_terms=["kurta cotton navy"]),
        attributes={"color": "Navy"},
    )


def _build(category: str | None = CATEGORY) -> tuple[HealthListing, HealthListingRef]:
    return build_draft_health_listing(
        _draft(), listing_id=LISTING, listing_version_id=VERSION, category=category
    )


def test_ref_carries_both_ids_marketplace_and_category() -> None:
    listing, ref = _build()
    assert listing.source == "kuinn_draft" and ref.source == "kuinn_draft"
    assert ref.listing_id == LISTING and ref.listing_version_id == VERSION
    assert ref.snapshot_id is None and ref.fetched_at is None
    assert ref.marketplace == "amazon" and ref.category == CATEGORY


def test_bad_category_is_dropped_from_the_ref() -> None:
    assert _build("Not A Slug")[1].category is None
    assert _build(None)[1].category is None


def test_draft_and_snapshot_share_attribute_keys_and_content() -> None:
    read = normalise_item(
        json.loads(FIXTURE.read_text()), marketplace_id="A21TJRUUN4KGV", secrets=()
    )
    assert read is not None
    index = reverse_index(template().template)
    row = SnapshotRow(
        id=uuid.uuid4(),
        listing_id=LISTING,
        marketplace="amazon",
        product_type=read.product_type,
        content=read.content,
        attributes=read.attributes,
        price=read.price,
        fetched_at=datetime(2026, 12, 7, tzinfo=UTC),
    )
    snapshot, _ = build_health_listing(row, attribute_index=index, category=CATEGORY)
    draft, _ = _build()
    # the template keys (`attributes.<key>` paths) match; facts are not in a draft
    template_keys = {
        path.split(".", 1)[1]
        for name in read.attributes
        for path in index.get(name, ())
        if path.startswith("attributes.")
    }
    assert set(draft.attributes) == template_keys == {"color"}
    assert draft.attributes["color"] == snapshot.attributes["color"]
    assert set(draft.attributes) <= set(snapshot.attributes)
    for field in ("title", "bullets", "description", "backend_terms"):
        assert getattr(draft, field) == getattr(snapshot, field), field


def test_wrapper_output_equals_the_contract_mapper() -> None:
    assert _build()[0] == health_listing_from_canonical(_draft())
