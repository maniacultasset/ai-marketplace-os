"""The neutral listing snapshot read (v2-1 T14; AC6; B2, B7, D4).

An adapter turns what a marketplace shows for one seller SKU into a `SnapshotRead`; the status
sync, the snapshot service and the listing-health builder use only this type, so none of them
names a marketplace field (invariant 4). Stdlib only: the status sync may import it
(`.importlinter` `status-sync-reader-only` forbids the adapters themselves, not this module).

- `content` is template-free (B2): `{title, bullets, description, backend_terms, brand,
  product_type}`, read from fixed marketplace names, so a template change never moves a digest.
- `digest_basis` is `{content, attributes}` with the offer and stock attributes left out; the
  service hashes it (`app.services.listing_snapshots.content_digest`).
- `attributes`, `issues`, `offers` and `content` each fit `SNAPSHOT_COLUMN_MAX_TEXT` as compact
  JSON text; a column cut to fit is named in `truncated`.
- Week 1 item 6 (DOC:398, :402; design 2.3): `normalised_errors` holds each issue in the common
  `NormalisedError` shape as JSON (set by the adapter that read it; None = not recorded), and
  `field_digests(snapshot)` is the per-field digest map: `title`, `bullets[i]`, `description`,
  `backend_terms`, `brand`, `product_type`, `attributes.<name>` for each digest-basis attribute,
  `price` and `status`, each the hex sha256 of the field's canonical JSON (`canonical_json`, the
  same rule as the content digest). None when the map would not fit
  `FIELD_DIGESTS_MAX_TEXT` (the column then stays NULL: not recorded).

v2-1 Week 2 (T8, T17; PLAN B9): the catalog import's neutral types live here too, so the import
job and the listing-health service never import `app.adapters.base` or a marketplace module:
`CatalogRow` (one row of the seller's listings export), `CatalogExport` (the parsed export),
`ExportStatus`, `ReadBudget` (the job's mutable B9 call budget, persisted between batches) and
`ListingsBatch` (one `read_listings` answer).
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, Literal
from uuid import UUID

__all__ = [
    "FIELD_DIGESTS_MAX_TEXT",
    "NORMALISED_ERRORS_MAX_TEXT",
    "SNAPSHOT_COLUMN_MAX_TEXT",
    "CatalogExport",
    "CatalogRow",
    "ExportState",
    "ExportStatus",
    "ListingsBatch",
    "ReadBudget",
    "SentField",
    "SentResult",
    "SkipReason",
    "SnapshotRead",
    "SnapshotRow",
    "SuppressedSignal",
    "canonical_json",
    "field_digests",
    "fit_normalised_errors",
    "value_digest",
]

SuppressedSignal = Literal["search_suppressed", "listing_suppressed", "buyable_not_discoverable"]

SNAPSHOT_COLUMN_MAX_TEXT: Final = 896 * 1024
"""B7: the compact JSON text cap per jsonb column, a margin under the 0042 CHECK
`pg_column_size(col) <= 1048576` (the binary jsonb form can be larger than its text)."""
FIELD_DIGESTS_MAX_TEXT: Final = 224 * 1024
"""The compact JSON text cap of `field_digests`, a margin under its 0046 CHECK (262144)."""
NORMALISED_ERRORS_MAX_TEXT: Final = SNAPSHOT_COLUMN_MAX_TEXT
"""The compact JSON text cap of `normalised_errors` (its 0046 CHECK is 1048576)."""


@dataclass(frozen=True, slots=True)
class SnapshotRead:
    """One seller SKU as the marketplace shows it, ready for `listing_snapshots`."""

    seller_sku: str
    asin: str | None
    product_type: str | None
    statuses: tuple[str, ...]
    suppressed: bool
    suppressed_signal: SuppressedSignal | None
    attributes: dict[str, Any]
    issues: list[dict[str, Any]]
    # this marketplace's offers only
    offers: list[dict[str, Any]]
    # the B2C offer in the marketplace currency, so no service names a marketplace id
    price: Decimal | None
    content: dict[str, Any]
    digest_basis: dict[str, Any]
    truncated: tuple[str, ...] = field(default=())
    # Week 1 item 6: each issue as a `NormalisedError` JSON object; None = not normalised
    normalised_errors: tuple[dict[str, Any], ...] | None = None


@dataclass(frozen=True, slots=True)
class SnapshotRow:
    """v2-1 T29/T30: a stored `listing_snapshots` row as the listing-health builder reads it.
    `price` is the row's offer price as the marketplace's normaliser picks it
    (`app.adapters.registry.snapshot_price`); `listing_id` None means not in Kuinn."""

    id: UUID
    listing_id: UUID | None
    marketplace: str
    product_type: str | None
    content: dict[str, Any]
    attributes: dict[str, Any]
    price: Decimal | None
    fetched_at: datetime


SentResult = Literal["same", "different", "missing_on_amazon", "only_on_amazon", "not_known"]


@dataclass(frozen=True, slots=True)
class SentField:
    """V2 week 2 T60: one field of what was sent beside the marketplace's last read of it."""

    path: str
    """The compared path (`attributes.<name>`, `product_type`, `price`, `mrp`)."""
    field: str
    """The Kuinn path the screen opens (as `AlertChange.field`)."""
    label: str
    kind: str
    result: SentResult
    sent: tuple[str, ...]
    amazon: tuple[str, ...]
    alertable: bool
    """True when a difference may be told as an alert; the others are in the table only."""
    covers: frozenset[str]
    """Every path an alert about this value may name."""


# ---- Week 1 item 6: canonical JSON and the per-field digests (DOC:398) ----


def _canonical(value: Any) -> Any:
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value).strip()
    if isinstance(value, Mapping):
        # raw keys in sorted order: two keys that trim or NFC to the same text (" " and "\r",
        # "é" and "é") then keep the same value whatever the input order; with no such
        # pair the result is the same dict as before, so no stored digest moves
        items = sorted(value.items(), key=lambda kv: str(kv[0]))
        return {_canonical(str(k)): _canonical(v) for k, v in items}
    if isinstance(value, list | tuple):
        return [_canonical(v) for v in value]
    return value


def canonical_json(value: Any) -> str:
    """Sorted keys, NFC and trimmed strings, compact: the one text both digests hash."""
    return json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def value_digest(value: Any) -> str:
    """The digest `field_digests` gives one value."""
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def field_digests(snapshot: SnapshotRead) -> dict[str, str] | None:
    """field path -> hex sha256 of that field (module docstring), or None when too large."""
    content = snapshot.content
    out: dict[str, str] = {}
    for key, value in sorted(content.items()):
        if key == "bullets":
            continue
        out[key] = value_digest(value)
    bullets = content.get("bullets")
    for i, bullet in enumerate(bullets if isinstance(bullets, list) else []):
        out[f"bullets[{i}]"] = value_digest(bullet)
    basis = snapshot.digest_basis.get("attributes")
    for name, value in sorted((basis if isinstance(basis, Mapping) else {}).items()):
        out[f"attributes.{name}"] = value_digest(value)
    out["price"] = value_digest(None if snapshot.price is None else format(snapshot.price, "f"))
    out["status"] = value_digest(
        {
            "statuses": sorted(snapshot.statuses),
            "suppressed": snapshot.suppressed,
            "suppressed_signal": snapshot.suppressed_signal,
        }
    )
    return out if _size(out) <= FIELD_DIGESTS_MAX_TEXT else None


def fit_normalised_errors(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The normalised errors with trailing ones dropped until the column fits."""
    out = list(items)
    while out and _size(out) > NORMALISED_ERRORS_MAX_TEXT:
        out.pop()
    return out


# ---- v2-1 Week 2: the catalog import (T8, T17) ----

ExportState = Literal["pending", "done", "failed", "cancelled"]
SkipReason = Literal["single_get_cap", "oversize", "partial_page", "invalid_sku"]


@dataclass(frozen=True, slots=True)
class CatalogRow:
    """One listing of the seller's catalog export (the merchant listings report, T8)."""

    seller_sku: str
    asin: str | None
    status: str | None
    item_name: str | None
    price: Decimal | None


@dataclass(frozen=True, slots=True)
class CatalogExport:
    """The parsed export: its rows (first of each SKU) and the count of malformed rows skipped."""

    rows: list[CatalogRow]
    malformed: int = 0


@dataclass(frozen=True, slots=True)
class ExportStatus:
    """A started export's state; `document_id` is set once it is `done`."""

    state: ExportState
    document_id: str | None = None


@dataclass(slots=True)
class ReadBudget:
    """B9: the calls a catalog import may still spend past one search per batch. Owned by the job
    and persisted between batches; `read_listings` decrements it as it spends."""

    single_gets_left: int
    extra_search_calls_left: int


@dataclass(frozen=True, slots=True)
class ListingsBatch:
    """One `read_listings` answer: the snapshots read, the SKUs the marketplace does not show,
    and the SKUs not read, counted by reason (`SkipReason`: a budget ran out, a search page
    was left unread, or the SKU is not one Amazon accepts)."""

    snapshots: list[SnapshotRead]
    missing: list[str]
    skipped: dict[str, int]
