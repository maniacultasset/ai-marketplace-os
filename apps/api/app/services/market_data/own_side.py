"""What the two research reads take from the seller's own product (V2 week 2 T30 to T32): its facts,
its listing text and its photos. Database reads only.

- `product_side(uow, product_id)`: of a product. Its text is the current version of its own Amazon
  listing when it has one that is not archived, else there is none yet.
- `listing_side(uow, listing)`: of a listing: its product, the category and the current text of this
  very listing.

Both are None for a product that is gone. A fact applies by the Amazon template of the category. The
text is the title, the bullets and the description, what a buyer reads; the search terms are not.
The photos are the product's live ones in Kuinn, not what Amazon shows; None for a size or colour,
whose photos are its style's.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from mkos_schemas.enums import Marketplace

from app.core.resolved_facts import ProductFacts
from app.repositories.uow import TenantUnitOfWork
from app.services import photo_views
from app.services.market_data.advice import OwnPhotos, own_photos
from app.services.market_data.insights import OwnSide
from app.services.market_data.own_product import own_product
from app.services.rules_engine import requirement_levels

__all__ = ["listing_side", "listing_text", "product_side"]

AMAZON: Final = Marketplace.AMAZON.value


def listing_text(version: Any) -> str | None:
    """What a buyer reads of a listing version, or None when it says nothing."""
    stored = getattr(version, "content_json", None)
    body = stored.get("content") if isinstance(stored, dict) else None
    if not isinstance(body, dict):
        return None
    bullets = body.get("bullets")
    parts = [
        body.get("title"),
        *(bullets if isinstance(bullets, list) else ()),
        body.get("description"),
    ]
    return "\n".join(p for p in parts if isinstance(p, str) and p.strip()) or None


async def _photos(uow: TenantUnitOfWork, product: Any, facts: ProductFacts) -> OwnPhotos | None:
    if product.parent_product_id is not None:
        return None
    details = await uow.images.details_for_product(product.id)
    states = None
    if photo_views.enabled():
        inputs = photo_views.inputs_of(product, details, ())
        states = photo_views.product_states(product.category, inputs)
    colours = len(facts.family.colours) if facts.family is not None else 0
    return own_photos(details, states, colours=colours)


async def _side(
    uow: TenantUnitOfWork, product_id: uuid.UUID, listing: Any | None, category: str | None = None
) -> OwnSide | None:
    facts = await uow.product_facts.resolve(product_id)
    product = None if facts is None else await uow.products.get_by_id(product_id)
    if facts is None or product is None:
        return None
    category = category or facts.classification.category
    found = await uow.templates.current(AMAZON, category) if category else None
    applies = None
    if found is not None:
        levels = requirement_levels(found.template)
        applies = frozenset(key for key, level in levels.items() if level != "unsupported")
    sizes = await uow.products.live_children(product.id) if facts.level == "style" else []
    version = None if listing is None else await uow.listing_versions.current(listing)
    return OwnSide(
        product=own_product(facts, saved_at=product.updated_at, sizes=sizes, applies=applies),
        text=listing_text(version),
        photos=await _photos(uow, product, facts),
    )


async def listing_side(uow: TenantUnitOfWork, listing: Any) -> OwnSide | None:
    return await _side(uow, listing.product_id, listing, listing.category)


async def product_side(uow: TenantUnitOfWork, product_id: uuid.UUID) -> OwnSide | None:
    listings = [
        listing
        for listing in await uow.listings.for_product(product_id)
        if listing.marketplace == AMAZON and listing.archived_at is None
    ]
    return await _side(uow, product_id, listings[0] if listings else None)
