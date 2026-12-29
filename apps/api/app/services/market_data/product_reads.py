"""What a research about a product reads of that product (V2 Week 2, T15). The request, the answer
and the job all use these, so they can never disagree about the owner, the type or the price.

- `research_owner(uow, product_id)`: the live product a research is stored for. A size or a colour
  is its style, so a family has one research; None for an unknown, deleted or foreign product.
- `amazon_type(uow, product)`: the Amazon product type of its category, or None: no category, a
  category with no Amazon format, or the general one (its type is a placeholder).
- `product_price(uow, product)`: the price it sells at now, with its time. A style is sold by its
  live sizes: each has its own price, else the style's. All the same: that price, with the newest
  time among those used. Else none: one of several is never picked. A style with no live size and
  a single product have their own.
- `own_asins(uow, product)`: the items its own Amazon listings have, so that they never count as
  another seller's product.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from mkos_schemas.enums import Marketplace

from app.adapters.market import ASIN_PATTERN
from app.adapters.registry import snapshot_currency
from app.repositories.uow import TenantUnitOfWork
from app.services.market_data.own_price import OwnPrice, saved_price

__all__ = ["amazon_type", "own_asins", "product_price", "research_owner"]

AMAZON: Final = Marketplace.AMAZON.value


async def research_owner(uow: TenantUnitOfWork, product_id: uuid.UUID) -> Any | None:
    product = await uow.products.get_by_id(product_id)
    if product is None or product.parent_product_id is None:
        return product
    return await uow.products.get_by_id(product.parent_product_id)


async def amazon_type(uow: TenantUnitOfWork, product: Any) -> str | None:
    if not product.category:
        return None
    return await uow.templates.product_type(AMAZON, product.category)


async def product_price(uow: TenantUnitOfWork, product: Any) -> OwnPrice | None:
    currency = snapshot_currency(AMAZON)
    own = saved_price(product, currency)
    if product.variation_theme is None:
        return own
    sizes = await uow.products.live_children(product.id)
    if not sizes:
        return own
    sold = [saved_price(size, currency) or own for size in sizes]
    known = [price for price in sold if price is not None]
    if len(known) < len(sold) or len({price.price for price in known}) > 1:
        return None
    return max(known, key=lambda price: price.at)


async def own_asins(uow: TenantUnitOfWork, product: Any) -> tuple[str, ...]:
    listings = [
        listing.id
        for listing in await uow.listings.for_product(product.id)
        if listing.marketplace == AMAZON
    ]
    items = await uow.listing_items.for_listings(listings)
    found = {item.external_id for item in items if item.external_id is not None}
    return tuple(sorted(asin for asin in found if ASIN_PATTERN.fullmatch(asin)))
