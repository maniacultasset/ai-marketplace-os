"""The cross-tenant rollups (S23; KNOWN-ISSUES.md:31; DATABASE.md:1031): the one worker module,
besides the periodic slots and the budget claim, allowed `platform_scope()` (R5).

Every function takes a session from `rollup_session()` (`platform_scope()`: READ ONLY as
`app_platform_ro`, never commits) and runs Core SELECTs (no raw SQL), returning frozen
dataclasses. Money stays `Decimal` from `agent_runs.cost_usd` (`numeric(12,6)`, summed exactly);
days are UTC days of `agent_runs.started_at`, the column the kill switch sums
(`app/repositories/budget.py`) and the 0002 `(tenant_id, started_at) INCLUDE (cost_usd)` index
covers (an IST offset never moves a row).

Cost (spec L12705; BACKEND-ARCHITECTURE.md:2761):
- `daily_spend(s, now, days=7)` and `cost_per_published_listing(s, now)`: the staff cost page's
  numbers (moved from `app/admin/ops.py`, same goldens).
- `spend_today(s, now)`: today's spend and live reservations, global and per tenant, with each
  tenant's cap (`tenants.llm_daily_budget_usd`, else the default): the same numbers the kill
  switch refuses on (`app/repositories/budget.py`), for the budget alerts. A tenant's `budgets`
  entry is its drafting day (`DRAFTING_KINDS`, scans left out, as `tenant_state`); the global
  totals and `per_tenant` count every kind (as `global_state`).
- `scan_spend_today(s, now)` (W4-M03): today's scan spend and live scan reservations per tenant
  and in total, with each tenant's scan cap: the numbers the scan budget refuses on
  (`health_scan_spend`, `scan_cap`, `global_health_scan_spend`), for the scan-budget alert.
- `cost_per_listing(s, now, days=30, limit=50)`: the top listings by 30-day cost (cost desc, id asc).
- `listing_cost(s, listing_id)`: one listing's all-time cost, or None for an unknown listing.
- `cost_by_model(s, day)`, `cost_by_trigger(s, day)`: one UTC day's spend per model and trigger.
- `cost_by_feature(s, day)`, `cost_by_marketplace(s, day)` (W3 SPEND-10): one UTC day's spend per
  0046 cost tag (`agent_runs.feature`, `.marketplace`; a run with no tag is `untagged`).
- `cost_by_sku(s, day, limit=50)` (M5-05): one UTC day's top spend per brand and SKU
  (`agent_runs.sku`; a run with no tag is `untagged`). A SKU is the brand's own, so the same SKU
  text in two brands is two rows.
- those cuts and `cost_by_brand` take `until=` for the UTC days `day..until` (M5-05), and
  `work_done(s, day, until=)` counts the drafts and fixes started in them, for the cost of one.
- `cost_by_brand(s, day)` (W3 SPEND-10): one UTC day's spend per brand, as the tenant id and slug
  only (no name or other text).
- `scan_cost(s, start, end, today=)` (W3 SPEND-09): the AI cost per listing-health scan over the
  UTC days `start..end`, per scan reason, or None when `start` is `SCAN_COST_DAYS` (90) or more
  days back (the rollup's own cutoff; see `scan_cost_kept`).

Jobs (R12661a; the alert checks):
- `job_outcomes(s, now, window=15 min)`: per job kind, terminal and failed counts finished in the
  window (failed = `failed` or `dead_letter`).
- `oldest_queued(s, now)`: per queue, the age of the oldest `queued` job on the queue (None when
  empty; B19: a waiting generation, with no queue entry yet, is left out).
- `processing_time(s, now, window)`: per job kind, `finished_at - started_at` count, mean and max.
- `monitor_passes(s)` (W4-M04): per `(tenant, account)`, when its last real monitor pass finished
  and when its first and newest passes were queued, for the missed-pass alert.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Final
from uuid import UUID

from mkos_schemas.enums import JobKind
from sqlalchemy import Date, and_, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.core.config import get_settings
from app.db.models.listing_health import HealthScan
from app.db.models.listings import Listing
from app.db.models.ops import JobRun
from app.db.models.runs import AgentRun
from app.db.models.tenancy import Tenant
from app.db.session import platform_scope
from app.repositories.budget import DRAFTING_KINDS, RESERVING_KINDS, SCAN_KIND, not_a_scan_run
from app.repositories.jobs import MONITOR_ENTITY, MONITOR_WATERMARK

COST_WINDOW: Final = timedelta(days=30)
MONEY: Final = Decimal("0.000001")
ZERO: Final = Decimal("0")
TOP_LISTINGS: Final = 50
JOB_WINDOW: Final = timedelta(minutes=15)
# W4-M02: every business queue (`app.db.queue.QUEUES`), so an empty `scan` queue is listed too
QUEUES: Final[tuple[str, ...]] = ("default", "publish", "scan")
TERMINAL: Final = ("succeeded", "partial", "failed", "cancelled", "dead_letter")
FAILED: Final = ("failed", "dead_letter")


@asynccontextmanager
async def rollup_session() -> AsyncIterator[AsyncSession]:
    async with platform_scope() as session:
        yield session


def on_queue() -> ColumnElement[bool]:
    """A `queued` job on the queue. B19: a generation waiting for its brand's free slot (no queue
    entry yet) is backlog, not queue latency; its `queued_at` restarts when it is promoted."""
    return and_(
        JobRun.status == "queued",
        or_(JobRun.kind != "listing_generate", JobRun.queue_job_id.is_not(None)),
    )


def aware_utc(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    return now.astimezone(UTC)


def _utc_day(column: ColumnElement[datetime]) -> ColumnElement[date]:
    return cast(func.timezone("UTC", column), Date)


def _day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return start, start + timedelta(days=1)


def _range_bounds(day: date, end: date | None) -> tuple[datetime, datetime]:
    """The half-open bounds of the UTC days `day..end` (None: `day` alone)."""
    if end is not None and end < day:
        raise ValueError("end must not be before day")
    return _day_bounds(day)[0], _day_bounds(end or day)[1]


def _money(value: object) -> Decimal:
    return Decimal(str(value) if value is not None else "0").quantize(MONEY)


# ---- cost ----


@dataclass(frozen=True)
class DaySpend:
    day: date
    total: Decimal
    per_tenant: dict[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class CostPerListing:
    spend: Decimal
    published: int
    per_listing: Decimal | None


@dataclass(frozen=True)
class TenantBudget:
    spent: Decimal
    reserved: Decimal
    cap: Decimal

    @property
    def used(self) -> Decimal:
        return self.spent + self.reserved


@dataclass(frozen=True)
class SpendToday:
    global_usd: Decimal
    per_tenant: dict[UUID, Decimal]
    global_reserved: Decimal = ZERO
    budgets: dict[UUID, TenantBudget] = field(default_factory=dict)

    @property
    def global_used(self) -> Decimal:
        return self.global_usd + self.global_reserved


@dataclass(frozen=True)
class ScanToday:
    """W4-M03: today's scan day. `budgets` is per tenant (its scan cap); the totals sum them."""

    budgets: dict[UUID, TenantBudget] = field(default_factory=dict)

    @property
    def global_spent(self) -> Decimal:
        return sum((b.spent for b in self.budgets.values()), ZERO).quantize(MONEY)

    @property
    def global_used(self) -> Decimal:
        return sum((b.used for b in self.budgets.values()), ZERO).quantize(MONEY)


@dataclass(frozen=True)
class ListingCost:
    listing_id: UUID
    tenant_id: UUID
    tenant_name: str
    cost_usd: Decimal
    runs: int


@dataclass(frozen=True)
class GroupCost:
    key: str
    cost_usd: Decimal
    runs: int


async def daily_spend(session: AsyncSession, now: datetime, days: int = 7) -> list[DaySpend]:
    if isinstance(days, bool) or not 1 <= days <= 92:
        raise ValueError("days must be in 1..92")
    today = aware_utc(now).date()
    first = today - timedelta(days=days - 1)
    start, _ = _day_bounds(first)
    day = _utc_day(AgentRun.started_at)  # type: ignore[arg-type]
    stmt = (
        select(day, Tenant.slug, func.sum(AgentRun.cost_usd))
        .join(Tenant, Tenant.id == AgentRun.tenant_id)
        .where(AgentRun.started_at >= start)
        .group_by(day, Tenant.slug)
        .order_by(day, Tenant.slug)
    )
    totals: dict[date, dict[str, Decimal]] = {first + timedelta(days=n): {} for n in range(days)}
    for spent_day, slug, total in (await session.execute(stmt)).all():
        if spent_day in totals:
            totals[spent_day][slug] = _money(total)
    return [
        DaySpend(d, sum(per.values(), ZERO).quantize(MONEY), per)
        for d, per in sorted(totals.items())
    ]


async def cost_per_published_listing(session: AsyncSession, now: datetime) -> CostPerListing:
    since = aware_utc(now) - COST_WINDOW
    spend_stmt = select(func.coalesce(func.sum(AgentRun.cost_usd), 0)).where(
        AgentRun.started_at >= since
    )
    published_stmt = select(func.count()).where(Listing.first_published_at >= since)
    spend = _money((await session.execute(spend_stmt)).scalar_one())
    published = int((await session.execute(published_stmt)).scalar_one())
    per = None if published == 0 else (spend / published).quantize(MONEY)
    return CostPerListing(spend, published, per)


async def spend_today(
    session: AsyncSession, now: datetime, *, default_cap: Decimal | None = None
) -> SpendToday:
    """Today's (UTC day of `started_at`) spend and reservations (`RESERVING_KINDS`) per tenant, and
    each such tenant's cap: its `llm_daily_budget_usd`, else `default_cap` (default: the
    `LLM_TENANT_DAILY_BUDGET_USD` setting). The kill switch's sums (`tenant_state`, `global_state`):
    `per_tenant` and the global totals count every kind, as `global_state` does; a tenant's
    `budgets` entry is its drafting day, scans left out (`DRAFTING_KINDS`, `not_a_scan_run`), as
    `tenant_state` is (V2 Week 1 item 7: scans have their own budget).
    """
    if default_cap is None:
        default_cap = Decimal(str(get_settings().llm_tenant_daily_budget_usd))
    start, end = _day_bounds(aware_utc(now).date())
    spent_stmt = (
        select(AgentRun.tenant_id, func.sum(AgentRun.cost_usd))
        .where(AgentRun.started_at >= start, AgentRun.started_at < end)
        .group_by(AgentRun.tenant_id)
    )
    reserved_stmt = (
        select(JobRun.tenant_id, func.sum(JobRun.cost_reserved_usd))
        .where(
            JobRun.kind.in_(RESERVING_KINDS),
            JobRun.started_at >= start,
            JobRun.started_at < end,
        )
        .group_by(JobRun.tenant_id)
    )
    drafting_spent_stmt = (
        select(AgentRun.tenant_id, func.sum(AgentRun.cost_usd))
        .where(
            AgentRun.started_at >= start,
            AgentRun.started_at < end,
            not_a_scan_run(),
        )
        .group_by(AgentRun.tenant_id)
    )
    drafting_reserved_stmt = (
        select(JobRun.tenant_id, func.sum(JobRun.cost_reserved_usd))
        .where(
            JobRun.kind.in_(DRAFTING_KINDS),
            JobRun.started_at >= start,
            JobRun.started_at < end,
        )
        .group_by(JobRun.tenant_id)
    )
    per = {tenant: _money(total) for tenant, total in (await session.execute(spent_stmt)).all()}
    reserved = {
        tenant: _money(total) for tenant, total in (await session.execute(reserved_stmt)).all()
    }
    drafting_spent = {
        tenant: _money(total)
        for tenant, total in (await session.execute(drafting_spent_stmt)).all()
    }
    drafting_reserved = {
        tenant: _money(total)
        for tenant, total in (await session.execute(drafting_reserved_stmt)).all()
    }
    active = set(per) | set(reserved)
    caps: dict[UUID, Decimal] = {}
    if active:
        cap_stmt = select(Tenant.id, Tenant.llm_daily_budget_usd).where(Tenant.id.in_(active))
        caps = {
            tenant: default_cap if own is None else Decimal(own)
            for tenant, own in (await session.execute(cap_stmt)).all()
        }
    budgets = {
        tenant: TenantBudget(
            drafting_spent.get(tenant, ZERO),
            drafting_reserved.get(tenant, ZERO),
            caps.get(tenant, default_cap),
        )
        for tenant in active
    }
    return SpendToday(
        sum(per.values(), ZERO).quantize(MONEY),
        per,
        sum(reserved.values(), ZERO).quantize(MONEY),
        budgets,
    )


async def scan_spend_today(
    session: AsyncSession, now: datetime, *, tenant_cap: Decimal | None = None
) -> ScanToday:
    """W4-M03: per tenant, today's (UTC day of `started_at`) spend of its `health_scan` jobs'
    runs and the open reservations of those jobs, with its scan cap: `tenant_cap` (default: the
    `HEALTH_SCAN_TENANT_DAILY_BUDGET_USD` setting), or the tenant's own `llm_daily_budget_usd`
    when that is lower (`BudgetRepository.scan_cap`). The same sums `health_scan_spend` and
    `global_health_scan_spend` refuse on: a creation-gate run inside a generation never counts."""
    if tenant_cap is None:
        tenant_cap = Decimal(str(get_settings().health_scan_tenant_daily_budget_usd))
    start, end = _day_bounds(aware_utc(now).date())
    scan_jobs = select(JobRun.id).where(JobRun.kind == SCAN_KIND)
    spent_stmt = (
        select(AgentRun.tenant_id, func.sum(AgentRun.cost_usd))
        .where(
            AgentRun.started_at >= start,
            AgentRun.started_at < end,
            AgentRun.job_id.in_(scan_jobs),
        )
        .group_by(AgentRun.tenant_id)
    )
    reserved_stmt = (
        select(JobRun.tenant_id, func.sum(JobRun.cost_reserved_usd))
        .where(
            JobRun.kind == SCAN_KIND,
            JobRun.started_at >= start,
            JobRun.started_at < end,
        )
        .group_by(JobRun.tenant_id)
    )
    spent = {t: _money(v) for t, v in (await session.execute(spent_stmt)).all()}
    reserved = {t: _money(v) for t, v in (await session.execute(reserved_stmt)).all()}
    active = set(spent) | set(reserved)
    caps: dict[UUID, Decimal] = {}
    if active:
        cap_stmt = select(Tenant.id, Tenant.llm_daily_budget_usd).where(Tenant.id.in_(active))
        caps = {
            tenant: tenant_cap if own is None else min(tenant_cap, Decimal(own))
            for tenant, own in (await session.execute(cap_stmt)).all()
        }
    return ScanToday(
        {
            tenant: TenantBudget(
                spent.get(tenant, ZERO), reserved.get(tenant, ZERO), caps.get(tenant, tenant_cap)
            )
            for tenant in active
        }
    )


def _listing_costs(since: datetime | None) -> ColumnElement[bool] | None:
    return None if since is None else AgentRun.started_at >= since


async def cost_per_listing(
    session: AsyncSession, now: datetime, *, days: int = 30, limit: int = TOP_LISTINGS
) -> list[ListingCost]:
    if isinstance(limit, bool) or not 1 <= limit <= TOP_LISTINGS:
        raise ValueError(f"limit must be in 1..{TOP_LISTINGS}")
    since = aware_utc(now) - timedelta(days=days)
    cost = func.sum(AgentRun.cost_usd)
    stmt = (
        select(AgentRun.listing_id, AgentRun.tenant_id, Tenant.name, cost, func.count())
        .join(Tenant, Tenant.id == AgentRun.tenant_id)
        .where(AgentRun.listing_id.is_not(None), AgentRun.started_at >= since)
        .group_by(AgentRun.listing_id, AgentRun.tenant_id, Tenant.name)
        .order_by(cost.desc(), AgentRun.listing_id)
        .limit(limit)
    )
    return [
        ListingCost(listing, tenant, name, _money(total), int(runs))
        for listing, tenant, name, total, runs in (await session.execute(stmt)).all()
    ]


async def listing_cost(session: AsyncSession, listing_id: UUID) -> ListingCost | None:
    """One listing's all-time AI cost (`sum(agent_runs.cost_usd)` of its runs)."""
    found = (
        await session.execute(
            select(Listing.tenant_id, Tenant.name)
            .join(Tenant, Tenant.id == Listing.tenant_id)
            .where(Listing.id == listing_id)
        )
    ).one_or_none()
    if found is None:
        return None
    tenant, name = found
    total, runs = (
        await session.execute(
            select(func.coalesce(func.sum(AgentRun.cost_usd), 0), func.count()).where(
                AgentRun.tenant_id == tenant, AgentRun.listing_id == listing_id
            )
        )
    ).one()
    return ListingCost(listing_id, tenant, name, _money(total), int(runs))


async def _by(
    session: AsyncSession,
    column: ColumnElement[str | None],
    day: date,
    missing: str = "unknown",
    until: date | None = None,
) -> list[GroupCost]:
    start, end = _range_bounds(day, until)
    cost = func.sum(AgentRun.cost_usd)
    key = func.coalesce(column, missing)
    stmt = (
        select(key, cost, func.count())
        .where(AgentRun.started_at >= start, AgentRun.started_at < end)
        .group_by(key)
        .order_by(cost.desc(), key)
    )
    return [GroupCost(str(k), _money(c), int(n)) for k, c, n in (await session.execute(stmt)).all()]


async def cost_by_model(session: AsyncSession, day: date) -> list[GroupCost]:
    return await _by(session, AgentRun.model_used, day)  # type: ignore[arg-type]


async def cost_by_trigger(session: AsyncSession, day: date) -> list[GroupCost]:
    return await _by(session, AgentRun.trigger, day)  # type: ignore[arg-type]


# ---- W3 SPEND-10: the staff cost page's tag and brand tables ----

UNTAGGED: Final = "untagged"


async def cost_by_feature(
    session: AsyncSession, day: date, *, until: date | None = None
) -> list[GroupCost]:
    return await _by(session, AgentRun.feature, day, UNTAGGED, until)  # type: ignore[arg-type]


async def cost_by_marketplace(
    session: AsyncSession, day: date, *, until: date | None = None
) -> list[GroupCost]:
    return await _by(session, AgentRun.marketplace, day, UNTAGGED, until)  # type: ignore[arg-type]


@dataclass(frozen=True)
class SkuCost:
    """One brand's spend on one SKU on a UTC day; the brand by its slug only."""

    slug: str
    sku: str
    cost_usd: Decimal
    runs: int


async def cost_by_sku(
    session: AsyncSession, day: date, limit: int = 50, *, until: date | None = None
) -> list[SkuCost]:
    """One UTC day's spend per brand and SKU, or that of the days `day..until`, highest first, at
    most `limit` rows (so days cannot be added up: ask for the range)."""
    start, end = _range_bounds(day, until)
    cost = func.sum(AgentRun.cost_usd)
    sku = func.coalesce(AgentRun.sku, UNTAGGED)
    stmt = (
        select(Tenant.slug, sku, cost, func.count())
        .select_from(AgentRun)
        .join(Tenant, Tenant.id == AgentRun.tenant_id)
        .where(AgentRun.started_at >= start, AgentRun.started_at < end)
        .group_by(Tenant.id, Tenant.slug, sku)
        .order_by(cost.desc(), Tenant.slug, sku)
        .limit(limit)
    )
    return [
        SkuCost(str(slug), str(key), _money(c), int(n))
        for slug, key, c, n in (await session.execute(stmt)).all()
    ]


@dataclass(frozen=True)
class BrandCost:
    """One brand's spend on a UTC day: its id and slug only, never its name or other text."""

    tenant_id: UUID
    slug: str
    cost_usd: Decimal
    runs: int


async def cost_by_brand(
    session: AsyncSession, day: date, *, until: date | None = None
) -> list[BrandCost]:
    """One UTC day's spend per brand, or that of the days `day..until` (every kind of run),
    highest first, then by slug."""
    start, end = _range_bounds(day, until)
    cost = func.sum(AgentRun.cost_usd)
    stmt = (
        select(Tenant.id, Tenant.slug, cost, func.count())
        .select_from(AgentRun)
        .join(Tenant, Tenant.id == AgentRun.tenant_id)
        .where(AgentRun.started_at >= start, AgentRun.started_at < end)
        .group_by(Tenant.id, Tenant.slug)
        .order_by(cost.desc(), Tenant.slug)
    )
    return [
        BrandCost(tenant, str(slug), _money(c), int(n))
        for tenant, slug, c, n in (await session.execute(stmt)).all()
    ]


# ---- M5-05: the work the creation and fix spend paid for ----


@dataclass(frozen=True)
class WorkDone:
    """`listing_generate` jobs started in the UTC days of a range. `drafts` and `rewrites`: succeeded
    ones that wrote a whole draft, or part of one. `fixes`: Listing Health fixes that ended, whatever
    the result, as a refused fix is paid for too. An `auto_fix` job and the job that applies a
    checked fix call no model, so they are in no count."""

    drafts: int
    rewrites: int
    fixes: int


async def work_done(session: AsyncSession, day: date, *, until: date | None = None) -> WorkDone:
    """The counts of the days `day..until`. Succeeded jobs are purged after 90 days, so a caller
    asks `scan_cost_kept` first."""
    start, end = _range_bounds(day, until)
    mode = func.coalesce(JobRun.payload_json["mode"].astext, "")
    succeeded = JobRun.status == "succeeded"
    stmt = select(
        func.count().filter(succeeded, mode == ""),
        func.count().filter(succeeded, mode.not_in(("", "auto_fix", "health_fix"))),
        func.count().filter(
            JobRun.status.in_(TERMINAL),
            mode == "health_fix",
            JobRun.payload_json["checked_event_id"].astext.is_(None),
        ),
    ).where(
        JobRun.kind == JobKind.LISTING_GENERATE.value,
        JobRun.started_at >= start,
        JobRun.started_at < end,
    )
    drafts, rewrites, fixes = (await session.execute(stmt)).one()
    return WorkDone(int(drafts), int(rewrites), int(fixes))


# ---- W3 SPEND-09: the cost per listing-health scan ----

# the scan reasons with a line of their own, in this order (`health_scans.reason`, but the gate)
SCAN_COST_REASONS: Final[tuple[str, ...]] = ("manual", "bulk", "monitor", "fix_verify")
GATE_REASON: Final = "creation_gate"
# The rollup's own cutoff, in days: a range starting this many days back or more is not answered.
# It is a rule of this rollup, not what retention leaves: succeeded `job_runs` are purged after
# `retention.JOB_DAYS` (90) and their scans' `job_run_id` goes NULL, but failed and dead-letter
# chains are kept for `FAILED_JOB_DAYS` (180). Past 90 days the reused counts and the spend of the
# succeeded scans would read low while the failed ones still counted, so no figure is given at all.
SCAN_COST_DAYS: Final = 90


@dataclass(frozen=True)
class ScanCostRow:
    """One scan reason's figures (`reason` None on the total). `scans` = succeeded scans, reused
    ones included; `reused` = succeeded scans whose job reused an earlier result; `failed` =
    failed scans. `per_scan_usd` = spend / scans, `per_engine_scan_usd` = spend / (scans -
    reused); None when the divisor is 0."""

    reason: str | None
    scans: int
    reused: int
    failed: int
    spend_usd: Decimal
    per_scan_usd: Decimal | None
    per_engine_scan_usd: Decimal | None


@dataclass(frozen=True)
class ScanCost:
    rows: list[ScanCostRow]
    gate: ScanCostRow | None
    total: ScanCostRow


def scan_cost_row(
    reason: str | None, *, scans: int, reused: int, failed: int, spend: Decimal
) -> ScanCostRow:
    if min(scans, reused, failed) < 0 or reused > scans:
        raise ValueError("counts must be >= 0 and reused <= scans")
    money = _money(spend)
    engine = scans - reused
    return ScanCostRow(
        reason,
        scans,
        reused,
        failed,
        money,
        None if scans == 0 else (money / scans).quantize(MONEY),
        None if engine == 0 else (money / engine).quantize(MONEY),
    )


def scan_cost_kept(start: date, today: date) -> bool:
    """Does `scan_cost` answer a range starting `start`? Only when `start` is fewer than
    `SCAN_COST_DAYS` days back. The job purge cuts at the current time of day, so the day exactly
    90 days back is already partly gone: it is not answered either."""
    return start > today - timedelta(days=SCAN_COST_DAYS)


def _scan_job_join() -> ColumnElement[bool]:
    return and_(JobRun.tenant_id == HealthScan.tenant_id, JobRun.id == HealthScan.job_run_id)


async def scan_cost(
    session: AsyncSession, start: date, end: date, *, today: date
) -> ScanCost | None:
    """The cost per listing-health scan of every tenant, for the scans that ended (`created_at`)
    in the UTC days `start..end`; None when `scan_cost_kept(start, today)` is false (nothing is
    read then).

    - `manual`, `bulk`, `monitor`, `fix_verify` (`rows`, in that order, a zero row when none):
      the spend is `SUM(agent_runs.cost_usd)` of the runs of each scan's own `health_scan` job
      (`health_scans.job_run_id`, tenant matched on every join), failed scans' runs included. A
      scan job with no `health_scans` row (still running, or cancelled) is not counted. The
      counts cover the same scans as the spend: only scans whose job is a `health_scan` job. A
      fix re-score (`fix_verify`, stored by `health_fix_job` inside the fix's `listing_generate`
      job) is billed inside that job, as drafting spend, and is on no line; nor is a scan whose
      job row is gone (inside the window only an operator delete does that).
    - `creation_gate` (`gate`, None when there was none): billed inside the listing generation,
      so its spend is `SUM(health_scans.cost_usd)` and it stays out of `total`.
    - an `unavailable` scan counts neither as a scan nor as failed; its runs' spend counts.

    Reads only the `health_scans` columns `app_platform_ro` is granted (0042), `job_runs`
    (whole-table grant, 0003) and `agent_runs`; ids, counts and money only: no text leaves it."""
    if start > end:
        raise ValueError("start must not be after end")
    if not scan_cost_kept(start, today):
        return None
    lo, _ = _day_bounds(start)
    _, hi = _day_bounds(end)
    in_range = and_(HealthScan.created_at >= lo, HealthScan.created_at < hi)
    succeeded = HealthScan.status == "succeeded"
    reused = and_(succeeded, JobRun.result_json.has_key("reused_scan_id"))
    own_scan_job = JobRun.kind == JobKind.HEALTH_SCAN.value
    counts_stmt = (
        select(
            HealthScan.reason,
            func.count().filter(succeeded),
            func.count().filter(reused),
            func.count().filter(HealthScan.status == "failed"),
            func.coalesce(func.sum(HealthScan.cost_usd), ZERO),
        )
        .select_from(HealthScan)
        .outerjoin(JobRun, _scan_job_join())
        .where(in_range, or_(HealthScan.reason == GATE_REASON, own_scan_job))
        .group_by(HealthScan.reason)
    )
    spend_stmt = (
        select(HealthScan.reason, func.coalesce(func.sum(AgentRun.cost_usd), ZERO))
        .select_from(HealthScan)
        .join(JobRun, and_(_scan_job_join(), own_scan_job))
        .join(AgentRun, and_(AgentRun.tenant_id == JobRun.tenant_id, AgentRun.job_id == JobRun.id))
        .where(in_range, HealthScan.reason != GATE_REASON)
        .group_by(HealthScan.reason)
    )
    counts = {
        str(reason): (int(ok), int(again), int(bad), Decimal(billed))
        for reason, ok, again, bad, billed in (await session.execute(counts_stmt)).all()
    }
    spend = {
        str(reason): Decimal(total) for reason, total in (await session.execute(spend_stmt)).all()
    }
    rows = []
    for reason in SCAN_COST_REASONS:
        ok, again, bad, _ = counts.get(reason, (0, 0, 0, ZERO))
        rows.append(
            scan_cost_row(reason, scans=ok, reused=again, failed=bad, spend=spend.get(reason, ZERO))
        )
    gate = None
    if GATE_REASON in counts:
        ok, again, bad, billed = counts[GATE_REASON]
        gate = scan_cost_row(GATE_REASON, scans=ok, reused=again, failed=bad, spend=billed)
    total = scan_cost_row(
        None,
        scans=sum(r.scans for r in rows),
        reused=sum(r.reused for r in rows),
        failed=sum(r.failed for r in rows),
        spend=sum((r.spend_usd for r in rows), ZERO),
    )
    return ScanCost(rows, gate, total)


# ---- jobs ----


@dataclass(frozen=True)
class KindOutcomes:
    kind: str
    terminal: int
    failed: int


@dataclass(frozen=True)
class QueueAge:
    queue: str
    oldest_s: int | None


@dataclass(frozen=True)
class KindTiming:
    kind: str
    n: int
    avg_s: float
    max_s: float


async def job_outcomes(
    session: AsyncSession, now: datetime, window: timedelta = JOB_WINDOW
) -> list[KindOutcomes]:
    """Per job kind, the jobs that reached a terminal status in `[now - window, now]`."""
    current = aware_utc(now)
    stmt = (
        select(
            JobRun.kind,
            func.count(),
            func.count().filter(JobRun.status.in_(FAILED)),
        )
        .where(
            JobRun.status.in_(TERMINAL),
            JobRun.finished_at >= current - window,
            JobRun.finished_at <= current,
        )
        .group_by(JobRun.kind)
        .order_by(JobRun.kind)
    )
    return [KindOutcomes(k, int(t), int(f)) for k, t, f in (await session.execute(stmt)).all()]


async def oldest_queued(session: AsyncSession, now: datetime) -> list[QueueAge]:
    """Per queue (every known queue listed), the age of its oldest `queued` job on the queue (B19:
    a generation waiting for its brand's free slot has no queue entry yet and is not counted)."""
    current = aware_utc(now)
    stmt = select(JobRun.queue, func.min(JobRun.queued_at)).where(on_queue()).group_by(JobRun.queue)
    oldest: dict[str, datetime] = {str(q): at for q, at in (await session.execute(stmt)).all()}
    out: list[QueueAge] = []
    for queue in sorted(set(QUEUES) | set(oldest)):
        at = oldest.get(queue)
        out.append(
            QueueAge(queue, None if at is None else max(0, int((current - at).total_seconds())))
        )
    return out


async def processing_time(
    session: AsyncSession, now: datetime, window: timedelta = JOB_WINDOW
) -> list[KindTiming]:
    """Per job kind, `finished_at - started_at` of the jobs finished in the window that started
    (a job cancelled while queued never ran and is left out)."""
    current = aware_utc(now)
    seconds = func.extract("epoch", JobRun.finished_at - JobRun.started_at)
    stmt = (
        select(JobRun.kind, func.count(), func.avg(seconds), func.max(seconds))
        .where(
            JobRun.started_at.is_not(None),
            JobRun.finished_at >= current - window,
            JobRun.finished_at <= current,
        )
        .group_by(JobRun.kind)
        .order_by(JobRun.kind)
    )
    return [
        KindTiming(k, int(n), round(float(avg), 3), round(float(mx), 3))
        for k, n, avg, mx in (await session.execute(stmt)).all()
    ]


@dataclass(frozen=True)
class PassSeen:
    """W4-M04: one account's monitor passes. `last_ok`: when its newest real pass finished (a
    `succeeded` pass that stored a watermark; a stopped pass stores none), None when none has.
    `first_queued` / `last_queued`: when its first / newest pass of any status was queued."""

    last_ok: datetime | None
    first_queued: datetime
    last_queued: datetime


async def monitor_passes(session: AsyncSession) -> dict[tuple[UUID, UUID], PassSeen]:
    """W4-M04: `PassSeen` per `(tenant_id, account_id)` that has any `monitor_pass` job."""
    real = and_(JobRun.status == "succeeded", JobRun.result_json.has_key(MONITOR_WATERMARK))
    stmt = (
        select(
            JobRun.tenant_id,
            JobRun.entity_id,
            func.max(JobRun.finished_at).filter(real),
            func.min(JobRun.queued_at),
            func.max(JobRun.queued_at),
        )
        .where(JobRun.kind == JobKind.MONITOR_PASS.value, JobRun.entity_type == MONITOR_ENTITY)
        .group_by(JobRun.tenant_id, JobRun.entity_id)
    )
    return {
        (tenant, account): PassSeen(last_ok, first, last)
        for tenant, account, last_ok, first, last in (await session.execute(stmt)).all()
    }
