"""`health_listing_from_canonical` at the 1 MiB cap (v2-3 T2): attributes sized to land a few
bytes either side of what the content leaves, in 1-, 3-, 4-byte and escaped text, never raise and
never pass the cap. The other property test keeps attributes small, so it never reaches the edge."""

from __future__ import annotations

from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st
from mkos_schemas.health import (
    MAX_HEALTH_LISTING_BYTES,
    HealthListing,
    health_listing_from_canonical,
)
from mkos_schemas.listing import CanonicalListing, ListingContent

from .test_health_mapper import _golden

_CHARS = st.sampled_from(["a", "\x01", "\u0915", "\U0001f600", '"', "\u2028"])


def _listing(char: str, title: int, bullets: int, description: int, attrs: Any) -> CanonicalListing:
    body = ListingContent.model_construct(
        title=char * title, bullets=[char * 1_000] * bullets, description=char * description
    )
    return _golden().model_copy(update={"content": body, "attributes": attrs})


def _size(health: HealthListing) -> int:
    return len(health.model_dump_json().encode())


@settings(max_examples=60, deadline=None)
@given(
    text=_CHARS,
    fill=_CHARS,
    title=st.integers(1, 500),
    bullets=st.integers(0, 10),
    description=st.integers(0, 5_000),
    count=st.integers(1, 128),
    edge=st.integers(-12, 12),
)
def test_attributes_at_the_cap_edge_never_raise_nor_pass_it(
    text: str, fill: str, title: int, bullets: int, description: int, count: int, edge: int
) -> None:
    bare = health_listing_from_canonical(_listing(text, title, bullets, description, {}))
    room = MAX_HEALTH_LISTING_BYTES - _size(bare)
    one = _size(
        HealthListing(source="kuinn_draft", marketplace="amazon", attributes={"x": fill})
    ) - _size(HealthListing(source="kuinn_draft", marketplace="amazon", attributes={"x": ""}))
    attrs: dict[str, Any] = {
        f"k{i:03d}": fill * max(0, (room // count - 12) // one) for i in range(count)
    }
    used = _size(HealthListing(**{**dict(bare), "attributes": attrs})) - _size(bare)
    gap = room - used + edge
    if gap > 8 and count < 128:
        attrs["zzz"] = "a" * (gap - 8)  # `,"zzz":""` is 9 bytes: lands `edge - 1` from the cap
    health = health_listing_from_canonical(_listing(text, title, bullets, description, attrs))
    assert _size(health) <= MAX_HEALTH_LISTING_BYTES
    assert health.attributes  # trimmed to fit, never emptied when most of it fits
