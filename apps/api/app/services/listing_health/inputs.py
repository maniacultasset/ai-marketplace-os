"""The listing-health builder's inputs (v2-1 T30; AC11, AC12; B2).

`health_inputs(uow, snapshot_id)` loads one stored snapshot (tenant-scoped: another tenant's id
reads as None), resolves its category, template, attribute index and price, and builds the
`HealthListing` and its ref (`builder.build_health_listing`).

- Category: a Kuinn row (`listing_id` set) uses its listing's own category; an imported row uses
  the one category whose current template files the row's product type, and None when there are
  none or several (never a guess).
- Template: the category's current template, or None; `registry.snapshot_index` maps raw
  attributes to Kuinn paths through it (B2: at build time, so the stored digest never depends on
  a template).
- Price: `registry.snapshot_price` of the stored offers (the marketplace normaliser's pick).

Used by v2-3; in v2-1 only its tests call it.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from mkos_schemas.health import HealthListing, HealthListingRef

from app.adapters.registry import snapshot_index, snapshot_price
from app.adapters.snapshots import SnapshotRow
from app.services.listing_health.builder import build_health_listing

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = ["health_inputs"]


async def health_inputs(
    uow: TenantUnitOfWork, snapshot_id: uuid.UUID
) -> tuple[HealthListing, HealthListingRef] | None:
    """The builder's output for `snapshot_id`, or None when this tenant has no such row."""
    row = await uow.listing_snapshots.get(snapshot_id)
    if row is None:
        return None
    category: str | None = None
    if row.listing_id is not None:
        listing = await uow.listings.get(row.listing_id)
        category = listing.category if listing is not None else None
    elif row.product_type:
        options = await uow.templates.categories_for_product_type(row.marketplace, row.product_type)
        category = options[0] if len(options) == 1 else None
    current = await uow.templates.current(row.marketplace, category) if category else None
    index = snapshot_index(row.marketplace, current.template if current is not None else None)
    snapshot = SnapshotRow(
        id=row.id,
        listing_id=row.listing_id,
        marketplace=row.marketplace,
        product_type=row.product_type,
        content=dict(row.content or {}),
        attributes=dict(row.attributes or {}),
        price=snapshot_price(row.marketplace, row.offers),
        fetched_at=row.fetched_at,
    )
    return build_health_listing(snapshot, attribute_index=index, category=category)
