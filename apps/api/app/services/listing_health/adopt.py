"""Adopted listings (v2-5): the patch-only rule (W2-A) and the pure part of Bring into Kuinn
(W2-B; the service is `app.services.health_adopt`).

A listing is **adopted** when its root version (the one with no parent) has origin `import`:
Kuinn brought in a listing that already lived on the marketplace and did not create it. Such a
listing is only ever PATCHed with the approved text diff (`publish_rules.adopted_patch_paths`):
never images, price or seller facts, and never a full `update` or `create`. Its approve gates
judge only that same diff.

`is_adopted` reads no V2 switch, on purpose: the patch-only rule must keep holding for an adopted
listing when `LISTING_HEALTH_ADOPT_ENABLED` or `LISTING_HEALTH_ENABLED` is turned off, or a later
publish would send a full update to a listing Kuinn did not create. The switches gate only the
adopt route, the one place an import-rooted listing is ever written; with no such row the read is
False for every listing and V1 behaves exactly as before.

`canonical_from_snapshot` turns a stored read into Kuinn's version 1 of the listing: title,
bullets, description, the backend terms as search terms (split and deduplicated as the snapshot
scan reads them) and
the read's `attributes.<key>` values (no images, no claims; image, offer, variation and `facts.`
paths never land there). A missing title, bullet or description, or a value over a contract cap,
is 422 `VALIDATION_FAILED` naming the field; nothing is cut. `marketplace_facts` keeps only the
keys the dictionary takes from a marketplace, each naming the snapshot as its evidence.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ListingStatus, Marketplace
from mkos_schemas.listing import (
    MAX_KEYWORD_OR_ATTR_STRING,
    MAX_LISTING_ATTRIBUTES,
    CanonicalListing,
    ListingContent,
    ListingKeywords,
)
from pydantic import ValidationError

from app.adapters.snapshots import SnapshotRow
from app.core.errors import InputError
from app.services.product_facts import fact_stamp

__all__ = ["canonical_from_snapshot", "is_adopted", "marketplace_facts"]

ATTRIBUTE_ROOT: Final = "attributes."
# the content caps of `ListingContent` (refused, never cut)
MAX_TITLE: Final = 500
MAX_BULLET: Final = 1000
MAX_BULLETS: Final = 10
MAX_DESCRIPTION: Final = 5000
MAX_SEARCH_TERMS: Final = 50  # `ListingKeywords.search_terms`
KEY_RE: Final = re.compile(r"[a-z0-9_]{1,64}", re.ASCII)
# raw marketplace entry tags that are not part of the value
ENTRY_TAGS: Final = frozenset({"marketplace_id", "language_tag"})


async def is_adopted(uow: Any, listing_id: uuid.UUID) -> bool:
    """True when `listing_id` (of the unit of work's tenant) is import-rooted."""
    return bool(await uow.listings.import_rooted(listing_id))


# ---- the pure mapping ----


def _clean(value: Any) -> str | None:
    """A text value NFC-normalised, NUL removed and trimmed, or None when blank or not text."""
    if not isinstance(value, str):
        return None
    text = unicodedata.normalize("NFC", value.replace("\x00", "")).strip()
    return text or None


def _capped(value: str | None, cap: int, field: str) -> str:
    if value is None or len(value) > cap:
        raise InputError(ErrorCode.VALIDATION_FAILED, field)
    return value


def _terms(value: Any) -> list[str]:
    """The read's backend keyword value as search terms: split on whitespace, a repeat (case
    folded) dropped, the first spelling kept, as the snapshot scan reads it; the adapter joins
    them back with one space. A term over the term cap, or more terms than the list holds, is
    refused, never cut."""
    text = _clean(value)
    if text is None:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for word in text.split():
        if len(word) > MAX_KEYWORD_OR_ATTR_STRING:
            raise InputError(ErrorCode.VALIDATION_FAILED, "keywords.search_terms")
        key = word.casefold()
        if key not in seen:
            seen.add(key)
            out.append(word)
    if len(out) > MAX_SEARCH_TERMS:
        raise InputError(ErrorCode.VALIDATION_FAILED, "keywords.search_terms")
    return out


def _first_value(raw: Any) -> Any:
    """The first marketplace entry's `value` (a raw attribute is a list of tagged entries)."""
    entries = raw if isinstance(raw, list) else [raw]
    for entry in entries:
        if isinstance(entry, Mapping):
            kept = {k: v for k, v in entry.items() if k not in ENTRY_TAGS}
            if set(kept) == {"value"}:
                return kept["value"]
            continue
        if entry is not None:
            return entry
    return None


def _plain(value: Any) -> Any:
    """`value` as a listing attribute value (text, a number, a flag or a list of text), or None
    when it has another shape (an object: left out, never flattened)."""
    if isinstance(value, str):
        return _clean(value)
    if isinstance(value, bool | int):
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else None
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        cleaned = [c for c in (_clean(v) for v in value) if c is not None]
        return cleaned or None
    return None


def _too_long(value: Any) -> bool:
    if isinstance(value, str):
        return len(value) > MAX_KEYWORD_OR_ATTR_STRING
    if isinstance(value, list):
        return any(len(v) > MAX_KEYWORD_OR_ATTR_STRING for v in value)
    return False


def _attribute_values(row: SnapshotRow, index: Mapping[str, tuple[str, ...]]) -> dict[str, Any]:
    """Kuinn attribute key -> the read's plain value, for every raw attribute the index maps to
    an `attributes.<key>` path. Content, keyword, image, offer, variation and `facts.` paths are
    not attributes, so they never land here. A value over the contract cap is refused."""
    out: dict[str, Any] = {}
    for name in sorted(k for k in row.attributes if isinstance(k, str)):
        paths = index.get(name) or ()
        keys = sorted(
            p[len(ATTRIBUTE_ROOT) :]
            for p in paths
            if isinstance(p, str) and p.startswith(ATTRIBUTE_ROOT)
        )
        if not keys or not KEY_RE.fullmatch(keys[0]) or keys[0] in out:
            continue
        value = _plain(_first_value(row.attributes[name]))
        if value is None:
            continue
        if _too_long(value):
            raise InputError(ErrorCode.VALIDATION_FAILED, f"attributes.{keys[0]}")
        out[keys[0]] = value
    return out


def canonical_from_snapshot(
    row: SnapshotRow,
    *,
    index: Mapping[str, tuple[str, ...]],
    category: str,
    product_id: uuid.UUID,
    listing_id: uuid.UUID | None = None,
) -> CanonicalListing:
    """The read's text as Kuinn's version 1 of the listing (module docstring, step 8): title,
    bullets, description, the backend terms as search terms, the mapped attributes; no images
    and no claims. Refused with 422
    `VALIDATION_FAILED` naming the field, never cut."""
    content = row.content if isinstance(row.content, Mapping) else {}
    title = _capped(_clean(content.get("title")), MAX_TITLE, "content.title")
    raw_bullets = content.get("bullets")
    cleaned = (_clean(v) for v in (raw_bullets if isinstance(raw_bullets, list) else []))
    kept = [b for b in cleaned if b is not None]
    if not kept or len(kept) > MAX_BULLETS:
        raise InputError(ErrorCode.VALIDATION_FAILED, "content.bullets")
    for i, bullet in enumerate(kept):
        _capped(bullet, MAX_BULLET, f"content.bullets[{i}]")
    description = _capped(
        _clean(content.get("description")), MAX_DESCRIPTION, "content.description"
    )
    terms = _terms(content.get("backend_terms"))
    attributes = _attribute_values(row, index)
    if len(attributes) > MAX_LISTING_ATTRIBUTES:
        raise InputError(ErrorCode.VALIDATION_FAILED, "attributes")
    try:
        return CanonicalListing(
            listing_id=listing_id,
            product_id=product_id,
            marketplace=Marketplace(row.marketplace),
            category=category,
            status=ListingStatus.PUBLISHED,
            content=ListingContent(title=title, bullets=kept, description=description),
            keywords=ListingKeywords(search_terms=terms),
            attributes=attributes,
        )
    except ValidationError as exc:
        loc = exc.errors()[0].get("loc", ()) if exc.errors() else ()
        field = ".".join(str(p) for p in loc) or "content"
        raise InputError(ErrorCode.VALIDATION_FAILED, field) from None


def marketplace_facts(
    row: SnapshotRow,
    *,
    index: Mapping[str, tuple[str, ...]],
    writable: Collection[str],
    snapshot_id: uuid.UUID,
    now: datetime,
) -> dict[str, dict[str, Any]]:
    """Fact key -> its marketplace Fact, for the read's attributes whose key is in `writable`
    (the dictionary keys that take a `marketplace` source on a standalone product; the caller
    asks the dictionary). Each Fact names the snapshot as its evidence."""
    stamp = fact_stamp(now)
    out: dict[str, dict[str, Any]] = {}
    for key, value in _attribute_values(row, index).items():
        if key not in writable:
            continue
        out[key] = {
            "value": value,
            "source": "marketplace",
            "captured_via": "import",
            "evidence_ref": f"listing:{snapshot_id}",
            "updated_at": stamp,
        }
    return out
