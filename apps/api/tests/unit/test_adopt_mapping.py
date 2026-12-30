"""v2-5 W2-B T9 + T12 step 5 (AC4, AC5): the pure part of Bring into Kuinn.

`canonical_from_snapshot` turns a stored read into Kuinn's version 1 (title, bullets,
description, the backend terms as one search term, the mapped `attributes.<key>` values; no
images, no claims) and refuses, never cuts, what the contract cannot hold. `marketplace_facts`
keeps only the keys the dictionary takes from a marketplace, each with the snapshot as its
evidence. `registry.variation_role` reads a family parent or child from the raw attributes."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from app.adapters import registry
from app.adapters.amazon.mapping import reverse_index, variation_role
from app.adapters.amazon.snapshot import normalise_item
from app.adapters.snapshots import SnapshotRow
from app.core.errors import InputError
from app.services.listing_health.adopt import canonical_from_snapshot, marketplace_facts
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from mkos_schemas.codes import ErrorCode
from mkos_schemas.listing import CanonicalListing
from tests.adapters.amazon_support import template

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "snapshots" / "kurta_live.json"
SNAPSHOT = uuid.UUID("00000000-0000-4000-8000-0000000000e1")
PRODUCT = uuid.UUID("00000000-0000-4000-8000-0000000000e2")
NOW = datetime(2026, 12, 12, 6, 0, tzinfo=UTC)
INDEX = reverse_index(template().template)
CATEGORY = "ethnic_wear_kurta_sets"


def _row(**over: Any) -> SnapshotRow:
    read = normalise_item(
        json.loads(FIXTURE.read_text()), marketplace_id="A21TJRUUN4KGV", secrets=()
    )
    assert read is not None
    values: dict[str, Any] = {
        "id": SNAPSHOT,
        "listing_id": None,
        "marketplace": "amazon",
        "product_type": read.product_type,
        "content": read.content,
        "attributes": read.attributes,
        "price": read.price,
        "fetched_at": NOW,
    }
    values.update(over)
    return SnapshotRow(**values)


def _map(row: SnapshotRow) -> CanonicalListing:
    return canonical_from_snapshot(row, index=INDEX, category=CATEGORY, product_id=PRODUCT)


def _refused(row: SnapshotRow) -> str:
    with pytest.raises(InputError) as exc:
        _map(row)
    assert exc.value.code is ErrorCode.VALIDATION_FAILED
    return exc.value.field


# ---- 1: the fixture maps to a valid listing ----


def test_the_fixture_maps_to_a_valid_listing() -> None:
    listing = _map(_row())
    assert CanonicalListing.model_validate(listing.model_dump(mode="json")) == listing
    assert listing.content.title == "Navy Cotton Kurta for Women"
    assert listing.content.bullets == [
        "100% cotton, breathable for daily wear",
        "Hand block printed in Jaipur",
    ]
    assert listing.content.description == "A straight-cut navy kurta."
    assert listing.keywords.search_terms == ["kurta", "cotton", "navy"]  # split, repeat dropped
    assert listing.keywords.hidden_terms == []
    assert listing.attributes == {"color": "Navy"}
    assert (listing.category, listing.status.value, listing.version) == (CATEGORY, "published", 1)


# ---- 2: over a cap is refused, never cut ----


@pytest.mark.parametrize(
    ("field", "content"),
    [
        ("content.title", {"title": "x" * 501}),
        ("content.description", {"description": "d" * 5001}),
        ("content.bullets[1]", {"bullets": ["fine", "b" * 1001]}),
        ("content.bullets", {"bullets": [f"b{i}" for i in range(11)]}),
        ("keywords.search_terms", {"backend_terms": "k" * 257}),
    ],
)
def test_over_a_cap_is_refused_naming_the_field(field: str, content: dict[str, Any]) -> None:
    row = _row()
    assert _refused(_row(content={**row.content, **content})) == field


def test_an_attribute_over_the_cap_is_refused() -> None:
    row = _row()
    attributes = {**row.attributes, "color": [{"value": "c" * 257}]}
    assert _refused(_row(attributes=attributes)) == "attributes.color"


# ---- 3: images, offers, facts and variation paths never become listing attributes ----


def test_only_attribute_paths_are_mapped() -> None:
    listing = _map(_row())
    assert listing.images == [] and listing.claims == []
    for left_out in ("brand_name", "mrp", "selling_price", "fiber_composition", "package_weight"):
        assert left_out not in listing.attributes


def test_an_object_value_is_left_out_not_flattened() -> None:
    row = _row()
    attributes = {**row.attributes, "color": [{"value": {"nested": "x"}}]}
    assert "color" not in _map(_row(attributes=attributes)).attributes


# ---- 4/5: missing content is refused (the contract needs a title, a bullet, a description) ----


@pytest.mark.parametrize(
    ("field", "drop"),
    [
        ("content.title", "title"),
        ("content.bullets", "bullets"),
        ("content.description", "description"),
    ],
)
def test_missing_content_is_refused(field: str, drop: str) -> None:
    row = _row()
    content = {k: v for k, v in row.content.items() if k != drop}
    assert _refused(_row(content=content)) == field


def test_blank_bullets_are_dropped_and_no_terms_is_empty() -> None:
    row = _row()
    content = {**row.content, "bullets": ["  ", "kept"], "backend_terms": "   "}
    listing = _map(_row(content=content))
    assert listing.content.bullets == ["kept"] and listing.keywords.search_terms == []


# ---- 6: Devanagari and emoji kept, NUL removed ----


def test_unicode_kept_and_nul_removed() -> None:
    row = _row()
    content = {**row.content, "title": "नीला कुर्ता \U0001f60a\x00 Kurta"}
    assert _map(_row(content=content)).content.title == "नीला कुर्ता \U0001f60a Kurta"


# ---- 7 (property): a valid listing or a typed refusal, never another exception ----


_text = st.one_of(st.none(), st.text(max_size=600), st.integers(), st.lists(st.text(max_size=50)))


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    title=_text,
    bullets=st.one_of(_text, st.lists(st.one_of(st.text(max_size=1100), st.none()), max_size=12)),
    description=_text,
    terms=_text,
    color=st.one_of(_text, st.dictionaries(st.text(max_size=5), st.text(max_size=5), max_size=2)),
)
def test_any_content_maps_or_is_refused(
    title: Any, bullets: Any, description: Any, terms: Any, color: Any
) -> None:
    row = _row(
        content={
            "title": title,
            "bullets": bullets,
            "description": description,
            "backend_terms": terms,
        },
        attributes={"color": [{"value": color}]},
    )
    try:
        listing = _map(row)
    except InputError as exc:
        assert exc.code is ErrorCode.VALIDATION_FAILED
        return
    assert CanonicalListing.model_validate(listing.model_dump(mode="json")) == listing


# ---- the marketplace facts (B10) ----


def test_facts_only_for_keys_the_dictionary_takes_from_a_marketplace() -> None:
    row = _row()
    facts = marketplace_facts(row, index=INDEX, writable={"color"}, snapshot_id=SNAPSHOT, now=NOW)
    assert facts == {
        "color": {
            "value": "Navy",
            "source": "marketplace",
            "captured_via": "import",
            "evidence_ref": f"listing:{SNAPSHOT}",
            "updated_at": "2026-12-12T06:00:00.000000Z",
        }
    }


def test_no_fact_when_the_key_is_not_writable() -> None:
    """Guard-must-fail: ignore `writable` and `color` is written though the dictionary refuses a
    marketplace source for it."""
    assert (
        marketplace_facts(_row(), index=INDEX, writable=set(), snapshot_id=SNAPSHOT, now=NOW) == {}
    )


# ---- T12 step 5: the variation role ----


@pytest.mark.parametrize(
    ("attributes", "role"),
    [
        ({"parentage_level": [{"value": "parent"}]}, "parent"),
        ({"parentage_level": [{"value": "child"}]}, "child"),
        ({"child_parent_sku_relationship": [{"parent_sku": "P-1"}]}, "child"),
        ({"parentage_level": [{"value": "Child"}], "child_parent_sku_relationship": []}, "child"),
        ({}, "standalone"),
        ({"parentage_level": "parent"}, "standalone"),  # an unexpected shape reads standalone
        ({"color": [{"value": "Navy"}]}, "standalone"),
        ({"variation_theme": [{"name": "SIZE"}]}, "parent"),  # a theme alone fails closed
    ],
)
def test_variation_role(attributes: dict[str, Any], role: str) -> None:
    assert variation_role(attributes) == role
    assert registry.variation_role("amazon", attributes) == role


@pytest.mark.parametrize(
    ("levels", "relation", "role"),
    [
        (["parent"], [{"child_relationship_type": "variation"}], "parent"),
        (["parent"], [{"child_relationship_type": "variation", "parent_sku": "P-1"}], "child"),
        (["child"], [{"child_relationship_type": "variation"}], "child"),
        ([], [{"child_relationship_type": "variation"}], "child"),  # no level: fails closed
        (["parent"], "parent", "child"),  # an unexpected shape too
    ],
)
def test_variation_role_of_our_own_parent(levels: list[str], relation: Any, role: str) -> None:
    """A parent carries the relation field with no parent SKU, and both readers agree on it."""
    from app.adapters.amazon.adapter import _is_child

    attributes = {
        "parentage_level": [{"value": one} for one in levels],
        "child_parent_sku_relationship": relation,
    }
    assert variation_role(attributes) == role
    assert _is_child(attributes) is (role == "child")


def test_the_fixture_is_standalone_and_flipkart_has_no_family_reads() -> None:
    assert registry.variation_role("amazon", _row().attributes) == "standalone"
    assert registry.variation_role("flipkart", {"parentage_level": [{"value": "parent"}]}) == (
        "standalone"
    )


@pytest.mark.parametrize(
    ("extra", "role"),
    [
        (
            {
                "parentage_level": [{"value": "child", "marketplace_id": "A21TJRUUN4KGV"}],
                "child_parent_sku_relationship": [
                    {"child_relationship_type": "variation", "parent_sku": "KURTA-NAVY"}
                ],
                "variation_theme": [{"name": "SIZE"}],
            },
            "child",
        ),
        (
            {
                "parentage_level": [{"value": "parent", "marketplace_id": "A21TJRUUN4KGV"}],
                "variation_theme": [{"name": "SIZE"}],
            },
            "parent",
        ),
        ({}, "standalone"),
    ],
    ids=["child", "parent", "standalone"],
)
def test_the_role_survives_the_snapshot_normaliser(extra: dict[str, Any], role: str) -> None:
    """The refusal reads the stored `attributes`, so a family read must keep its family keys
    through `normalise_item` (else a child would read standalone and be adopted)."""
    body = json.loads(FIXTURE.read_text())
    body["attributes"] = {**body["attributes"], **extra}
    read = normalise_item(body, marketplace_id="A21TJRUUN4KGV", secrets=())
    assert read is not None
    assert registry.variation_role("amazon", read.attributes) == role


# ---- 8: the draft scan of the mapped listing reads what the snapshot scan reads ----


def test_the_draft_input_equals_the_snapshot_input_on_the_fixture() -> None:
    """AC4 "same fixture": the engine input the draft scan builds from the mapped version holds
    the same title, bullets, description, backend terms and mapped attribute as the snapshot
    scan's input from the read, so the deterministic content checks judge the same text."""
    from app.services.listing_health.builder import build_draft_health_listing, build_health_listing

    row = _row()
    listing = _map(row)
    snap, _ = build_health_listing(row, attribute_index=INDEX, category=CATEGORY)
    draft, _ = build_draft_health_listing(
        listing, listing_id=uuid.uuid4(), listing_version_id=uuid.uuid4(), category=CATEGORY
    )
    for field in ("title", "bullets", "description", "backend_terms"):
        assert getattr(draft, field) == getattr(snap, field), field
    assert draft.attributes["color"] == snap.attributes["color"]
    assert listing.keywords.search_terms == ["kurta", "cotton", "navy"]


@pytest.mark.parametrize(
    ("terms", "refused"),
    [("a " * 50, False), (" ".join(f"t{i}" for i in range(51)), True), ("k" * 257, True)],
    ids=["fifty", "fifty_one", "term_over_cap"],
)
def test_backend_terms_over_a_cap_are_refused(terms: str, refused: bool) -> None:
    row = _row()
    mapped = _row(content={**row.content, "backend_terms": terms})
    if refused:
        assert _refused(mapped) == "keywords.search_terms"
    else:
        assert _map(mapped).keywords.search_terms == ["a"]  # a repeat is dropped


# ---- the adopter and maker-checker ----


def test_the_adopter_is_a_maker_of_a_fix_built_on_the_import_root() -> None:
    """The import root is not a chain root, so a partial fix on it carries the adopter as a
    contributor (a second member approves); a whole regenerate starts its own chain."""
    from app.services.maker_checker import VersionLink, contributor_chain

    adopter, fixer = uuid.uuid4(), uuid.uuid4()
    root, fix, whole = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    versions = {
        root: VersionLink(root, "import", None, None, adopter, None),
        fix: VersionLink(fix, "regeneration", root, ["content.title"], fixer, None),
        whole: VersionLink(whole, "regeneration", root, None, fixer, None),
    }
    assert contributor_chain(fix, versions) == {adopter, fixer}
    assert contributor_chain(whole, versions) == {fixer}
