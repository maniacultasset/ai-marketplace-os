"""`health_listing_from_canonical`: a Kuinn draft as the health engine's input (v2-3 T2)."""

from __future__ import annotations

import json
import string
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st
from mkos_schemas.health import (
    MAX_HEALTH_ATTRIBUTES,
    MAX_HEALTH_LISTING_BYTES,
    HealthListing,
    health_listing_from_canonical,
)
from mkos_schemas.listing import CanonicalListing, ListingContent, ListingKeywords

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _golden() -> CanonicalListing:
    return CanonicalListing.model_validate_json((FIXTURES / "CanonicalListing.json").read_text())


def _constructed(**content: Any) -> CanonicalListing:
    """A listing past the canonical caps: only `model_construct` can hold one."""
    golden = _golden()
    body = ListingContent.model_construct(
        title=content.get("title", golden.content.title),
        bullets=content.get("bullets", golden.content.bullets),
        description=content.get("description", golden.content.description),
    )
    update: dict[str, Any] = {"content": body}
    for key in ("attributes", "keywords"):
        if key in content:
            update[key] = content[key]
    return golden.model_copy(update=update)


def test_golden_listing_maps_and_validates() -> None:
    golden = _golden()
    health = health_listing_from_canonical(golden)
    assert health.source == "kuinn_draft"
    assert health.title == golden.content.title
    assert health.bullets == golden.content.bullets
    assert health.description == golden.content.description
    assert health.attributes == golden.attributes
    # the one joined keyword value the adapters send, read back word by word (as a snapshot is)
    assert health.backend_terms == [
        "organic",
        "cotton",
        "kurta",
        "ethnic",
        "wear",
        "women",
        "block",
        "print",
        "suit",
        "set",
        "indigo",
        "artisan",
    ]
    # the canonical listing carries no brand, product type or price field
    assert health.brand is None and health.product_type is None and health.price is None
    assert HealthListing.model_validate_json(health.model_dump_json()) == health


def test_empty_optional_content_is_none() -> None:
    listing = _constructed(
        title="   ",
        bullets=["", "  "],
        description="\n",
        attributes={},
        keywords=ListingKeywords(),
    )
    health = health_listing_from_canonical(listing)
    assert health.title is None
    assert health.bullets is None
    assert health.description is None
    assert health.backend_terms is None
    assert health.attributes == {}


def test_over_long_content_is_cut_never_raises() -> None:
    listing = _constructed(
        title="T" * 600,
        bullets=[f"bullet {i} " + "b" * 1_200 for i in range(12)],
        description="d" * 6_000,
    )
    health = health_listing_from_canonical(listing)
    assert health.title == "T" * 500
    assert health.bullets is not None and len(health.bullets) == 10
    assert all(len(b) == 1_000 for b in health.bullets)
    assert health.description == "d" * 5_000


def test_devanagari_round_trips() -> None:
    text = "सूती कुर्ता सेट"
    listing = _constructed(title=text, bullets=[text], description=text)
    health = health_listing_from_canonical(listing)
    again = HealthListing.model_validate_json(health.model_dump_json())
    assert again.title == text and again.bullets == [text] and again.description == text


def test_attributes_price_keys_and_bad_values_left_out() -> None:
    listing = _constructed(
        attributes={
            "color": "navy",
            "mrp": "999",
            "selling_price": 799,
            "ratio": float("nan"),
            "sizes": ["S", "M"],
            "Bad-Key": "x",
        }
    )
    health = health_listing_from_canonical(listing)
    assert health.attributes == {"color": "navy", "sizes": ["S", "M"]}


def test_attribute_count_and_size_are_capped() -> None:
    many = {f"k{i:03d}": "v" for i in range(MAX_HEALTH_ATTRIBUTES + 20)}
    assert len(health_listing_from_canonical(_constructed(attributes=many)).attributes) == (
        MAX_HEALTH_ATTRIBUTES
    )
    # `list[str]` attribute values carry no length cap in a constructed listing
    huge = {f"k{i}": ["x" * 4_000] * 100 for i in range(4)}
    health = health_listing_from_canonical(_constructed(attributes=huge))
    assert len(health.model_dump_json().encode()) <= MAX_HEALTH_LISTING_BYTES
    assert 0 < len(health.attributes) < 4


def _at_the_caps(char: str, attributes: dict[str, Any]) -> CanonicalListing:
    """A listing valid within every canonical cap, its content made of `char`."""
    body = _golden().model_dump(mode="json")
    body["content"] = {
        "title": char * 500,
        "bullets": [char * 1_000] * 10,
        "description": char * 5_000,
    }
    body["keywords"] = {
        "search_terms": [char * 250 + str(i) for i in range(50)],
        "hidden_terms": [],
    }
    body["attributes"] = attributes
    return CanonicalListing.model_validate(body)


def _fits(health: HealthListing) -> int:
    size = len(health.model_dump_json().encode())
    assert size <= MAX_HEALTH_LISTING_BYTES
    return size


def test_valid_listing_of_4_byte_text_at_the_caps_maps_without_raising() -> None:
    # the content alone is ~113 KiB as UTF-8; list attributes have no item cap
    listing = _at_the_caps("\U0001f600", {f"k{i:03d}": ["a" * 256] * 30 for i in range(128)})
    health = health_listing_from_canonical(listing)
    assert 0 < len(health.attributes) < 128
    assert _fits(health) > MAX_HEALTH_LISTING_BYTES - 16 * 1024  # trimmed, not emptied


def test_valid_devanagari_listing_at_the_caps_maps_without_raising() -> None:
    listing = _at_the_caps("\u0915", {f"k{i:03d}": ["\u0916" * 256] * 30 for i in range(128)})
    health = health_listing_from_canonical(listing)
    assert 0 < len(health.attributes) < 128
    _fits(health)


def test_constructed_4_byte_content_past_the_caps_maps_without_raising() -> None:
    emoji = "\U0001f600"
    keywords = ListingKeywords.model_construct(
        search_terms=[f"{i:02d}" + emoji * 256 for i in range(60)], hidden_terms=[]
    )
    listing = _constructed(
        title=emoji * 600,
        bullets=[emoji * 1_200] * 12,
        description=emoji * 6_000,
        keywords=keywords,
        attributes={f"k{i:03d}": "a" * 7_660 for i in range(128)},
    )
    _fits(health_listing_from_canonical(listing))


def test_escaped_text_and_floats_land_just_under_the_cap() -> None:
    # control characters dump as \\uXXXX (6 bytes each) and floats in pydantic's own form:
    # the budget is measured the way the size cap measures it, so the listing lands just under
    ctrl = "\x01" * 1_000
    listing = _constructed(
        title=ctrl,
        bullets=[ctrl] * 10,
        description=ctrl * 5,
        attributes={
            **{f"f{i:03d}": 1e-05 for i in range(40)},
            **{f"s{i:03d}": ["\x02" * 256] * 60 for i in range(88)},
        },
    )
    health = health_listing_from_canonical(listing)
    assert MAX_HEALTH_LISTING_BYTES - _fits(health) < 100 * 1024


def test_repeated_keyword_terms_dropped_and_capped() -> None:
    keywords = ListingKeywords.model_construct(
        search_terms=["x" * 300, "Kurta kurta", "KURTA set"] + [f"w{i}" for i in range(60)],
        hidden_terms=[],
    )
    health = health_listing_from_canonical(_constructed(keywords=keywords))
    assert health.backend_terms is not None
    assert health.backend_terms[:3] == ["x" * 256, "Kurta", "set"]
    assert len(health.backend_terms) == 50
    assert all(len(t) <= 256 for t in health.backend_terms)


_TEXT = st.text(
    alphabet=st.characters(exclude_categories=["Cs"]) | st.sampled_from(string.whitespace),
    max_size=1_200,
)
_VALUE = st.one_of(
    st.text(max_size=300),
    st.integers(),
    st.floats(allow_nan=True, allow_infinity=True),
    st.booleans(),
    st.lists(st.text(max_size=300), max_size=5),
    st.none(),
    st.dictionaries(st.text(max_size=5), st.integers(), max_size=2),
)


@settings(max_examples=150, deadline=None)
@given(
    title=_TEXT,
    bullets=st.lists(_TEXT, max_size=14),
    description=_TEXT,
    attributes=st.dictionaries(st.text(max_size=70), _VALUE, max_size=20),
    terms=st.lists(st.text(max_size=300), max_size=60),
)
def test_property_any_listing_maps_without_raising(
    title: str, bullets: list[str], description: str, attributes: dict[str, Any], terms: list[str]
) -> None:
    keywords = ListingKeywords.model_construct(search_terms=terms, hidden_terms=[])
    listing = _constructed(
        title=title,
        bullets=bullets,
        description=description,
        attributes=attributes,
        keywords=keywords,
    )
    health = health_listing_from_canonical(listing)
    assert health.source == "kuinn_draft"
    assert HealthListing.model_validate_json(health.model_dump_json()) == health
    json.loads(health.model_dump_json())
