"""Design V2-W2-0047 2.2 (Q5): the digest rule is frozen by fixed hex literals.

`listing_snapshots.content_digest` and `field_digests` carry no rule marker, so a change to
`canonical_json` or the digest basis would make every stored SKU look "changed" to the monitor.
Until a second rule exists (with its own `digest_version` column, NULL meaning rule 1), any change
to rule 1 must fail here. The literals are fixed, never recomputed: this fixture has a decomposed
accent (NFC), strings with spaces to trim, and nested keys out of order. If this test fails, do
not update the literals: add the rule-2 column and version the compare instead."""

from __future__ import annotations

import hashlib
import unicodedata
from decimal import Decimal

from app.adapters.snapshots import SnapshotRead, canonical_json, field_digests
from app.services.listing_snapshots import content_digest

TITLE = "  Cafe\u0301 Kurta  "  # a decomposed accent: NFC must compose it
BULLET = "\u00c9cru hem"  # already composed
MARK = "x\u0301"  # "x" + U+0301 has no precomposed form: NFC keeps it
CONTENT = {
    "title": TITLE,
    "bullets": ["Soft cotton ", BULLET],
    "description": "A navy kurta.",
    "brand": "Kuinn",
    "product_type": "KURTA",
}
ATTRIBUTES = {
    "color": [{"value": " navy ", "language_tag": "en_IN"}],
    "size": [{"value": "M", "nested": {"b": 1, "a": MARK}}],
}

CONTENT_DIGEST = "b62c1c42226536148c579b7b83584a5eb024fa44c9ef37d21204338d13a02c17"
FIELD_DIGESTS = {
    "brand": "6444cae2c360b23ee63dbbd3f5baa5a26862f37db70e023ecfccee28c1e1f349",
    "description": "af6fced2242faf434a0936bd9ad4a26da5ee42c99d4d694a66333341ecd24339",
    "product_type": "716dc478b02524cd57d97f23e8da0cfd61d445f1c35e07b91296485ba3d98844",
    "title": "414aee780076cfca2d27cf1478a0a1d0c0c3692a1ec4fbcb3db50ce75e3794f5",
    "bullets[0]": "a7fa8b6ae72aac9d5931261bae5686a37f0c0e56cc27c84107db591d1871cff0",
    "bullets[1]": "631027c798a6ff61de79a84e9de6baa9af12c084f18f710a85d52e35eb8cfa3d",
    "attributes.color": "8340d8361308a7482e803db14f4974f02527be1232a9f0e5e744fc09e1a0a514",
    "attributes.size": "8c9323944b5f9684b3bb9e873f040c1bbc856c362c644337771dcc01d9287b50",
    "price": "50b82466fb29c07902b1c4078f91434fbf5e79c3923faa6fb79e980b8d647b3d",
    "status": "315816561a85f414f2a163dc7b1dc2edb6bb5e23748bcd313b68c9d7a91f36e3",
}


def _snapshot() -> SnapshotRead:
    return SnapshotRead(
        seller_sku="SKU-1",
        asin="B0TEST0001",
        product_type="KURTA",
        statuses=("DISCOVERABLE", "BUYABLE"),
        suppressed=False,
        suppressed_signal=None,
        attributes=ATTRIBUTES,
        issues=[],
        offers=[],
        price=Decimal("499.00"),
        content=CONTENT,
        digest_basis={"content": CONTENT, "attributes": ATTRIBUTES},
    )


def test_the_fixture_keeps_its_decomposed_text() -> None:
    """Precondition: the fixture's accents are decomposed (escapes in the source, so an editor or
    formatter that NFC-normalises the file cannot turn them precomposed and drop the NFC case)."""
    assert not unicodedata.is_normalized("NFC", TITLE)
    assert unicodedata.normalize("NFC", MARK) == MARK
    assert unicodedata.is_normalized("NFC", BULLET)


def test_content_digest_is_rule_1() -> None:
    assert content_digest(_snapshot()).hex() == CONTENT_DIGEST


def test_field_digests_are_rule_1() -> None:
    assert field_digests(_snapshot()) == FIELD_DIGESTS


def test_rule_1_canonical_text_by_hand() -> None:
    """Two paths spelled out: NFC, trimmed, compact, sorted keys, non-ASCII kept."""
    assert canonical_json(CONTENT["title"]) == '"Caf\u00e9 Kurta"'
    assert canonical_json(ATTRIBUTES["size"]) == '[{"nested":{"a":"x\u0301","b":1},"value":"M"}]'
    title = hashlib.sha256('"Caf\u00e9 Kurta"'.encode()).hexdigest()
    assert FIELD_DIGESTS["title"] == title
