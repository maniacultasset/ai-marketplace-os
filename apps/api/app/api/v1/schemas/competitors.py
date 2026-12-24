"""The v2-6 competitor API models (W3CA-07; frozen for Week 3).

- `MarketAmount {amount, currency}`: a price exactly as the marketplace gave it. `amount` is
  decimal text (no sign, no exponent, at most 6 decimals) and `currency` an ISO 4217 code. Until
  the money question (A3a) is answered nothing is converted, rounded or turned into paise, so a
  non-INR amount is kept as given and the logic reports `cannot_measure: currency`.
- `ComparableItem {asin, title, brand?, product_type?, sales_rank?, browse_node?, price?,
  attributes[], cannot_measure[]}`: one comparable product (or the seller's own, as `own`). It
  carries no seller id, offer id or SKU: those never leave the reader.
- `PricePositionOut {min, median, max, own}`: the plain min/median/max of the comparables'
  prices and where the seller's own price sits (`below`, `within`, `above`). No band, no fee.
  All three use one currency and hold min <= median <= max (compared as Decimal, text kept).
- `ComparableSetOut {id, fetched_at, anchor_asin?, query[], own?, items[] (max 10), pricing,
  partial, price_position?, cannot_measure[]}`: one stored refresh. No `price_position` when
  `pricing` is `role_missing` (every comparable price comes from the Pricing role). `items` never
  repeat an ASIN and never hold `own.asin` or `anchor_asin` (the anchor is the seller's own item).
- `CompetitorsOut {listing_id, comparables?, cannot_measure[], last_refresh?}`: the listing's
  latest set, or null before the first refresh.
- `CompetitorRefreshOut {job_id, status, stopped?, finished_at?}`: the listing's newest refresh, so
  a client never calls a stopped or cancelled one finished.

Every model refuses unknown keys. Third-party text is capped (title 500, product type 64, other
text 200, at most 20 attributes with unique names). `cannot_measure` is a closed list: a member added later is a MAJOR change
(RULES §11). There is no gaps field (Q14: later, as a nullable expand).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Final, Literal, Self, get_args
from uuid import UUID

from mkos_schemas.base import NonBlankStr, WireModel
from mkos_schemas.enums import JobState
from pydantic import AfterValidator, AwareDatetime, ConfigDict, Field, model_validator

__all__ = [
    "MAX_ATTRIBUTES",
    "MAX_COMPARABLES",
    "MAX_QUERY_TERMS",
    "PRODUCT_TYPE_MAX",
    "TEXT_MAX",
    "TITLE_MAX",
    "CannotMeasure",
    "ComparableAttribute",
    "ComparableItem",
    "ComparableSetOut",
    "CompetitorRefreshOut",
    "CompetitorsOut",
    "MarketAmount",
    "PricePositionOut",
    "PricingState",
]

MAX_COMPARABLES: Final = 10
MAX_QUERY_TERMS: Final = 3
MAX_ATTRIBUTES: Final = 20
TITLE_MAX: Final = 500
TEXT_MAX: Final = 200
NAME_MAX: Final = 100
# Amazon product types fit `^[A-Z0-9_]{1,64}$` (amazon/constants.py PRODUCT_TYPE_PATTERN), which
# also fits the engine's ComparableRef cap (100), so a stored value can always be passed on.
PRODUCT_TYPE_MAX: Final = 64

# Why a value could not be measured. `reviews` and `ratings` are always listed (no scraping);
# `product_type`: the anchor's product type is unknown, so the same-type filter was not applied;
# `sales_rank` / `price`: the marketplace gave none for the item; `currency`: a price is not in
# the listing's currency (kept as given, not compared); `too_few_prices`: fewer than 2 priced
# comparables, so no position; `pricing_role_missing`: the account did not grant the pricing
# read; `marketplace_unsupported`: the needed capability (`catalog_search` or `read_offer`) has
# access `no` or status `unsupported`; `marketplace_access_pending`: its access is `role_pending`
# (the same split as `unsupported_reason` in adapters/capabilities.py), or the marketplace refused
# a catalog read for the account's role.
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
PricingState = Literal["ok", "partial", "role_missing"]
PricePlace = Literal["below", "within", "above"]

Asin = Annotated[str, Field(pattern=r"^[A-Z0-9]{10}$")]
Title = Annotated[NonBlankStr, Field(max_length=TITLE_MAX)]
Text = Annotated[NonBlankStr, Field(max_length=TEXT_MAX)]
QueryTerm = Annotated[NonBlankStr, Field(max_length=TEXT_MAX)]


def _unique(values: list[str]) -> list[str]:
    if len(values) != len(set(values)):
        raise ValueError("values must be unique")
    return values


Reasons = Annotated[
    list[CannotMeasure],
    Field(max_length=len(get_args(CannotMeasure))),
    AfterValidator(_unique),
]


class _Out(WireModel):
    model_config = ConfigDict(extra="forbid")


class MarketAmount(_Out):
    amount: Annotated[str, Field(pattern=r"^(0|[1-9][0-9]{0,11})(\.[0-9]{1,6})?$")]
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class ComparableAttribute(_Out):
    name: Annotated[NonBlankStr, Field(max_length=NAME_MAX)]
    value: Text


class ComparableItem(_Out):
    asin: Asin
    title: Title
    brand: Text | None = None
    product_type: Annotated[NonBlankStr, Field(max_length=PRODUCT_TYPE_MAX)] | None = None
    sales_rank: Annotated[int, Field(ge=1)] | None = None
    browse_node: Text | None = None
    price: MarketAmount | None = None
    attributes: Annotated[list[ComparableAttribute], Field(max_length=MAX_ATTRIBUTES)] = Field(
        default_factory=list
    )
    cannot_measure: Reasons = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_attribute_names(self) -> Self:
        # Exact names: the engine's ComparableRef takes them as a name -> value map.
        names = [attribute.name for attribute in self.attributes]
        if len(names) != len(set(names)):
            raise ValueError("attribute names must be unique")
        return self


class PricePositionOut(_Out):
    min: MarketAmount
    median: MarketAmount
    max: MarketAmount
    own: PricePlace

    @model_validator(mode="after")
    def _one_currency_in_order(self) -> Self:
        if len({self.min.currency, self.median.currency, self.max.currency}) != 1:
            raise ValueError("min, median and max must use one currency")
        # Compared as Decimal only; the stored text is never rewritten (A3a).
        if not Decimal(self.min.amount) <= Decimal(self.median.amount) <= Decimal(self.max.amount):
            raise ValueError("price_position must satisfy min <= median <= max")
        return self


class ComparableSetOut(_Out):
    id: UUID
    fetched_at: AwareDatetime
    anchor_asin: Asin | None = None
    query: Annotated[list[QueryTerm], Field(max_length=MAX_QUERY_TERMS)] = Field(
        default_factory=list
    )
    own: ComparableItem | None = None
    items: Annotated[list[ComparableItem], Field(max_length=MAX_COMPARABLES)] = Field(
        default_factory=list
    )
    pricing: PricingState = Field(
        description=(
            "`role_missing`: Amazon refused the price read for this account, so no prices are "
            "shown. Connecting the same Amazon account again may help: it can be done while the "
            "account is still active, and a new refresh is not held for the long wait. "
            "`partial`: some prices could not be read."
        )
    )
    partial: bool
    price_position: PricePositionOut | None = None
    cannot_measure: Reasons = Field(default_factory=list)

    @model_validator(mode="after")
    def _no_position_without_the_pricing_role(self) -> Self:
        if self.pricing == "role_missing" and self.price_position is not None:
            raise ValueError("no price_position when the pricing role is missing")
        return self

    @model_validator(mode="after")
    def _items_are_other_products_once(self) -> Self:
        asins = [item.asin for item in self.items]
        if len(asins) != len(set(asins)):
            raise ValueError("items must not repeat an ASIN")
        own = {a for a in (self.anchor_asin, self.own.asin if self.own else None) if a}
        if own & set(asins):
            raise ValueError("items must not hold the seller's own or anchor ASIN")
        return self


class CompetitorRefreshOut(_Out):
    job_id: UUID
    status: JobState
    stopped: Literal["no_item", "switch_off"] | None = Field(
        default=None,
        description=(
            "Set on a `succeeded` refresh that read nothing, so `comparables` is an earlier set "
            "or null. `no_item`: the listing has no item on Amazon yet. `switch_off`: competitor "
            "reads were turned off."
        ),
    )
    finished_at: AwareDatetime | None = None


class CompetitorsOut(_Out):
    listing_id: UUID
    comparables: ComparableSetOut | None = None
    cannot_measure: Reasons = Field(default_factory=list)
    last_refresh: CompetitorRefreshOut | None = Field(
        default=None,
        description=(
            "The newest refresh of this listing; null when there was none. After a `cancelled`, "
            "`failed` or `dead_letter` refresh, or one with `stopped` set, `comparables` is still "
            "the earlier set."
        ),
    )
