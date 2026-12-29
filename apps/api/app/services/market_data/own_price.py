"""The own price a stored research used (V2 Week 2, T10; `comparables.own_price`, 0054), pure.

One shape, written and read here only: `{amount, currency, source, at}`. `amount` is the price text
exactly as given, `source` says where it came from and `at` when it was read or saved (UTC, ISO
8601). It has a column of its own: the answer models refuse an unknown key inside the stored `own`
and `items`, also in an older image after a way back.

`source` is plain text, not a closed list, so a later one still reads. Values now:
- `amazon_listing` (`OWN_FROM_AMAZON`): the seller's own live offer on Amazon;
- `kuinn` (`OWN_FROM_KUINN`): the price saved on the product in Kuinn. It may have come from Amazon
  first (a product brought in), so it does not mean that a person typed it.

`stored_own_price` gives the value for the column (None: SQL NULL). `read_own_price` gives None for
anything it cannot read whole: a source or a time is never guessed.

`saved_price(product, currency)` is the price saved on one product row, with the time of its own
fact (`provenance.selling_price.updated_at`). Without a readable one it is the row's `updated_at`:
the price is at least as old as that, and never newer.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from app.adapters.market import MarketAmount, market_amount

__all__ = [
    "OWN_FROM_AMAZON",
    "OWN_FROM_KUINN",
    "SOURCE_MAX",
    "OwnPrice",
    "read_own_price",
    "saved_price",
    "stored_own_price",
]

OWN_FROM_AMAZON: Final = "amazon_listing"
OWN_FROM_KUINN: Final = "kuinn"
SOURCE_MAX: Final = 64
PRICE_FACT: Final = "selling_price"


@dataclass(frozen=True, slots=True)
class OwnPrice:
    price: MarketAmount
    source: str
    at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("an own price names its source")
        if len(self.source) > SOURCE_MAX:
            raise ValueError(f"the source has at most {SOURCE_MAX} characters")
        if not isinstance(self.at, datetime) or self.at.utcoffset() is None:
            raise ValueError("an own price has a time with its zone")


def stored_own_price(own: OwnPrice | None) -> dict[str, str] | None:
    if own is None:
        return None
    return {
        "amount": own.price.amount,
        "currency": own.price.currency,
        "source": own.source,
        "at": own.at.astimezone(UTC).isoformat(),
    }


def read_own_price(value: object) -> OwnPrice | None:
    if not isinstance(value, Mapping):
        return None
    given: Mapping[str, Any] = value
    try:
        return OwnPrice(
            MarketAmount(given["amount"], given["currency"]),
            given["source"],
            datetime.fromisoformat(given["at"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def saved_price(product: Any, currency: str | None) -> OwnPrice | None:
    """The selling price saved on `product` (its row, or None), or None for no price."""
    price = market_amount(getattr(product, "selling_price", None), currency)
    if price is None:
        return None
    fact = (getattr(product, "provenance", None) or {}).get(PRICE_FACT)
    at = _time(fact.get("updated_at")) if isinstance(fact, Mapping) else None
    return OwnPrice(price, OWN_FROM_KUINN, at or product.updated_at)


def _time(value: object) -> datetime | None:
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return at if at is not None and at.utcoffset() is not None else None
