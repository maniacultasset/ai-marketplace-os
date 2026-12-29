"""The Amazon market-read parsers (v2-6 W3CA-19; CODE-PLAN T12, MX-2, MX-4).

Pure and total: each takes a parsed SP-API reply (the pricing reply parsed with `Decimal`
numbers, `SpApiClient.get_competitive_pricing`) and answers the neutral types of
`app.adapters.market`, never raising on any input. Only fields named in the SP-API models'
extracts (CODE-PLAN MX-2, MX-4; SP-API-FACTS §2.3-2.4) are read; anything else is ignored, so no
seller id, offer id or SKU ever reaches a DTO.

- `parse_catalog_item(item, marketplace_id=, rank_node=)` (getCatalogItem, or one
  searchCatalogItems `items[]` element; MX-4): `asin` (10 upper-case letters or digits, else
  None); title and brand from this marketplace's `summaries[]` entry (`itemName`, `brand`); the
  product type only from this marketplace's `productTypes[]` entry, never from `summaries`
  (`PRODUCT_TYPE_PATTERN`, else none); the leaf browse node is the first `classificationId` in
  this marketplace's `classifications[].classifications[]` (each entry is a leaf, its ancestors
  nest in `parent`); the sales rank is this marketplace's `salesRanks[].classificationRanks[]`
  entry for `rank_node` (default: the item's own leaf node), a positive integer, else none;
  the family's parent ASIN is the first readable `parentAsins[]` value of this marketplace's
  `relationships[].relationships[]` entries of type `VARIATION` (never a package), else none.
  The facts of `attributes` and the image count are `catalog_facts` (`amazon/catalog_facts.py`);
  only the search asks for them, so the own item has none.
- `parse_keyword_results(body, marketplace_id=, rank_node=)`: each item of a searchCatalogItems
  reply through `parse_catalog_item`, unreadable items dropped, ASINs kept once in reply order.
- `parse_competitive_pricing(body, asins=, currency=)` (getCompetitivePricing v0; MX-2): one
  `PriceRead` per requested ASIN. The price is the `Product.CompetitivePricing
  .CompetitivePrices[]` entry with `CompetitivePriceId == "1"` ("New Buy Box Price" in the
  model), `condition` "New" or "new" (the model's text and its samples), `offerType` "B2C" or
  absent; its `Price.ListingPrice` (the one required `PriceType` field) exactly as given. Amazon's `LandedPrice` is not used and
  no two amounts are ever added, so every price is on one basis. An item whose `status` is not
  exactly `Success`, with no such entry, or whose amount is not exact decimal text is
  `cannot_measure: price`; a price in another currency than `currency` is kept as given with
  `cannot_measure: currency`. A requested ASIN missing from the reply has no price.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Final

from app.adapters.amazon import constants as c
from app.adapters.amazon.catalog_facts import catalog_facts
from app.adapters.market import (
    ASIN_PATTERN,
    TEXT_MAX,
    TITLE_MAX,
    CannotMeasure,
    CatalogItemRead,
    PriceRead,
    clean_market_text,
    market_amount,
)

__all__ = [
    "BUY_BOX_NEW",
    "parse_catalog_item",
    "parse_competitive_pricing",
    "parse_keyword_results",
]

BUY_BOX_NEW: Final = "1"  # MX-2: "1 - New Buy Box Price. 2 - Used Buy Box Price."
CONDITION_NEW: Final = ("New", "new")
OFFER_B2C: Final = "B2C"
STATUS_SUCCESS: Final = "Success"
VARIATION: Final = "VARIATION"  # the other type, `PACKAGE_HIERARCHY`, is a box and its content
MAX_ITEMS: Final = 100  # a keyword page holds at most 20 items; anything past this is dropped
_PRODUCT_TYPE: Final = re.compile(c.PRODUCT_TYPE_PATTERN)


def _rows(value: Any) -> Iterable[Mapping[str, Any]]:
    return (row for row in value if isinstance(row, Mapping)) if isinstance(value, list) else ()


def _for_market(value: Any, marketplace_id: str) -> Mapping[str, Any] | None:
    return next((r for r in _rows(value) if r.get("marketplaceId") == marketplace_id), None)


def _asin(value: Any) -> str | None:
    return value if isinstance(value, str) and ASIN_PATTERN.fullmatch(value) else None


def _leaf_node(item: Mapping[str, Any], marketplace_id: str) -> str | None:
    entry = _for_market(item.get("classifications"), marketplace_id)
    if entry is None:
        return None
    for leaf in _rows(entry.get("classifications")):
        node = clean_market_text(leaf.get("classificationId"), TEXT_MAX)
        if node is not None:
            return node
    return None


def _rank(item: Mapping[str, Any], marketplace_id: str, node: str | None) -> int | None:
    if node is None:
        return None
    entry = _for_market(item.get("salesRanks"), marketplace_id)
    if entry is None:
        return None
    for row in _rows(entry.get("classificationRanks")):
        rank = row.get("rank")
        if row.get("classificationId") == node:
            ok = isinstance(rank, int) and not isinstance(rank, bool) and rank >= 1
            return rank if ok else None
    return None


def _parent(item: Mapping[str, Any], marketplace_id: str) -> str | None:
    entry = _for_market(item.get("relationships"), marketplace_id) or {}
    for row in _rows(entry.get("relationships")):
        parents = row.get("parentAsins")
        if row.get("type") == VARIATION and isinstance(parents, list):
            for value in parents:
                if (asin := _asin(value)) is not None:
                    return asin
    return None


def parse_catalog_item(
    item: Any, *, marketplace_id: str, rank_node: str | None = None
) -> CatalogItemRead | None:
    """One catalog item for this marketplace, or None when it has no readable ASIN."""
    if not isinstance(item, Mapping):
        return None
    asin = _asin(item.get("asin"))
    if asin is None:
        return None
    summary = _for_market(item.get("summaries"), marketplace_id) or {}
    types = _for_market(item.get("productTypes"), marketplace_id) or {}
    product_type = types.get("productType")
    if not (isinstance(product_type, str) and _PRODUCT_TYPE.fullmatch(product_type)):
        product_type = None
    node = _leaf_node(item, marketplace_id)
    rank = _rank(item, marketplace_id, rank_node if rank_node is not None else node)
    reasons: list[CannotMeasure] = []
    if product_type is None:
        reasons.append("product_type")
    if rank is None:
        reasons.append("sales_rank")
    return CatalogItemRead(
        asin=asin,
        title=clean_market_text(summary.get("itemName"), TITLE_MAX),
        brand=clean_market_text(summary.get("brand"), TEXT_MAX),
        product_type=product_type,  # the pattern caps it at PRODUCT_TYPE_MAX (64)
        browse_node=node,
        sales_rank=rank,
        attributes=catalog_facts(item, marketplace_id=marketplace_id),
        cannot_measure=tuple(reasons),
        parent_asin=_parent(item, marketplace_id),
    )


def parse_keyword_results(
    body: Any, *, marketplace_id: str, rank_node: str | None = None
) -> tuple[CatalogItemRead, ...]:
    """The readable items of one searchCatalogItems reply, each ASIN once, in reply order."""
    items = body.get("items") if isinstance(body, Mapping) else None
    out: list[CatalogItemRead] = []
    seen: set[str] = set()
    for raw in list(_rows(items))[:MAX_ITEMS]:
        read = parse_catalog_item(raw, marketplace_id=marketplace_id, rank_node=rank_node)
        if read is not None and read.asin not in seen:
            seen.add(read.asin)
            out.append(read)
    return tuple(out)


def _buy_box(product: Mapping[str, Any]) -> Mapping[str, Any] | None:
    pricing = product.get("CompetitivePricing")
    if not isinstance(pricing, Mapping):
        return None
    for entry in _rows(pricing.get("CompetitivePrices")):
        if entry.get("CompetitivePriceId") != BUY_BOX_NEW:
            continue
        if entry.get("condition") not in CONDITION_NEW:
            continue
        if entry.get("offerType", OFFER_B2C) != OFFER_B2C:
            continue
        return entry
    return None


def _price(entry: Mapping[str, Any], asin: str, currency: str) -> PriceRead:
    product = entry.get("Product")
    found = _buy_box(product) if isinstance(product, Mapping) else None
    price = found.get("Price") if found is not None else None
    listing = price.get("ListingPrice") if isinstance(price, Mapping) else None
    if entry.get("status") != STATUS_SUCCESS or not isinstance(listing, Mapping):
        return PriceRead(asin, None, ("price",))
    amount = market_amount(listing.get("Amount"), listing.get("CurrencyCode"))
    if amount is None:
        return PriceRead(asin, None, ("price",))
    if amount.currency != currency:
        return PriceRead(asin, amount, ("currency",))
    return PriceRead(asin, amount)


def parse_competitive_pricing(
    body: Any, *, asins: Sequence[str], currency: str
) -> dict[str, PriceRead]:
    """ASIN -> `PriceRead` for every requested ASIN (reply entries for others are ignored; the
    first entry of a repeated ASIN wins)."""
    wanted = [a for a in dict.fromkeys(asins) if _asin(a) is not None]
    payload = body.get("payload") if isinstance(body, Mapping) else None
    found: dict[str, PriceRead] = {}
    for entry in _rows(payload):
        asin = _asin(entry.get("ASIN"))
        if asin is None or asin not in wanted or asin in found:
            continue
        found[asin] = _price(entry, asin, currency)
    return {a: found.get(a) or PriceRead(a, None, ("price",)) for a in wanted}
