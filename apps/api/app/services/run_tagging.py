"""Reads behind the `agent_runs` SKU tag (0046; DOC:412, 462; `app.core.run_tags`).

The SKU is the product's `products.sku`, or else a snapshot's `seller_sku` (a snapshot of a
listing Kuinn did not make has no product). Every read goes through the tenant-scoped
repositories of the caller's unit of work; a row that is gone gives None (the tag is then NULL).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING
from uuid import UUID

from mkos_schemas.agent import AgentRunRecord

from app.core.run_tags import RunTags, normal_sku

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = ["listing_sku", "product_sku", "scan_sku", "tag_records"]


async def product_sku(uow: TenantUnitOfWork, product_id: UUID | None) -> str | None:
    if product_id is None:
        return None
    product = await uow.products.get_by_id(product_id)
    return None if product is None else normal_sku(product.sku)


async def listing_sku(uow: TenantUnitOfWork, listing_id: UUID | None) -> str | None:
    """The SKU of the listing's product."""
    if listing_id is None:
        return None
    listing = await uow.listings.get(listing_id)
    return None if listing is None else await product_sku(uow, listing.product_id)


async def scan_sku(
    uow: TenantUnitOfWork, *, listing_id: UUID | None, snapshot_id: UUID | None
) -> str | None:
    """A scan's SKU: its listing's product SKU, else its snapshot's `seller_sku`."""
    sku = await listing_sku(uow, listing_id)
    if sku is not None or snapshot_id is None:
        return sku
    snapshot = await uow.listing_snapshots.get(snapshot_id)
    if snapshot is None:
        return None
    return await listing_sku(uow, snapshot.listing_id) or normal_sku(snapshot.seller_sku)


async def tag_records(
    uow: TenantUnitOfWork,
    records: Iterable[AgentRunRecord],
    *,
    feature: object,
    marketplace: object = None,
) -> list[AgentRunRecord]:
    """Each record with its tags overwritten: `feature` and `marketplace` as given, the SKU of
    the record's own `product_id` (one read per product)."""
    skus: dict[UUID, str | None] = {}
    out: list[AgentRunRecord] = []
    for record in records:
        pid = record.product_id
        if pid is not None and pid not in skus:
            skus[pid] = await product_sku(uow, pid)
        sku = None if pid is None else skus[pid]
        out.append(RunTags.of(feature, marketplace, sku).apply(record))
    return out
