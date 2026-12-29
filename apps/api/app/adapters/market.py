"""The neutral market reads (v2-6 W3CA-19; CODE-PLAN T12, CD1, CD3, B12).

An adapter turns what a marketplace answers for a catalog item or a competitive price into these
types; the competitor logic and the refresh job use only them, so none of them names a
marketplace field (invariant 4). Stdlib only, as `app.adapters.snapshots`: the pure market-data
services may import it (`.importlinter` `market-data-pure` forbids the marketplace modules, not
this one).

The DTOs carry only what the frozen competitor models store (`app/api/v1/schemas/competitors.py`,
W3CA-07): no seller id, offer id or SKU ever reaches them, and every third-party text is cleaned
and cut to the same caps. Their caps and reason names are pinned equal to the models' by test.

- `MarketAmount {amount, currency}`: a price exactly as the marketplace gave it. `amount` is the
  marketplace's own decimal text (no sign, no exponent, at most 12 integer digits and 6
  decimals) and `currency` an ISO 4217 code. Nothing is converted, rounded or turned into minor
  units until the money question (A3a) is answered. `market_amount(value, currency)` builds one
  from a parsed `Decimal` or `int`, or answers None (a float, a bool, a negative, a non-finite,
  an exponent or an over-precise value is no amount: it is never rewritten to fit).
- `CatalogItemRead {asin, title, brand, product_type, browse_node, sales_rank, attributes,
  cannot_measure, parent_asin}`: one catalog item. `cannot_measure` names `product_type` or
  `sales_rank` when the marketplace gave none. `parent_asin` is the product family the item is a
  size or colour of, when the marketplace says so: it joins found items and is never stored.
  `attributes` holds what a found item says of itself, (name, value) pairs with the names of
  `FACT_NAMES`: a missing one is not known.
- `PriceRead {asin, price, cannot_measure}`: one item's competitive price. No price is
  `cannot_measure: price`; a price in another currency than the listing's is kept as given with
  `cannot_measure: currency` (never compared).
- `MarketRead[T] {value, reason}` (W3CA-20): what an adapter's market-read method answers.
  Either a value (`reason` None), or no value and the one reason it could not be read:
  `marketplace_unsupported` (the capability cell is not usable: access `no`, status
  `unsupported` or no cell), `marketplace_access_pending` (its access is `role_pending`, or the
  marketplace refused a catalog read for the account's role) or `pricing_role_missing` (the
  marketplace refused the price read for the account's role). The gate is decided before any
  network call; the two role refusals are the call's 403 after the fresh token.
- `clean_market_text(value, cap)`: NFC, control and format characters (a bidi override, a bell)
  removed, whitespace runs folded to one space, trimmed and cut to `cap`; None when blank.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Final, Literal

__all__ = [
    "ASIN_PATTERN",
    "FACT_NAMES",
    "MAX_ATTRIBUTES",
    "NAME_MAX",
    "PRODUCT_TYPE_MAX",
    "TEXT_MAX",
    "TITLE_MAX",
    "CannotMeasure",
    "CatalogItemRead",
    "MarketAmount",
    "MarketRead",
    "MarketReadReason",
    "PriceRead",
    "clean_market_text",
    "market_amount",
]

# the caps of app/api/v1/schemas/competitors.py (pinned equal by test)
TITLE_MAX: Final = 500
TEXT_MAX: Final = 200
NAME_MAX: Final = 100
PRODUCT_TYPE_MAX: Final = 64
MAX_ATTRIBUTES: Final = 20
# what `CatalogItemRead.attributes` may say of a found item (V2 week 2 T20), each at most once
FACT_NAMES: Final = (
    "gender",
    "fit",
    "fabric",
    "sleeve",
    "pattern",
    "gsm",
    "neck",
    "color",
    "image_count",
)
ASIN_PATTERN: Final = re.compile(r"[A-Z0-9]{10}", re.ASCII)
AMOUNT_PATTERN: Final = re.compile(r"(0|[1-9][0-9]{0,11})(\.[0-9]{1,6})?", re.ASCII)
CURRENCY_PATTERN: Final = re.compile(r"[A-Z]{3}", re.ASCII)
_SPACES: Final = re.compile(r"\s+")

# the closed reason list of the competitor models (pinned equal by test)
CannotMeasure = Literal[
    "reviews",
    "ratings",
    "product_type",
    "sales_rank",
    "price",
    "currency",
    "too_few_prices",
    "pricing_role_missing",
    "marketplace_unsupported",
    "marketplace_access_pending",
]


MarketReadReason = Literal[
    "marketplace_unsupported", "marketplace_access_pending", "pricing_role_missing"
]


@dataclass(frozen=True, slots=True)
class MarketAmount:
    amount: str
    currency: str

    def __post_init__(self) -> None:
        if not isinstance(self.amount, str) or not AMOUNT_PATTERN.fullmatch(self.amount):
            raise ValueError("refused amount text")
        if not isinstance(self.currency, str) or not CURRENCY_PATTERN.fullmatch(self.currency):
            raise ValueError("refused currency")


def market_amount(value: object, currency: object) -> MarketAmount | None:
    """`value` (a parsed `Decimal` or `int`) and `currency` as a `MarketAmount`, its text the
    value's own (`Decimal("499.50")` -> `"499.50"`), or None. A float has already lost the
    marketplace's text, so it is refused, as are bools and anything the text pattern refuses."""
    if isinstance(value, bool) or not isinstance(value, Decimal | int):
        return None
    if not isinstance(currency, str) or not CURRENCY_PATTERN.fullmatch(currency):
        return None
    if isinstance(value, Decimal) and not value.is_finite():
        return None
    text = str(value)
    if not AMOUNT_PATTERN.fullmatch(text):
        return None
    return MarketAmount(text, currency)


def clean_market_text(value: object, cap: int) -> str | None:
    """Third-party text made safe to store and show, or None when nothing is left."""
    if not isinstance(value, str):
        return None
    text = unicodedata.normalize("NFC", value)
    text = "".join(ch for ch in text if unicodedata.category(ch) not in ("Cc", "Cf", "Cs"))
    text = _SPACES.sub(" ", text).strip()
    return text[:cap].rstrip() or None


@dataclass(frozen=True, slots=True)
class CatalogItemRead:
    asin: str
    title: str | None
    brand: str | None = None
    product_type: str | None = None
    browse_node: str | None = None
    sales_rank: int | None = None
    attributes: tuple[tuple[str, str], ...] = ()
    cannot_measure: tuple[CannotMeasure, ...] = field(default=())
    parent_asin: str | None = None

    def __post_init__(self) -> None:
        if not ASIN_PATTERN.fullmatch(self.asin):
            raise ValueError("refused ASIN")
        if self.parent_asin is not None and not ASIN_PATTERN.fullmatch(self.parent_asin):
            raise ValueError("refused parent ASIN")
        if len(self.attributes) > MAX_ATTRIBUTES:
            raise ValueError("too many attributes")


@dataclass(frozen=True, slots=True)
class PriceRead:
    asin: str
    price: MarketAmount | None
    cannot_measure: tuple[CannotMeasure, ...] = field(default=())

    def __post_init__(self) -> None:
        if not ASIN_PATTERN.fullmatch(self.asin):
            raise ValueError("refused ASIN")


@dataclass(frozen=True, slots=True)
class MarketRead[T]:
    """A market read's value, or None and the reason it was not read (never both)."""

    value: T | None = None
    reason: MarketReadReason | None = None

    def __post_init__(self) -> None:
        if (self.value is None) == (self.reason is None):
            raise ValueError("a market read has a value or a reason, not both or neither")
