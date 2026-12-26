"""The `HealthListing` builder from a stored snapshot (v2-1 T29; AC11; B2, B6, D17).

Pure: it imports only `mkos_schemas`, the stdlib and the neutral `app.adapters.snapshots`
(`.importlinter` `listing-health-pure`; an AST test checks the imports). It never raises on any
row: every value is cut to the v2-0 caps or left out.

- `source`: `live_snapshot` when the row names a Kuinn listing, else `imported`; the ref carries
  the snapshot id, the listing id (None for imported), the marketplace, the category (a slug, or
  None) and `fetched_at`.
- Content from the template-free `content` (B2): title (500), bullets (10 x 1,000, blanks
  dropped), description (5,000), brand (200); `backend_terms` is the one stored keyword string
  split on whitespace (Kuinn sends its terms joined by one space), repeats dropped, 50 x 256.
- `attributes`: each raw marketplace attribute the `attribute_index` maps to a `facts.<key>` or
  `attributes.<key>` path lands under `<key>` (the contract's `AttrKey` has no dots), with its
  first entry's value (the whole entry, without the marketplace and language tags, when it is
  more than a `value`). Image, `content.*`, `keywords.*`, `variants` and price paths are left
  out, and so is an unmapped name. At most 128, and the whole listing under 1 MiB.
- `price`: the row's price (the marketplace normaliser's pick) at 2 dp, or None.
- `category_pack_version` (W3C-14): the `pack_version` the caller resolved for the listing's
  category (`category_pack_index.pack_version`), or None. With no released pack it is None and
  the listing is byte for byte what it was before packs, so its scan digest is too (W3C-15).

`build_draft_health_listing` (v2-3 T6; AC1) is the draft half: a stored Kuinn version through
the contract's `health_listing_from_canonical`, with a `kuinn_draft` ref naming the listing and
the version. Its `attributes` use the same keys as a snapshot's `attributes.<key>` paths; a
draft carries no seller facts, so the `facts.<key>` ones (brand, fibre, package) are absent. It
takes `pack_version` the same way.
"""

from __future__ import annotations

import json
import math
import re
import uuid
from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Final

from mkos_schemas.enums import Marketplace
from mkos_schemas.health import (
    MAX_HEALTH_ATTRIBUTES,
    MAX_HEALTH_LISTING_BYTES,
    HealthListing,
    HealthListingRef,
    health_listing_from_canonical,
)
from mkos_schemas.listing import CanonicalListing

from app.adapters.snapshots import SnapshotRow

__all__ = [
    "KEY_RE",
    "SKIPPED_PATHS",
    "build_draft_health_listing",
    "build_health_listing",
    "first_value",
    "json_value",
]

MAX_TITLE: Final = 500
MAX_BULLET: Final = 1_000
MAX_BULLETS: Final = 10
MAX_DESCRIPTION: Final = 5_000
MAX_TERM: Final = 256
MAX_TERMS: Final = 50
MAX_BRAND: Final = 200
MAX_PRODUCT_TYPE: Final = 64
PATH_ROOTS: Final = ("facts.", "attributes.")
# the price paths (`app.adapters.base.PRICE_PATHS`, pinned by a test): the price has its own field
SKIPPED_PATHS: Final = frozenset({"facts.mrp", "facts.selling_price"})
ENTRY_TAGS: Final = frozenset({"marketplace_id", "language_tag"})
KEY_RE: Final = re.compile(r"[a-z0-9_]{1,64}", re.ASCII)
SLUG_RE: Final = re.compile(r"[a-z0-9_]{2,64}", re.ASCII)
PRICE_MAX: Final = Decimal("9999999999.99")  # 12 digits, 2 of them decimals
CENT: Final = Decimal("0.01")
# room for every other field under the 1 MiB contract cap (content is at most ~25 KiB)
ATTRIBUTES_BUDGET: Final = MAX_HEALTH_LISTING_BYTES - 64 * 1024


def build_health_listing(
    snapshot_row: SnapshotRow,
    *,
    attribute_index: Mapping[str, tuple[str, ...]],
    category: str | None,
    pack_version: int | None = None,
) -> tuple[HealthListing, HealthListingRef]:
    """The engine input and its ref for one stored snapshot (module docstring)."""
    row = snapshot_row
    content = row.content if isinstance(row.content, Mapping) else {}
    source = "live_snapshot" if row.listing_id is not None else "imported"
    listing = HealthListing(
        source=source,
        marketplace=Marketplace(row.marketplace),
        category_pack_version=pack_version,
        title=_text(content.get("title"), MAX_TITLE),
        bullets=_bullets(content.get("bullets")),
        description=_text(content.get("description"), MAX_DESCRIPTION),
        backend_terms=_terms(content.get("backend_terms")),
        attributes=_attributes(row.attributes, attribute_index),
        product_type=_text(row.product_type, MAX_PRODUCT_TYPE),
        brand=_text(content.get("brand"), MAX_BRAND),
        price=_price(row.price),
    )
    ref = HealthListingRef(
        source=source,
        snapshot_id=row.id,
        listing_id=row.listing_id,
        marketplace=Marketplace(row.marketplace),
        category=category if isinstance(category, str) and SLUG_RE.fullmatch(category) else None,
        fetched_at=row.fetched_at,
    )
    return listing, ref


def build_draft_health_listing(
    version_content: CanonicalListing,
    *,
    listing_id: uuid.UUID,
    listing_version_id: uuid.UUID,
    category: str | None,
    pack_version: int | None = None,
) -> tuple[HealthListing, HealthListingRef]:
    """The engine input and its ref for one stored Kuinn version (module docstring)."""
    ref = HealthListingRef(
        source="kuinn_draft",
        listing_id=listing_id,
        listing_version_id=listing_version_id,
        marketplace=Marketplace(version_content.marketplace),
        category=category if isinstance(category, str) and SLUG_RE.fullmatch(category) else None,
    )
    listing = health_listing_from_canonical(version_content)
    if pack_version is not None:
        listing = HealthListing.model_validate(
            {**listing.model_dump(), "category_pack_version": pack_version}
        )
    return listing, ref


# ---- content ----


def _text(value: Any, cap: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()[:cap].strip()
    return text or None


def _bullets(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    out = [t for t in (_text(v, MAX_BULLET) for v in value) if t is not None][:MAX_BULLETS]
    return out or None


def _terms(value: Any) -> list[str] | None:
    if not isinstance(value, str):
        return None
    seen: set[str] = set()
    out: list[str] = []
    for word in value.split():
        term = word[:MAX_TERM]
        key = term.casefold()
        if key not in seen:
            seen.add(key)
            out.append(term)
        if len(out) == MAX_TERMS:
            break
    return out or None


def _price(value: Any) -> Decimal | None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        return None
    try:
        cents = value.quantize(CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    return cents if cents <= PRICE_MAX else None


# ---- attributes ----


def json_value(value: Any) -> Any:
    """A value as the contract's `JsonValue` takes it: string keys, finite numbers."""
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(k): json_value(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [json_value(v) for v in value]
    return None


def first_value(raw: Any) -> Any:
    """The first entry's `value`, or the whole entry without its tags when it holds more."""
    entries = raw if isinstance(raw, list) else [raw]
    for entry in entries:
        if isinstance(entry, Mapping):
            kept = {k: v for k, v in entry.items() if k not in ENTRY_TAGS}
            if not kept:
                continue
            return json_value(kept["value"] if set(kept) == {"value"} else kept)
        if entry is not None:
            return json_value(entry)
    return None


def _key(paths: Any) -> str | None:
    """The Kuinn key of the first `facts.` / `attributes.` path that is not skipped."""
    if not isinstance(paths, tuple | list):
        return None
    for path in sorted(p for p in paths if isinstance(p, str)):
        if path in SKIPPED_PATHS or not path.startswith(PATH_ROOTS):
            continue
        key = path.split(".", 1)[1]
        if KEY_RE.fullmatch(key):
            return key
    return None


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def _attributes(raw: Any, index: Mapping[str, tuple[str, ...]]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, Any] = {}
    for name in sorted(k for k in raw if isinstance(k, str)):
        key = _key(index.get(name))
        if key is None or key in out:
            continue
        value = first_value(raw[name])
        if value is None:
            continue
        out[key] = value
        if len(out) == MAX_HEALTH_ATTRIBUTES:
            break
    if _size(out) > ATTRIBUTES_BUDGET:
        sizes = {k: _size({k: v}) for k, v in out.items()}
        total = _size(out)
        for key in sorted(sizes, key=lambda k: (-sizes[k], k)):
            del out[key]
            total -= sizes[key] - 1  # its `"k":v` text and one comma (the braces stay)
            if total <= ATTRIBUTES_BUDGET:
                break
    return out
