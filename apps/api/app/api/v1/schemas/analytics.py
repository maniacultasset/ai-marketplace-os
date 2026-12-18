"""Operational analytics (owner step S23; T14: operational metrics only in v1).

`AnalyticsSummary` keeps S3's four headline fields and gains (S23, additive MINOR) the raw
`counts` behind each rate and a `by_marketplace` breakdown. A rate is a share in [0, 1] rounded to
4 places, or null when its denominator is 0 (nothing to rate yet)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal, get_args
from uuid import UUID

from mkos_schemas.agent import AgentName, RunFeature
from mkos_schemas.base import WireModel
from mkos_schemas.enums import Marketplace
from pydantic import Field, model_validator
from pydantic_core import PydanticCustomError

from app.api.v1.schemas.ai_credit import UsdText
from app.core.run_tags import SKU_MAX
from app.core.spend_view import MAX_SPEND_DAYS, SPEND_SKU_LIMIT

Rate = Annotated[float | None, Field(ge=0.0, le=1.0, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0)]


class AnalyticsCounts(WireModel):
    """The counts each rate is computed from, for the range."""

    listings_generated: Count
    approvals: Count
    rejections: Count
    validation_first_pass_passed: Count
    validation_first_pass_total: Count
    publish_succeeded: Count
    publish_failed: Count


class MarketplaceBreakdown(WireModel):
    """The same metrics for one marketplace."""

    marketplace: Marketplace
    listings_generated: Count
    approval_rate: Rate = None
    validation_pass_rate: Rate = None
    publish_success_rate: Rate = None
    counts: AnalyticsCounts


class AnalyticsSummary(WireModel):
    from_: date = Field(alias="from")
    to: date
    listings_generated: Annotated[int, Field(ge=0)]
    approval_rate: Rate = None
    validation_pass_rate: Rate = None
    publish_success_rate: Rate = None
    counts: AnalyticsCounts | None = None
    by_marketplace: Annotated[list[MarketplaceBreakdown] | None, Field(max_length=2)] = None

    @model_validator(mode="after")
    def _range(self) -> AnalyticsSummary:
        if self.from_ > self.to:
            raise PydanticCustomError("mkos_invalid", "'from' must not be after 'to'.")
        return self


# ---- SI14: the quality dashboard (BE-13) ----


class QualityMarket(WireModel):
    marketplace: Marketplace
    listings_generated: Count
    first_pass_rate: Rate = None
    blocked_rate: Rate = None
    edit_rate: Rate = None
    cost_usd: Annotated[float, Field(ge=0.0, allow_inf_nan=False)]
    cost_per_listing_usd: Annotated[float | None, Field(ge=0.0, allow_inf_nan=False)] = None


class EditedField(WireModel):
    path: Annotated[str, Field(max_length=192)]
    count: Count


class QualityTenant(WireModel):
    """Platform view only: ids and counts, never a name or any text."""

    tenant_id: UUID
    listings_generated: Count
    first_pass_rate: Rate = None
    blocked_rate: Rate = None
    edit_rate: Rate = None
    cost_usd: Annotated[float, Field(ge=0.0, allow_inf_nan=False)]


# ---- W3 SPEND-11: the cost per listing-health scan on the platform quality read ----

ScanCostReason = Literal["manual", "bulk", "monitor", "fix_verify", "creation_gate"]
SCAN_COST_ROWS = 4  # manual, bulk, monitor, fix_verify (rollup.SCAN_COST_REASONS; pinned in a test)


class ScanCostRowOut(WireModel):
    """One scan reason's cost over the range: counts and money only, never a tenant or any text.
    `scans` counts succeeded scans (reused ones included), `reused` the succeeded scans that
    reused an earlier result, `failed` the failed ones. `per_scan_usd` = spend / scans,
    `per_engine_scan_usd` = spend / (scans - reused); null when the divisor is 0."""

    reason: ScanCostReason | None = Field(
        default=None, description="The scan reason; null on the total row."
    )
    scans: Count
    reused: Count
    failed: Count
    spend_usd: UsdText
    per_scan_usd: UsdText | None = None
    per_engine_scan_usd: UsdText | None = None


class ScanCostOut(WireModel):
    """The AI cost per listing-health scan across every tenant: one row per reason (`manual`,
    `bulk`, `monitor`, `fix_verify`), their `total`, and the creation gate on its own line
    (`gate`, billed inside the listing generation, so outside the total)."""

    rows: Annotated[list[ScanCostRowOut], Field(max_length=SCAN_COST_ROWS)]
    gate: ScanCostRowOut | None = None
    total: ScanCostRowOut


class QualitySummary(WireModel):
    """First-pass rate (approved with no correction and no edit), blocked rate (reached `blocked`
    in the range, by the worker or a user), edit rate (approved after a person edited it) and the
    model cost per generated listing. A rate is null when nothing was generated or approved yet.
    The cost counts the generation runs of the listings; classify and column-map runs have no
    listing and are not included."""

    from_: date = Field(alias="from")
    to: date
    listings_generated: Count
    first_pass_rate: Rate = None
    blocked_rate: Rate = None
    edit_rate: Rate = None
    cost_per_listing_usd: Annotated[float | None, Field(ge=0.0, allow_inf_nan=False)] = None
    by_marketplace: Annotated[list[QualityMarket], Field(max_length=2)] = Field(
        default_factory=list
    )
    edited_fields: Annotated[list[EditedField], Field(max_length=20)] = Field(default_factory=list)
    by_tenant: Annotated[list[QualityTenant] | None, Field(max_length=200)] = None
    scan_cost: ScanCostOut | None = Field(
        default=None,
        description=(
            "Platform admins only (`/admin/quality`): the AI cost per listing-health scan of every "
            "tenant over the range, even when one tenant is asked for. Null on "
            "`/analytics/quality`, and null when the range starts 90 or more days back (scan "
            "jobs are purged then, so the figures would read low)."
        ),
    )

    @model_validator(mode="after")
    def _range(self) -> QualitySummary:
        if self.from_ > self.to:
            raise PydanticCustomError("mkos_invalid", "'from' must not be after 'to'.")
        return self


# ---- W3 SPEND: the brand's own AI spend view (decision 18(a)) ----
#
# `brand` is the brand's drafting spend only (the kill switch's `tenant_state`), `scans` is its
# listing-health scan spend against the scan cap of its own, and `total` is the two added. Every
# figure is this brand's: no key names the platform, the global cap, the AI credit or another
# tenant (tests/unit/test_ai_spend_models.py pins every key). Money is a 6-place USD string.

NextGeneration = Literal["allowed", "brand_cap", "platform_cap", "paused"]


class AiSpendCap(WireModel):
    """Today's (UTC) spend against one of the brand's daily caps."""

    spent_usd: UsdText | None = Field(
        default=None,
        description="Recorded spend; null when only the total with reservations is known.",
    )
    reserved_usd: UsdText | None = Field(
        default=None,
        description="Held by running jobs; null when only the total with reservations is known.",
    )
    used_usd: UsdText = Field(
        description=(
            "Spend plus the open reservations of running jobs, the figure the cap is checked "
            "against. It can fall when a job finishes and gives back what it did not spend."
        )
    )
    cap_usd: UsdText
    remaining_usd: UsdText = Field(description="The cap minus `used_usd`, never below 0.")
    reached: bool = Field(description="`used_usd` is at or above the cap.")


class AiSpendTotal(WireModel):
    """Today's whole AI spend of the brand: drafting and scans together."""

    used_usd: UsdText = Field(
        description="`brand.used_usd` + `scans.used_usd`. There is no cap on the sum itself."
    )


class AiSpendDay(WireModel):
    """One UTC day's recorded spend, split in two parts that never overlap."""

    day: date
    drafting_spent_usd: UsdText = Field(description="Spend outside listing-health scans.")
    scan_spent_usd: UsdText = Field(description="Spend of the brand's listing-health scans.")


class AiSpendAgent(WireModel):
    """One agent's recorded spend over the range, split as the days are."""

    agent_name: AgentName
    drafting_spent_usd: UsdText
    scan_spent_usd: UsdText
    calls: Count


class AiSpendGroup(WireModel):
    """One line of a breakdown: recorded spend and model calls over the range."""

    spent_usd: UsdText
    calls: Count


class AiSpendFeature(AiSpendGroup):
    feature: RunFeature | None = Field(description="Null: calls recorded with no feature.")


class AiSpendMarketplace(AiSpendGroup):
    marketplace: Marketplace | None = Field(description="Null: calls recorded with no marketplace.")


class AiSpendSku(AiSpendGroup):
    sku: Annotated[str, Field(min_length=1, max_length=SKU_MAX)] | None = Field(
        description="Null: calls recorded with no SKU."
    )


class AiSpendSkuOther(AiSpendGroup):
    """The SKUs past the listed ones, folded into one line."""

    skus: Annotated[int, Field(ge=1)] = Field(description="How many SKUs are folded in.")


class AiSpendSkus(WireModel):
    rows: Annotated[list[AiSpendSku], Field(max_length=SPEND_SKU_LIMIT + 1)] = Field(
        description=(
            f"The {SPEND_SKU_LIMIT} SKUs with the highest spend, highest first, plus the line "
            "with no SKU when there is one."
        )
    )
    other: AiSpendSkuOther | None = Field(
        default=None, description="Every further SKU in one line; null when none is left over."
    )


class AiSpendOut(WireModel):
    """The brand's own AI spend: today against its daily caps, and the range day by day and
    broken down. Figures are this brand's only; nothing about the service as a whole."""

    from_: date = Field(alias="from")
    to: date
    day: date = Field(description="Today (UTC), the day `brand`, `scans` and `total` cover.")
    resets_at: datetime = Field(description="The next UTC midnight (05:30 IST), when caps reset.")
    brand: AiSpendCap = Field(
        description=(
            "The brand's drafting spend against its daily cap. Listing-health scan spend is not "
            "in it."
        )
    )
    scans: AiSpendCap = Field(
        description=(
            "Listing-health scan spend against the brand's own daily scan cap, apart from the "
            "drafting cap. Shown even while Listing Health is off for the brand."
        )
    )
    total: AiSpendTotal = Field(
        description="`brand` plus `scans`: the brand's whole AI spend today, with no cap of its own."
    )
    scan_enabled: bool = Field(description="Listing Health is on for the brand.")
    next_generation: NextGeneration = Field(
        description=(
            "Whether one more listing generation would start now: `brand_cap` or `platform_cap` "
            "when a daily cap would be passed, `paused` while AI is paused. It can be "
            "`brand_cap` while `brand.reached` is false: less than one generation's hold is left."
        )
    )
    days: Annotated[list[AiSpendDay], Field(max_length=MAX_SPEND_DAYS)] = Field(
        description="Each UTC day of the range, oldest first, zero when nothing was spent."
    )
    by_agent: Annotated[list[AiSpendAgent], Field(max_length=len(get_args(AgentName)))] = Field(
        description="The range's spend per agent, highest first."
    )
    by_feature: Annotated[list[AiSpendFeature], Field(max_length=len(get_args(RunFeature)) + 1)] = (
        Field(description="The range's spend per feature, highest first.")
    )
    by_marketplace: Annotated[list[AiSpendMarketplace], Field(max_length=len(Marketplace) + 1)] = (
        Field(description="The range's spend per marketplace, highest first.")
    )
    by_sku: AiSpendSkus = Field(description="The range's spend per SKU.")

    @model_validator(mode="after")
    def _range(self) -> AiSpendOut:
        if self.from_ > self.to:
            raise PydanticCustomError("mkos_invalid", "'from' must not be after 'to'.")
        return self
