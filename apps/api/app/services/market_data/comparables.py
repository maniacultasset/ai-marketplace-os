"""The pure comparable selection and price position (v2-6 W3CA-23, W3CA-24; PLAN AC6, D7, D8;
CODE-PLAN T19, superseded on money by the Week 3 decisions: amounts are kept exactly as given).

Nothing here reads the database or a marketplace: the refresh job (W3CA-26) passes in what it
read and stores what comes back. Every function is total and deterministic on its inputs.

- `anchor_item(items)`: the listing item comparables are found for (D8). The `standalone` item;
  else the first `child` by `seller_sku` that has an ASIN (`external_id`), else the first child
  by `seller_sku` (a draft family, no ASIN yet: the product type then comes from the template);
  a `parent` never.
- `target_product_type(anchor_type, template_type)`: the anchor ASIN's product type, else the
  listing's current Amazon template product type, else None.
- `build_query(clusters, search_terms, title, facts=())`: at most `MAX_QUERY_TERMS` (3) search
  terms: the listing's `search_terms`, else the terms its product's own facts give (`facts`,
  `fact_words.fact_terms`), else the `high` and `medium` terms of the keyword set's `primary`
  cluster, else the title's words. AC6 put the cluster first; its terms are the category's bare
  names (`jeans`, `shorts`), which name no gender, so they would compare a women's listing with
  men's products. Each cleaned (`clean_market_text`) and kept once by its case-folded key
  (`keyword_key`).
- `select_comparables(candidates, own_asins, own_brand, product_type, own_facts=None)`: at most
  `MAX_COMPARABLES` (10). With no target product type nothing is kept and the reasons name
  `product_type` (the filter is never skipped). A candidate is dropped when it has no title, no
  product type or another one, is the seller's own (the anchor or own ASIN), carries the
  seller's own brand (NFKC, trimmed, case-folded; a candidate with no brand is kept), or repeats
  an ASIN. Order with the product's own facts (`own_facts`, `similar.closest`): an item for a
  clear other gender is out, then the same gender first, then the most shared facts (from the
  items' titles and attributes), then the
  sales rank, and the sizes of one product (and its colours, when the marketplace files them as
  one family) count once; `spares` holds each kept item's other ones, best first, so that a priced one can stand for the product. Without them: sales rank in the anchor's
  node ascending (none last), then ASIN.
- `price_range(prices, currency)`: the plain min, median and max of the comparables' prices in
  `currency`, with no own price needed; None with fewer than 2.
- `price_position(own, prices, currency)`: that range and where the seller's own price sits: `below` the min,
  `above` the max, else `within` (equal to an end is `within`). No band, threshold, fee or
  margin. Amounts are compared as `Decimal` and returned as the very `MarketAmount` given, never
  rewritten; for an even count the median is the lower middle price, so it is always a price the
  marketplace gave (a mean would be an amount nobody quoted). No position when fewer than 2
  comparables are priced in `currency` (`too_few_prices`), the own price is missing (`price`), or
  the own price is in another currency (`currency`); every reason that applies is listed, in the
  `CannotMeasure` order. A comparable price in another currency is never compared and always
  named (`currency`), also beside a position, so a left-out price is never silent.

The reason names are the closed `CannotMeasure` list of the competitor models (pinned by test).
`reviews` and `ratings` are always listed by the caller (`CANNOT_MEASURE_ALWAYS`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final, Literal, Protocol

from mkos_schemas.health import keyword_key

from app.adapters.market import (
    TEXT_MAX,
    CannotMeasure,
    CatalogItemRead,
    MarketAmount,
    clean_market_text,
)
from app.services.market_data.similar import brand_key, closest, rank_order
from app.services.market_data.title_facts import TitleFacts

__all__ = [
    "CANNOT_MEASURE_ALWAYS",
    "MAX_COMPARABLES",
    "MAX_QUERY_TERMS",
    "MIN_PRICED",
    "QUERY_RELEVANCE",
    "QUERY_TERM_MAX",
    "AnchorCandidate",
    "PricePlace",
    "PricePosition",
    "PriceRange",
    "Selection",
    "anchor_item",
    "brand_key",
    "build_query",
    "price_position",
    "price_range",
    "select_comparables",
    "target_product_type",
]

# the caps of app/api/v1/schemas/competitors.py (pinned equal by test)
MAX_COMPARABLES: Final = 10
MAX_QUERY_TERMS: Final = 3
# the keyword search takes a term of at most 100 characters (`SpApiClient.search_catalog_keywords`,
# `KEYWORD_MAX_LENGTH`; pinned equal by test), with no comma and printable
QUERY_TERM_MAX: Final = 100
MIN_PRICED: Final = 2  # a price range needs this many priced comparables
CANNOT_MEASURE_ALWAYS: Final[tuple[CannotMeasure, ...]] = ("reviews", "ratings")
QUERY_RELEVANCE: Final = frozenset({"high", "medium"})
PRIMARY_CLUSTER: Final = "primary"

PricePlace = Literal["below", "within", "above"]


class AnchorCandidate(Protocol):
    """What `anchor_item` reads of a listing item (`ListingItem` fits)."""

    @property
    def item_role(self) -> str: ...

    @property
    def seller_sku(self) -> str: ...

    @property
    def external_id(self) -> str | None: ...


def anchor_item[T: AnchorCandidate](items: Iterable[T]) -> T | None:
    """The standalone item, else the first child by SKU with an ASIN, else the first child by
    SKU; never a parent; None when there is neither."""
    rows = list(items)
    standalone = sorted((i for i in rows if i.item_role == "standalone"), key=_sku)
    if standalone:
        return standalone[0]
    children = sorted((i for i in rows if i.item_role == "child"), key=_sku)
    with_asin = [i for i in children if i.external_id]
    if with_asin:
        return with_asin[0]
    return children[0] if children else None


def _sku(item: AnchorCandidate) -> str:
    return item.seller_sku


def target_product_type(anchor_type: str | None, template_type: str | None) -> str | None:
    """The anchor ASIN's product type, else the template's (a draft), else None."""
    for value in (anchor_type, template_type):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def build_query(
    clusters: Sequence[Mapping[str, Any]] | None,
    search_terms: Sequence[object] | None,
    title: str | None,
    facts: Sequence[str] = (),
) -> tuple[str, ...]:
    """At most 3 terms (each one the keyword search takes, `_pieces`): the listing's search terms,
    else the product's own facts, else the primary cluster's high and medium terms, else the
    title's words (the first source that gives any term wins)."""
    primary: list[object] = []
    for cluster in clusters or ():
        if not isinstance(cluster, Mapping) or cluster.get("kind") != PRIMARY_CLUSTER:
            continue
        terms = cluster.get("terms")
        for term in terms if isinstance(terms, list) else ():
            if isinstance(term, Mapping) and term.get("relevance") in QUERY_RELEVANCE:
                primary.append(term.get("term"))
    words: list[object] = list(title.split()) if isinstance(title, str) else []
    for source in (list(search_terms or ()), list(facts), primary, words):
        picked = _terms(source)
        if picked:
            return picked
    return ()


def _pieces(value: object) -> list[str]:
    """`value` as keyword-search terms: split at commas (the client sends keywords comma-joined,
    so it refuses one with a comma), unprintable characters out, each capped at
    `QUERY_TERM_MAX`; blank pieces dropped."""
    text = clean_market_text(value, TEXT_MAX)
    if text is None:
        return []
    out: list[str] = []
    for part in text.split(","):
        kept = clean_market_text("".join(ch for ch in part if ch.isprintable()), QUERY_TERM_MAX)
        if kept is not None:
            out.append(kept)
    return out


def _terms(values: Iterable[object]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        for text in _pieces(value):
            key = keyword_key(text)
            if key in seen:
                continue
            seen.add(key)
            out.append(text)
            if len(out) == MAX_QUERY_TERMS:
                return tuple(out)
    return tuple(out)


@dataclass(frozen=True, slots=True)
class Selection:
    items: tuple[CatalogItemRead, ...]
    cannot_measure: tuple[CannotMeasure, ...] = ()
    # the other sizes of each item, in the order of `items` (only with the product's own facts)
    spares: tuple[tuple[CatalogItemRead, ...], ...] = ()


def select_comparables(
    candidates: Iterable[CatalogItemRead],
    *,
    own_asins: Iterable[str | None],
    own_brand: str | None,
    product_type: str | None,
    own_facts: TitleFacts | None = None,
) -> Selection:
    """At most 10 other sellers' products of the same product type: the most similar to
    `own_facts` first, each product once; without `own_facts`, best sales rank first."""
    if product_type is None:
        return Selection((), ("product_type",))
    mine = {a for a in own_asins if a}
    own = brand_key(own_brand)
    kept: list[CatalogItemRead] = []
    for item in candidates:
        if item.title is None or item.product_type != product_type or item.asin in mine:
            continue
        if own is not None and brand_key(item.brand) == own:
            continue
        kept.append(item)
    if own_facts is not None:
        products = closest(kept, own_facts)[:MAX_COMPARABLES]
        return Selection(tuple(p[0] for p in products), spares=tuple(p[1:] for p in products))
    kept.sort(key=rank_order)
    out: list[CatalogItemRead] = []
    seen: set[str] = set()
    for item in kept:
        if item.asin in seen:
            continue
        seen.add(item.asin)
        out.append(item)
        if len(out) == MAX_COMPARABLES:
            break
    return Selection(tuple(out))


@dataclass(frozen=True, slots=True)
class PriceRange:
    min: MarketAmount
    median: MarketAmount
    max: MarketAmount


@dataclass(frozen=True, slots=True)
class PricePosition(PriceRange):
    own: PricePlace


def _in_order(prices: Iterable[MarketAmount], currency: str) -> list[MarketAmount]:
    return sorted(
        (p for p in prices if p.currency == currency),
        key=lambda p: (Decimal(p.amount), p.amount),
    )


def price_range(prices: Iterable[MarketAmount | None], *, currency: str) -> PriceRange | None:
    """The plain min, median and max of the prices in `currency`; None with fewer than
    `MIN_PRICED`. An even count gives the lower middle price (module docstring)."""
    priced = _in_order((p for p in prices if p is not None), currency)
    if len(priced) < MIN_PRICED:
        return None
    return PriceRange(priced[0], priced[(len(priced) - 1) // 2], priced[-1])


def price_position(
    own: MarketAmount | None,
    prices: Iterable[MarketAmount | None],
    *,
    currency: str,
) -> tuple[PricePosition | None, tuple[CannotMeasure, ...]]:
    """The plain min, median and max of the prices in `currency` and the own price's place (or
    None), with every reason that applies. `currency` is listed whenever a price was left out
    for being in another currency, even beside a position."""
    given = [p for p in prices if p is not None]
    priced = _in_order(given, currency)
    foreign = len(priced) < len(given) or (own is not None and own.currency != currency)
    found: list[CannotMeasure] = []
    if own is None:
        found.append("price")
    if foreign:
        found.append("currency")
    if len(priced) < MIN_PRICED:
        found.append("too_few_prices")
    reasons = tuple(found)
    found_range = price_range(priced, currency=currency)
    if own is None or own.currency != currency or found_range is None:
        return None, reasons
    low, high = found_range.min, found_range.max
    value = Decimal(own.amount)
    if value < Decimal(low.amount):
        place: PricePlace = "below"
    elif value > Decimal(high.amount):
        place = "above"
    else:
        place = "within"
    return PricePosition(low, found_range.median, high, place), reasons
