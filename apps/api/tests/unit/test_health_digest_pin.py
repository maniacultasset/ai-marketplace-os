"""W3C-15 (Q17): the scan input digest of a listing with no category pack version stays byte for
byte what it was before the pack version was wired in, so a deploy never turns a stored scan
into a paid re-scan (Week 2 reuse). The digests below were read on f6d9332f, before W3C-14 changed
any builder, and are pinned as literals: never regenerate them.

The pack version is part of the digest (it is a `HealthListing` field), so a released pack moves
the digest of the listings it scores, and only those. The stored product type definition's
digest is not part of it (Q17: Ashish's call, proposed no)."""

from __future__ import annotations

import copy
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from app.adapters.amazon.mapping import reverse_index
from app.adapters.amazon.snapshot import normalise_item
from app.adapters.snapshots import SnapshotRow
from app.services.listing_health.builder import build_draft_health_listing, build_health_listing
from app.services.listing_health.store import input_digest
from mkos_schemas.health import EvaluateRequest, HealthListing, HealthListingRef
from mkos_schemas.listing import CanonicalListing, ListingContent, ListingKeywords
from tests.adapters.amazon_support import template

TESTS = Path(__file__).resolve().parents[1]
REQUEST_FIXTURE = TESTS.parents[2] / "packages/schemas/fixtures/EvaluateRequest.json"
SNAPSHOT_FIXTURE = TESTS / "fixtures" / "snapshots" / "kurta_live.json"
BASE: dict[str, Any] = json.loads(REQUEST_FIXTURE.read_text(encoding="utf-8"))
CATEGORY = "ethnic_wear_kurta_sets"
LISTING = uuid.UUID("00000000-0000-4000-8000-0000000000f1")
VERSION = uuid.UUID("00000000-0000-4000-8000-0000000000f2")
PRODUCT = uuid.UUID("00000000-0000-4000-8000-0000000000f3")
SNAPSHOT = uuid.UUID("00000000-0000-4000-8000-0000000000f4")
FETCHED = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)

# read on f6d9332f; literals, never regenerated
PINNED = {
    "golden": "c15315b2b48fa3f8143c1e5498217bcc9663918dc2938a2f5a3bf8bb70b26023",
    "snapshot_live": "991c2f31190f521e08aa90da009f9d988652463dbbcfc16011ec3e11c88c27a0",
    "snapshot_imported": "c683b4bbb468fc20d35fc147977b78be67170a72cb76f8d2eaa4b8fc608822e7",
    "draft": "7c7141e381a313e5ff26690b9996116d197a8b6b51e5766eedf3d26932a63611",
}


def _request(listing: HealthListing | None = None, ref: HealthListingRef | None = None) -> Any:
    data: dict[str, Any] = copy.deepcopy(BASE)
    if listing is not None and ref is not None:
        data["listing"] = listing.model_dump(mode="json")
        data["ref"] = ref.model_dump(mode="json")
    return EvaluateRequest.model_validate(data)


def _snapshot(listing_id: uuid.UUID | None) -> tuple[HealthListing, HealthListingRef]:
    read = normalise_item(
        json.loads(SNAPSHOT_FIXTURE.read_text(encoding="utf-8")),
        marketplace_id="A21TJRUUN4KGV",
        secrets=(),
    )
    assert read is not None
    row = SnapshotRow(
        id=SNAPSHOT,
        listing_id=listing_id,
        marketplace="amazon",
        product_type=read.product_type,
        content=read.content,
        attributes=read.attributes,
        price=read.price,
        fetched_at=FETCHED,
    )
    index = reverse_index(template().template)
    return build_health_listing(row, attribute_index=index, category=CATEGORY)


def _draft() -> tuple[HealthListing, HealthListingRef]:
    canonical = CanonicalListing(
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
    return build_draft_health_listing(
        canonical, listing_id=LISTING, listing_version_id=VERSION, category=CATEGORY
    )


def _requests() -> dict[str, Any]:
    return {
        "golden": _request(),
        "snapshot_live": _request(*_snapshot(LISTING)),
        "snapshot_imported": _request(*_snapshot(None)),
        "draft": _request(*_draft()),
    }


@pytest.mark.parametrize("name", sorted(PINNED))
def test_a_listing_with_no_pack_version_keeps_its_digest(name: str) -> None:
    request = _requests()[name]
    assert request.listing.category_pack_version is None
    assert input_digest(request).hex() == PINNED[name]


@pytest.mark.parametrize("version", ["3.0.0", "3.1.0", "4.0.0"])
@pytest.mark.parametrize("name", sorted(PINNED))
def test_the_contract_version_never_moves_the_digest(name: str, version: str) -> None:
    """A release that only opens a new contract version asks no seller for a new paid scan: a
    stored scan stays the base of a fix, of an undo and of the free reuse."""
    request = _requests()[name].model_copy(update={"schema_version": version})
    assert request.schema_version == version
    assert input_digest(request).hex() == PINNED[name]


@pytest.mark.parametrize("name", sorted(PINNED))
def test_the_pack_version_moves_the_digest(name: str) -> None:
    request = _requests()[name]
    digests = {
        input_digest(
            request.model_copy(
                update={"listing": request.listing.model_copy(update={"category_pack_version": v})}
            )
        )
        for v in (None, 1, 2)
    }
    assert len(digests) == 3
