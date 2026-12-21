"""The v2-6 profit and fee-table API models (W4-P1, PROFIT-04). Provisional: the fee-rule limits
come with PROFIT-B1 and the formula with PROFIT-B3, so these shapes may still change before the
3.0.0 tag (Q47: tagged after the fee rules are approved).

Money is integer paise and rates integer basis points (Q1; 10,000 bps = 100 %). Every money and
rate field is a strict JSON integer: `1.5`, `"1"` and `true` are refused. No fee, rate, GST or
price limit is set here. The only bounds are the definition of 100 % and the 12 rupee digits that
`services/market_data/money.py` accepts. An unknown amount is null, never 0.

- `ProfitIn`: a price to check. Either `listing_id`, or `marketplace` with `category` (exactly one
  of the two forms).
- `ProfitOut`: the answer. `fee_source` `none` (no fee table entered yet) carries the warning
  `fees_not_set`, no fees and no fee-dependent amount (Q47).
- `FeeRules`: one fee table's rules: referral percent slabs, closing fee slabs, a fixed fee and the
  GST on fees. Slab bounds go up strictly and only the last slab is open (`up_to_paise` null).
- `FeeTableOut`, `FeeTableListOut`, `FeeTableIn`: a brand's own fee table per marketplace and
  category (Q37: tenant-owned, nothing seeded). An unset pair reads `not_set`, version 0, no rules.
"""

from __future__ import annotations

from itertools import pairwise
from typing import Annotated, Final, Literal, get_args
from uuid import UUID

from mkos_schemas.base import Slug, StrictModel, WireModel
from mkos_schemas.enums import Marketplace
from pydantic import Field, StrictInt, model_validator

from app.services.market_data.money import MAX_RUPEE_DIGITS, PAISE_PER_RUPEE

__all__ = [
    "BPS_WHOLE",
    "MAX_PAISE",
    "MAX_SLABS",
    "FeeBreakdownOut",
    "FeeRules",
    "FeeSource",
    "FeeTableIn",
    "FeeTableListOut",
    "FeeTableOut",
    "FeeTableSource",
    "FixedSlab",
    "PercentSlab",
    "ProfitIn",
    "ProfitOut",
    "ProfitReason",
    "ProfitWarning",
]

BPS_WHOLE: Final = 10_000
"""100 % in basis points: a definition, not a rate."""
MAX_PAISE: Final = 10**MAX_RUPEE_DIGITS * PAISE_PER_RUPEE - 1
"""The largest amount `to_paise` accepts (12 rupee digits). A representation cap, not a price
limit: a business maximum price waits on PROFIT-B1."""
MAX_SLABS: Final = 10
"""Slabs per fee kind (v2-6 D10): a size cap on the rules, not a fee value."""

Paise = Annotated[StrictInt, Field(ge=0, le=MAX_PAISE)]
PricePaise = Annotated[StrictInt, Field(ge=1, le=MAX_PAISE)]
ShareBps = Annotated[StrictInt, Field(ge=0, le=BPS_WHOLE)]

# `amazon_estimate` is in the vocabulary (a member added later is MAJOR, RULES 11) but never
# emitted until the Amazon fee estimate is approved (Q42). Tier A emits only `none`.
FeeSource = Literal["amazon_estimate", "fee_table", "none"]
ProfitReason = Literal["fee_rules_needed", "unreachable"]
ProfitWarning = Literal["fees_not_set", "price_above_mrp", "loss_above_break_even"]
FeeTableSource = Literal["seller", "not_set"]


class PercentSlab(StrictModel):
    """A referral slab: `bps` of the price up to `up_to_paise` (null: no upper bound)."""

    up_to_paise: PricePaise | None = None
    bps: ShareBps


class FixedSlab(StrictModel):
    """A closing fee slab: `paise` for a price up to `up_to_paise` (null: no upper bound)."""

    up_to_paise: PricePaise | None = None
    paise: Paise


def _check_slabs(name: str, bounds: list[int | None]) -> None:
    if bounds[-1] is not None or None in bounds[:-1]:
        raise ValueError(f"{name}: only the last slab is open (up_to_paise null)")
    closed = [b for b in bounds if b is not None]
    if any(lo >= hi for lo, hi in pairwise(closed)):
        raise ValueError(f"{name}: slab bounds must go up strictly")


class FeeRules(StrictModel):
    """One fee table's rules (provisional shape; PROFIT-B1 adds the named limits)."""

    referral: Annotated[list[PercentSlab], Field(min_length=1, max_length=MAX_SLABS)]
    closing: Annotated[list[FixedSlab], Field(min_length=1, max_length=MAX_SLABS)]
    fixed_paise: Paise
    gst_on_fees_bps: ShareBps

    @model_validator(mode="after")
    def _slabs(self) -> FeeRules:
        _check_slabs("referral", [s.up_to_paise for s in self.referral])
        _check_slabs("closing", [s.up_to_paise for s in self.closing])
        return self


class ProfitIn(StrictModel):
    """A price to check: the seller's own costs and rates, and where the fees come from."""

    listing_id: UUID | None = None
    marketplace: Marketplace | None = None
    category: Slug | None = None
    price_paise: PricePaise = Field(description="Selling price including GST, in paise.")
    mrp_paise: PricePaise | None = None
    cost_paise: Paise
    gst_bps: ShareBps = Field(description="The GST rate on the price, in basis points.")
    shipping_paise: Paise
    packaging_paise: Paise
    return_bps: ShareBps
    ad_bps: ShareBps
    target_margin_bps: Annotated[StrictInt, Field(ge=0, lt=BPS_WHOLE)] | None = None

    @model_validator(mode="after")
    def _one_form(self) -> ProfitIn:
        pair = (self.marketplace is not None, self.category is not None)
        if pair[0] != pair[1]:
            raise ValueError("send marketplace and category together")
        if (self.listing_id is not None) == pair[0]:
            raise ValueError("send listing_id, or marketplace with category, not both")
        return self


class FeeBreakdownOut(WireModel):
    """The fees for the price. A line is null when the source gives only a total."""

    referral_paise: StrictInt | None = None
    closing_paise: StrictInt | None = None
    fixed_paise: StrictInt | None = None
    fee_gst_paise: StrictInt | None = None
    total_paise: StrictInt


_FEE_AMOUNTS: Final = (
    "fees",
    "payout_paise",
    "profit_paise",
    "margin_bps",
    "break_even_paise",
    "target_price_paise",
)


class ProfitOut(WireModel):
    """Provisional (Q47). With `fee_source` `none` every fee-dependent field is null and
    `warnings` holds `fees_not_set`: an unknown fee is never read as 0."""

    fee_source: FeeSource
    fee_table_version: Annotated[StrictInt, Field(ge=1)] | None = None
    fees: FeeBreakdownOut | None = None
    payout_paise: StrictInt | None = None
    profit_paise: StrictInt | None = None
    margin_bps: StrictInt | None = None
    break_even_paise: StrictInt | None = None
    target_price_paise: StrictInt | None = None
    reasons: Annotated[list[ProfitReason], Field(max_length=len(get_args(ProfitReason)))] = Field(
        default_factory=list
    )
    warnings: Annotated[list[ProfitWarning], Field(max_length=len(get_args(ProfitWarning)))] = (
        Field(default_factory=list)
    )

    @model_validator(mode="after")
    def _honest_unknown(self) -> ProfitOut:
        if (self.fee_table_version is not None) != (self.fee_source == "fee_table"):
            raise ValueError("fee_table_version comes with fee_source fee_table only")
        if (self.fee_source == "none") != ("fees_not_set" in self.warnings):
            raise ValueError("fees_not_set goes with fee_source none only")
        if self.fee_source == "none" and any(getattr(self, f) is not None for f in _FEE_AMOUNTS):
            raise ValueError("no fee-dependent amount without fees")
        return self


class FeeTableOut(WireModel):
    """A brand's fee table for one marketplace and category. `etag` is the `If-Match` of its
    update. An unset pair reads `source` `not_set`, `version` 0 and no rules."""

    id: UUID
    marketplace: Marketplace
    category: Slug
    source: FeeTableSource
    version: Annotated[StrictInt, Field(ge=0)]
    etag: UUID
    rules: FeeRules | None = None

    @model_validator(mode="after")
    def _set_or_not(self) -> FeeTableOut:
        unset = self.source == "not_set"
        if unset != (self.version == 0) or unset != (self.rules is None):
            raise ValueError("not_set goes with version 0 and no rules, seller with both")
        return self


class FeeTableListOut(WireModel):
    data: list[FeeTableOut] = Field(default_factory=list)


class FeeTableIn(StrictModel):
    """The brand's own rules for one fee table (the whole table, replaced)."""

    rules: FeeRules
