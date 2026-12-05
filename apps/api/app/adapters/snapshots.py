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
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, Literal
from uuid import UUID

__all__ = ["SNAPSHOT_COLUMN_MAX_TEXT", "SnapshotRead", "SnapshotRow", "SuppressedSignal"]

SuppressedSignal = Literal["search_suppressed", "listing_suppressed", "buyable_not_discoverable"]

SNAPSHOT_COLUMN_MAX_TEXT: Final = 896 * 1024
"""B7: the compact JSON text cap per jsonb column, a margin under the 0042 CHECK
`pg_column_size(col) <= 1048576` (the binary jsonb form can be larger than its text)."""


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
