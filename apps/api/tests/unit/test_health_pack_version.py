"""W3C-14: the scan builders set `HealthListing.category_pack_version` from the shipped category
pack index (`category_pack_index.pack_version`).

Zero released packs (today) gives None and a listing byte for byte as before; a released pack of
the listing's category is recorded on the snapshot and the draft listing, a draft pack never.
The input legs are in `test_health_scan_inputs.py` and `test_health_draft_scan_inputs.py`; the
DB legs in `test_v11_scan_write_path_db.py` (scan) and `test_health_fix_api.py` (fix re-score)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from app.adapters.amazon.mapping import reverse_index
from app.adapters.amazon.snapshot import normalise_item
from app.adapters.snapshots import SnapshotRow
from app.services import category_pack_index as cpi
from app.services.category_packs import PackRef, build_index
from app.services.listing_health.builder import build_draft_health_listing, build_health_listing
from mkos_schemas.health import HealthListing
from mkos_schemas.listing import CanonicalListing, ListingContent, ListingKeywords
from tests.adapters.amazon_support import template
from tests.unit import test_health_digest_pin as pin

EARLIER = datetime(2026, 1, 1, tzinfo=UTC)


def released(monkeypatch: pytest.MonkeyPatch, category: str, version: int = 3) -> None:
    """A fixture index: `version` of `category` released, the next one a draft."""
    index = build_index(
        [
            PackRef(category=category, version=version, status="released", effective_from=EARLIER),
            PackRef(category=category, version=version + 1, status="draft", effective_from=EARLIER),
        ]
    )
    monkeypatch.setattr(cpi, "pack_index", lambda: index)


def snapshot(version: int | None = None, **kwargs: Any) -> HealthListing:
    read = normalise_item(
        json.loads(pin.SNAPSHOT_FIXTURE.read_text(encoding="utf-8")),
        marketplace_id="A21TJRUUN4KGV",
        secrets=(),
    )
    assert read is not None
    row = SnapshotRow(
        id=pin.SNAPSHOT,
        listing_id=pin.LISTING,
        marketplace="amazon",
        product_type=read.product_type,
        content=read.content,
        attributes=read.attributes,
        price=read.price,
        fetched_at=pin.FETCHED,
    )
    if version is not None:
        kwargs["pack_version"] = version
    listing, _ref = build_health_listing(
        row, attribute_index=reverse_index(template().template), category=pin.CATEGORY, **kwargs
    )
    return listing


def draft(version: int | None = None, **kwargs: Any) -> HealthListing:
    canonical = CanonicalListing(
        listing_id=pin.LISTING,
        product_id=pin.PRODUCT,
        marketplace="amazon",
        category=pin.CATEGORY,
        content=ListingContent(
            title="Navy Cotton Kurta for Women",
            bullets=["100% cotton, breathable for daily wear", "Hand block printed in Jaipur"],
            description="A straight-cut navy kurta.",
        ),
        keywords=ListingKeywords(search_terms=["kurta cotton navy"]),
        attributes={"color": "Navy"},
    )
    if version is not None:
        kwargs["pack_version"] = version
    listing, _ref = build_draft_health_listing(
        canonical,
        listing_id=pin.LISTING,
        listing_version_id=pin.VERSION,
        category=pin.CATEGORY,
        **kwargs,
    )
    return listing


@pytest.mark.parametrize("build", [snapshot, draft])
def test_no_pack_version_is_the_listing_as_before(build: Any) -> None:
    listing = build()
    assert listing.category_pack_version is None
    assert build(pack_version=None) == listing
    assert listing == (pin._snapshot(pin.LISTING) if build is snapshot else pin._draft())[0]


@pytest.mark.parametrize("build", [snapshot, draft])
def test_the_builders_record_the_given_pack_version(build: Any) -> None:
    listing = build(3)
    assert listing.category_pack_version == 3
    exclude = {"category_pack_version"}
    assert listing.model_dump(exclude=exclude) == build().model_dump(exclude=exclude)


@pytest.mark.parametrize("build", [snapshot, draft])
def test_guard_must_fail_a_bad_pack_version_is_refused(build: Any) -> None:
    with pytest.raises(ValueError, match="greater than or equal to 1"):
        build(0)


def test_zero_released_packs_give_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cpi, "pack_index", lambda: build_index([]))
    assert cpi.pack_version(pin.CATEGORY, datetime.now(UTC)) is None


def test_the_shipped_helper_reads_the_released_pack_only(monkeypatch: pytest.MonkeyPatch) -> None:
    released(monkeypatch, pin.CATEGORY)
    now = datetime.now(UTC)
    assert cpi.pack_version(pin.CATEGORY, now) == 3  # the draft v4 is never picked
    assert cpi.pack_version("tshirts", now) is None
    assert cpi.pack_version(None, now) is None
    assert cpi.pack_version(pin.CATEGORY, datetime(2025, 12, 31, tzinfo=UTC)) is None
