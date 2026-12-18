"""The brand's own AI spend view (W3 SPEND; `GET /analytics/ai-spend`, `AI_SPEND_VIEW_ENABLED`).

`get_ai_spend(tenant_id, user_id, from_, to)` answers the `AiSpendOut` body as plain data (money as
6-place strings) for the caller's tenant only; the router validates it.

The order is fixed, and each step runs only when the one before it passed:
1. the switch: `v2_feature_on("AI_SPEND_VIEW_ENABLED", tenant)` false raises `AiSpendOff` (501 at
   the router) before anything is read, the range included;
2. the range (`spend_range`; `AnalyticsRangeError`, 422 at the router);
3. the per-tenant analytics slot (`inflight`; a third read is `AnalyticsBusyError`, 429);
4. `admit(tenant, now)`, under the 5 s budget, before the unit of work (it opens short sessions
   of its own; inside a unit of work a request would hold two pooled connections);
5. one READ ONLY unit of work under the 5 s budget (`bounded()`), REPEATABLE READ so every read
   sees one snapshot: the caps, the per-day series and the four breakdowns. A statement or
   transaction timeout, or a slow admission, is `AnalyticsBudgetError` (500).

The range part (SPEND-05) is recorded spend only (reservations are not runs) over `from..to`:
- `days`: each UTC day, zero-filled, as `drafting_spent_usd` and `scan_spent_usd` (disjoint);
- `by_agent`, `by_feature`, `by_marketplace`, `by_sku`: the same runs grouped (NULL tag kept as
  null; `by_sku` folds past `SPEND_SKU_LIMIT` into `other`).
Every breakdown sums exactly (raw `Decimal`, before rounding) to the days' total; one that does
not raises `SpendMismatchError` (500), so a body never shows figures that disagree.

Decision 18(a):
- `brand` is the drafting day exactly as the kill switch refuses on (`tenant_state`: spent,
  reserved, the brand's cap override else the default). Scans are not in it.
- `scans` is `health_scan_spend(today)` (the brand's scan jobs' runs plus their open reservations,
  monitor rescans included) against the brand's own scan cap (`scan_cap`: the
  `HEALTH_SCAN_TENANT_DAILY_BUDGET_USD` limit, or the brand's override when lower). That read is one
  sum, so `spent_usd` and `reserved_usd` are null and only `used_usd` is set.
- `total` is `brand.used + scans.used`. It has no cap: no cap governs the sum, and none is made up.
- `next_generation` maps `admit`'s refusal: `credit_exhausted`/`key_invalid` -> `paused`,
  `tenant` -> `brand_cap`, `global` -> `platform_cap`, None -> `allowed`; an unknown value raises.
No platform amount and no other tenant's figure is read into the body.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Final, Literal, get_args
from uuid import UUID

from sqlalchemy.exc import DBAPIError

from app.core.config import get_settings
from app.core.errors import DomainError
from app.core.flags import v2_feature_on
from app.core.spend_view import DEFAULT_SPEND_DAYS, MAX_SPEND_DAYS
from app.repositories.analytics import (
    REQUEST_BUDGET,
    AnalyticsBudgetError,
    AnalyticsRepository,
    _budget_error,
)
from app.repositories.budget import (
    AgentSpendRow,
    BudgetState,
    DaySpendRow,
    SpendTag,
    TagSpend,
    TagSpendRow,
)
from app.repositories.retention import JOB_DAYS
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.ai_credit import Refusal
from app.services.analytics import AnalyticsRangeError, DateRange, inflight, utc_now
from app.services.budget import admit, tenant_state
from app.workers.budget import HealthScanLimits

__all__ = [
    "NEXT_GENERATION",
    "SWITCH",
    "AiSpendOff",
    "CapReads",
    "NextGeneration",
    "RangeReads",
    "SpendMismatchError",
    "get_ai_spend",
    "next_generation",
    "spend_range",
    "usd",
]

SWITCH: Final = "AI_SPEND_VIEW_ENABLED"
USD_QUANTUM: Final = Decimal("0.000001")
ZERO: Final = Decimal("0")
TAGS: Final[tuple[SpendTag, ...]] = ("feature", "marketplace", "sku")

NextGeneration = Literal["allowed", "brand_cap", "platform_cap", "paused"]
NEXT_GENERATION: Final[Mapping[Refusal, NextGeneration]] = MappingProxyType(
    {
        "credit_exhausted": "paused",
        "key_invalid": "paused",
        "tenant": "brand_cap",
        "global": "platform_cap",
    }
)


class AiSpendOff(DomainError):  # noqa: N818 - a refusal, the route answers 501
    """`AI_SPEND_VIEW_ENABLED` is off for the tenant."""

    MESSAGE: Final = "The AI spend view is not switched on for this brand."


class SpendMismatchError(Exception):
    """A breakdown does not sum to the days' total: a bug, never shown to the brand (500)."""


def _seconds(budget: str) -> float:
    """`REQUEST_BUDGET` (`'5s'`, a PostgreSQL interval literal) as seconds for `asyncio`."""
    if not budget.endswith("s") or not budget[:-1].isdigit():
        raise ValueError(f"unexpected request budget {budget!r}")
    return float(budget[:-1])


ADMIT_BUDGET_S: Final = _seconds(REQUEST_BUDGET)


def spend_range(from_: date | None, to: date | None, *, today: date) -> DateRange:
    """The inclusive UTC-day range the view reads. Both absent: the `DEFAULT_SPEND_DAYS` days
    ending today; only `to`: those ending `to`; only `from`: `from` to today. `to` after today,
    `from` after `to`, more than `MAX_SPEND_DAYS` days, or a start `retention.JOB_DAYS` or more
    days back raises `AnalyticsRangeError`. The last is the rule of `rollup.scan_cost_kept`: the
    drafting/scan split keys on the tenant's current `health_scan` job rows, succeeded jobs are
    purged after `JOB_DAYS` (failed ones kept `FAILED_JOB_DAYS`), and the day exactly `JOB_DAYS`
    back is partly purged, so an older succeeded scan's runs would read as drafting spend."""
    given = from_ is not None
    if to is None:
        to = today
    if to > today:
        raise AnalyticsRangeError("to", "'to' must not be after today (UTC).")
    if from_ is None:
        if to < date.min + timedelta(days=DEFAULT_SPEND_DAYS - 1):
            raise AnalyticsRangeError("to", "Date out of range.")
        from_ = to - timedelta(days=DEFAULT_SPEND_DAYS - 1)
    if from_ > to:
        raise AnalyticsRangeError("from", "'from' must not be after 'to'.")
    if (to - from_).days + 1 > MAX_SPEND_DAYS:
        raise AnalyticsRangeError("to", f"The range may span at most {MAX_SPEND_DAYS} days.")
    if from_ <= today - timedelta(days=JOB_DAYS):
        raise AnalyticsRangeError(
            "from" if given else "to",
            f"The range must start fewer than {JOB_DAYS} days before today (UTC).",
        )
    return DateRange(from_, to)


def next_generation(refusal: Refusal | None) -> NextGeneration:
    """`admit`'s answer for the view. An unknown refusal raises: never assume `allowed`."""
    if refusal is None:
        return "allowed"
    if refusal not in get_args(Refusal):
        raise ValueError(f"unknown admission refusal {refusal!r}")
    return NEXT_GENERATION[refusal]


def usd(value: Decimal) -> str:
    """Money on the wire: a 6-place decimal string (`UsdText`)."""
    if not value.is_finite():
        raise ValueError("money must be finite")
    return format(value.quantize(USD_QUANTUM), "f")


def next_midnight(now: datetime) -> datetime:
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return datetime.combine(now.astimezone(UTC).date() + timedelta(days=1), time.min, tzinfo=UTC)


def cap_block(
    *, used: Decimal, cap: Decimal, spent: Decimal | None, reserved: Decimal | None
) -> dict[str, Any]:
    return {
        "spent_usd": None if spent is None else usd(spent),
        "reserved_usd": None if reserved is None else usd(reserved),
        "used_usd": usd(used),
        "cap_usd": usd(cap),
        "remaining_usd": usd(max(cap - used, ZERO)),
        "reached": used >= cap,
    }


@dataclass(frozen=True, slots=True)
class CapReads:
    """Today's reads of the unit of work: the drafting day and the scan day of the brand."""

    brand: BudgetState
    scan_used: Decimal
    scan_cap: Decimal


async def read_caps(uow: TenantUnitOfWork, now: datetime, scan_limit: Decimal) -> CapReads:
    today = now.astimezone(UTC).date()
    brand = await tenant_state(uow, now)
    scan_used = await uow.budget.health_scan_spend(today)
    scan_cap = await uow.budget.scan_cap(scan_limit)
    return CapReads(brand, Decimal(scan_used), Decimal(scan_cap))


def caps_body(
    *,
    now: datetime,
    period: DateRange,
    caps: CapReads,
    scan_enabled: bool,
    refusal: Refusal | None,
) -> dict[str, Any]:
    brand = caps.brand
    return {
        "from": period.start,
        "to": period.end,
        "day": now.astimezone(UTC).date(),
        "resets_at": next_midnight(now),
        "brand": cap_block(
            used=brand.used, cap=brand.cap, spent=brand.spent, reserved=brand.reserved
        ),
        "scans": cap_block(used=caps.scan_used, cap=caps.scan_cap, spent=None, reserved=None),
        "total": {"used_usd": usd(brand.used + caps.scan_used)},
        "scan_enabled": scan_enabled,
        "next_generation": next_generation(refusal),
    }


@dataclass(frozen=True, slots=True)
class RangeReads:
    """The range's reads of the unit of work: recorded spend per day and grouped four ways."""

    days: list[DaySpendRow]
    agents: list[AgentSpendRow]
    tags: dict[SpendTag, TagSpend]


async def read_range(uow: TenantUnitOfWork, period: DateRange) -> RangeReads:
    days = await uow.budget.spend_by_day(period.start, period.end)
    agents = await uow.budget.spend_by_agent(period.start, period.end)
    tags = {tag: await uow.budget.spend_by_tag(tag, period.start, period.end) for tag in TAGS}
    return RangeReads(days, agents, tags)


def check_sums(reads: RangeReads) -> Decimal:
    """The days' whole recorded spend; raises `SpendMismatchError` when a breakdown (or either
    part of `by_agent`) differs from it. Exact `Decimal` sums of `numeric(12,6)`: no tolerance."""
    drafting = sum((d.drafting_spent for d in reads.days), ZERO)
    scan = sum((d.scan_spent for d in reads.days), ZERO)
    whole = drafting + scan
    agents = (
        sum((a.drafting_spent for a in reads.agents), ZERO),
        sum((a.scan_spent for a in reads.agents), ZERO),
    )
    if agents != (drafting, scan):
        raise SpendMismatchError("by_agent does not sum to the days")
    for tag, spend in reads.tags.items():
        if spend.spent != whole:
            raise SpendMismatchError(f"by_{tag} does not sum to the days")
    return whole


def days_block(period: DateRange, rows: list[DaySpendRow]) -> list[dict[str, Any]]:
    """Each UTC day of `period`, oldest first; a day with no run is zero."""
    found = {row.day: row for row in rows}
    if any(not period.start <= day <= period.end for day in found):
        raise SpendMismatchError("a day outside the range")
    out: list[dict[str, Any]] = []
    day = period.start
    while day <= period.end:
        row = found.get(day)
        out.append(
            {
                "day": day,
                "drafting_spent_usd": usd(row.drafting_spent if row else ZERO),
                "scan_spent_usd": usd(row.scan_spent if row else ZERO),
            }
        )
        day += timedelta(days=1)
    return out


def _group(key: str, row: TagSpendRow) -> dict[str, Any]:
    return {key: row.key, "spent_usd": usd(row.spent), "calls": row.calls}


def range_body(period: DateRange, reads: RangeReads) -> dict[str, Any]:
    check_sums(reads)
    sku = reads.tags["sku"]
    other = sku.other
    return {
        "days": days_block(period, reads.days),
        "by_agent": [
            {
                "agent_name": a.agent_name,
                "drafting_spent_usd": usd(a.drafting_spent),
                "scan_spent_usd": usd(a.scan_spent),
                "calls": a.calls,
            }
            for a in reads.agents
        ],
        "by_feature": [_group("feature", row) for row in reads.tags["feature"].rows],
        "by_marketplace": [_group("marketplace", row) for row in reads.tags["marketplace"].rows],
        "by_sku": {
            "rows": [_group("sku", row) for row in sku.rows],
            "other": (
                None
                if other is None
                else {"skus": other.keys, "spent_usd": usd(other.spent), "calls": other.calls}
            ),
        },
    }


async def _admit(tenant_id: UUID, now: datetime) -> Refusal | None:
    try:
        async with asyncio.timeout(ADMIT_BUDGET_S):
            return await admit(tenant_id, now)
    except TimeoutError:
        raise AnalyticsBudgetError("analytics read budget exceeded") from None


async def get_ai_spend(
    tenant_id: UUID, user_id: UUID | None, from_: date | None, to: date | None
) -> dict[str, Any]:
    settings = get_settings()
    if not v2_feature_on(SWITCH, tenant_id, settings):
        raise AiSpendOff(AiSpendOff.MESSAGE)
    now = utc_now()
    period = spend_range(from_, to, today=now.astimezone(UTC).date())
    scan_limit = HealthScanLimits.from_settings(settings).tenant_daily_usd
    scan_enabled = v2_feature_on("LISTING_HEALTH_ENABLED", tenant_id, settings)
    async with inflight(tenant_id):
        refusal = await _admit(tenant_id, now)
        try:
            async with tenant_uow(tenant_id, user_id=user_id) as uow:
                analytics = AnalyticsRepository(uow.session, tenant_id)
                await analytics.one_snapshot()  # first: one snapshot for every read below
                await analytics.bounded()
                caps = await read_caps(uow, now, Decimal(scan_limit))
                reads = await read_range(uow, period)
        except DBAPIError as exc:
            budget = _budget_error(exc)
            if budget is None:
                raise
            raise budget from None
    return {
        **caps_body(now=now, period=period, caps=caps, scan_enabled=scan_enabled, refusal=refusal),
        **range_body(period, reads),
    }
