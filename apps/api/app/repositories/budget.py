"""The AI budget reads and locks (DATABASE.md:993-998; ENV.md:90-91; S18 T6, T7, D10).

A budget day is the UTC day of `started_at`. A tenant has spent `SUM(agent_runs.cost_usd)` that
day and holds `SUM(job_runs.cost_reserved_usd)` over its `listing_generate`, `brand_embed` and
(SI7) candidate `image_compliance` jobs (`DRAFTING_KINDS`) claimed that day;
its cap is `tenants.llm_daily_budget_usd`, else the `LLM_TENANT_DAILY_BUDGET_USD` default the
caller passes.

V2 Week 1 item 7 (DOC 2.9, M4-02): scans have their own per-brand
budget (`health_scan_spend`, against `HEALTH_SCAN_TENANT_DAILY_BUDGET_USD`), so the drafting
sums (`tenant_state`) leave them out: no `health_scan` reservation, and no `agent_runs` row of a
`health_scan` job (a run with no job still counts). A large scan cannot use up a brand's drafting
allowance, and drafting cannot use up its scan budget. The platform sum (`global_state`) still
counts every kind: the platform cap is the one money ceiling. A brand's own cap override
(`tenants.llm_daily_budget_usd`) still bounds its scans too (`scan_cap`): an override of 0 stops
all of the brand's AI, scans included.

`global_state(platform_session, day)` is the same sum over every tenant, read in the read-only
platform session (the caller owns it; CANON-ADDENDUM.md:181).

`lock_tenant()` and `lock_global()` take `pg_advisory_xact_lock(hashtext('budget:' || ...))` in the
caller's tenant transaction: always the tenant first, then the global one (one order, so two
claims never deadlock).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Final

from mkos_schemas.enums import JobKind
from sqlalchemy import Select, func, literal, or_, select
from sqlalchemy.sql.elements import ColumnElement

from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.models.ops import JobRun
from app.db.models.runs import AgentRun
from app.db.models.tenancy import Tenant
from app.repositories.base import TenantScopedRepository

GLOBAL_LOCK_KEY: Final = "budget:global"
# SI7: the prompt-version prefix of an image-edit run (photo facts share agent_name `image`)
IMAGE_EDIT_PROMPT_PREFIX: Final = "image_edit/"
# the job kinds that hold a budget reservation while they make paid model calls. SI7: a candidate
# job (`image_compliance` with `entity_type='image_candidate'`) reserves before its edit call;
# upload jobs of the same kind keep `cost_reserved_usd = 0` and add nothing. V2 (0042): a health
# scan reserves before its judge call (from v2-3); a monitor pass makes no AI call and never does.
# The 0042 budget-index predicate lists exactly these kinds.
RESERVING_KINDS: Final = (
    JobKind.LISTING_GENERATE.value,
    JobKind.BRAND_EMBED.value,
    JobKind.IMAGE_COMPLIANCE.value,
    JobKind.HEALTH_SCAN.value,
)
# the one scan kind that spends. `monitor_pass` also runs on the `scan` queue, but it makes no AI
# call (no reservation, no `agent_runs` row), so it needs no exclusion from the drafting sums.
SCAN_KIND: Final = JobKind.HEALTH_SCAN.value
# the reserving kinds that count toward a brand's drafting cap: every one but the scan, which has
# its own budget. A subset of the 0042 index predicate, so `ix_job_runs_budget_tenant_started_at`
# still serves the sum.
DRAFTING_KINDS: Final = tuple(kind for kind in RESERVING_KINDS if kind != SCAN_KIND)
ZERO: Final = Decimal("0")


@dataclass(frozen=True, slots=True)
class BudgetState:
    spent: Decimal
    reserved: Decimal
    cap: Decimal

    @property
    def used(self) -> Decimal:
        return self.spent + self.reserved


def not_a_scan_run() -> ColumnElement[bool]:
    """An `agent_runs` row that is not a `health_scan` job's: no job at all (a NULL `job_id`
    must still count), or a job of another kind. A correlated NOT EXISTS on the `job_runs`
    primary key of each run (same tenant), so its cost follows the day's runs, never the
    tenant's whole scan history. The outer statement scopes `agent_runs` to the tenant (or is
    the platform rollup); the inner one only names the run's own job."""
    scan_job = (
        select(literal(1))
        .where(
            JobRun.tenant_id == AgentRun.tenant_id,
            JobRun.id == AgentRun.job_id,
            JobRun.kind == SCAN_KIND,
        )
        .exists()
    )
    return or_(AgentRun.job_id.is_(None), ~scan_job)


def day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tzinfo=UTC)
    return start, start + timedelta(days=1)


class _Jobs(TenantScopedRepository[JobRun]):
    model = JobRun


class _Tenants(TenantScopedRepository[Tenant]):
    model = Tenant


class BudgetRepository(TenantScopedRepository[AgentRun]):
    model = AgentRun

    def _own_session(self) -> None:
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("budget lock for another tenant's unit of work")

    def _scan_job_ids(self) -> Select[Any]:
        return (
            _Jobs(self.db, self.tenant_id)
            ._select()
            .where(JobRun.kind == SCAN_KIND)
            .with_only_columns(JobRun.id)
        )

    async def scan_cap(self, scan_cap: Decimal) -> Decimal:
        """The brand's scan cap for the day: `scan_cap` (HEALTH_SCAN_TENANT_DAILY_BUDGET_USD),
        or the brand's own cap override when that is lower. The override
        (`tenants.llm_daily_budget_usd`, set by an operator) is the per-brand stop for AI
        spend: 0 must stop scans as well as drafting (fail closed)."""
        own = (
            await self.db.execute(
                _Tenants(self.db, self.tenant_id)
                ._select()
                .with_only_columns(Tenant.llm_daily_budget_usd)
            )
        ).scalar_one_or_none()
        return scan_cap if own is None else min(scan_cap, Decimal(own))

    async def tenant_state(self, day: date, *, default_cap: Decimal) -> BudgetState:
        """The brand's drafting day (module docstring): scans are left out of both sums."""
        start, end = day_bounds(day)
        spent = (
            self._select()
            .where(
                AgentRun.started_at >= start,
                AgentRun.started_at < end,
                not_a_scan_run(),
            )
            .with_only_columns(func.coalesce(func.sum(AgentRun.cost_usd), ZERO))
        )
        reserved = (
            _Jobs(self.db, self.tenant_id)
            ._select()
            .where(
                JobRun.kind.in_(DRAFTING_KINDS),
                JobRun.started_at >= start,
                JobRun.started_at < end,
            )
            .with_only_columns(func.coalesce(func.sum(JobRun.cost_reserved_usd), ZERO))
        )
        cap = (
            _Tenants(self.db, self.tenant_id)
            ._select()
            .with_only_columns(Tenant.llm_daily_budget_usd)
        )
        spent_value = Decimal((await self.db.execute(spent)).scalar_one())
        reserved_value = Decimal((await self.db.execute(reserved)).scalar_one())
        own_cap = (await self.db.execute(cap)).scalar_one_or_none()
        return BudgetState(
            spent=spent_value,
            reserved=reserved_value,
            cap=default_cap if own_cap is None else Decimal(own_cap),
        )

    async def health_scan_spend(self, day: date) -> Decimal:
        """v2-3 T10 (D7): this tenant's `day` spend on scans: the records of its `health_scan`
        jobs plus their open reservations. Keyed on the job kind, never on agent `health`, so the
        creation gate's records inside a `listing_generate` job never count."""
        start, end = day_bounds(day)
        spent = (
            self._select()
            .where(
                AgentRun.started_at >= start,
                AgentRun.started_at < end,
                AgentRun.job_id.in_(self._scan_job_ids()),
            )
            .with_only_columns(func.coalesce(func.sum(AgentRun.cost_usd), ZERO))
        )
        reserved = (
            _Jobs(self.db, self.tenant_id)
            ._select()
            .where(
                JobRun.kind == JobKind.HEALTH_SCAN.value,
                JobRun.started_at >= start,
                JobRun.started_at < end,
            )
            .with_only_columns(func.coalesce(func.sum(JobRun.cost_reserved_usd), ZERO))
        )
        return Decimal((await self.db.execute(spent)).scalar_one()) + Decimal(
            (await self.db.execute(reserved)).scalar_one()
        )

    async def lock_tenant(self) -> None:
        self._own_session()
        await self.db.execute(
            select(func.pg_advisory_xact_lock(func.hashtext(f"budget:{self.tenant_id}")))
        )

    async def lock_global(self) -> None:
        self._own_session()
        await self.db.execute(select(func.pg_advisory_xact_lock(func.hashtext(GLOBAL_LOCK_KEY))))


async def global_state(platform_session: Any, day: date, *, cap: Decimal) -> BudgetState:
    """Every tenant's spend and reservations of `day`. Cross-tenant: run it only in the read-only
    `platform_scope()` session (`app/workers/budget.py`)."""
    start, end = day_bounds(day)
    spent = select(func.coalesce(func.sum(AgentRun.cost_usd), ZERO)).where(
        AgentRun.started_at >= start, AgentRun.started_at < end
    )
    reserved = select(func.coalesce(func.sum(JobRun.cost_reserved_usd), ZERO)).where(
        JobRun.kind.in_(RESERVING_KINDS),
        JobRun.started_at >= start,
        JobRun.started_at < end,
    )
    return BudgetState(
        spent=Decimal((await platform_session.execute(spent)).scalar_one()),
        reserved=Decimal((await platform_session.execute(reserved)).scalar_one()),
        cap=cap,
    )


async def global_unstarted(platform_session: Any) -> dict[tuple[str, str], int]:
    """v2-2 B5: every tenant's jobs of a reserving kind that are `queued` and not yet started
    (waiting ones included), per `(kind, entity_type)`: counts only, no ids. Cross-tenant: run it
    only in the read-only `platform_scope()` session (`app/workers/budget.py`)."""
    stmt = (
        select(JobRun.kind, JobRun.entity_type, func.count())
        .where(
            JobRun.kind.in_(RESERVING_KINDS),
            JobRun.status == "queued",
            JobRun.started_at.is_(None),
        )
        .group_by(JobRun.kind, JobRun.entity_type)
    )
    return {(row[0], row[1]): int(row[2]) for row in (await platform_session.execute(stmt)).all()}


async def image_edit_spend(platform_session: Any, day: date) -> Decimal:
    """PLAN D21: today's platform spend on image edits (the stored `image_edit/` runs) plus the
    open reservations of candidate jobs. Cross-tenant: only in the read-only `platform_scope()`
    session (`app/workers/budget.py`, the create service through it)."""
    start, end = day_bounds(day)
    spent = select(func.coalesce(func.sum(AgentRun.cost_usd), ZERO)).where(
        AgentRun.agent_name == "image",
        AgentRun.prompt_version.like(f"{IMAGE_EDIT_PROMPT_PREFIX}%"),
        AgentRun.started_at >= start,
        AgentRun.started_at < end,
    )
    reserved = select(func.coalesce(func.sum(JobRun.cost_reserved_usd), ZERO)).where(
        JobRun.kind == JobKind.IMAGE_COMPLIANCE.value,
        JobRun.entity_type == "image_candidate",
        JobRun.started_at >= start,
        JobRun.started_at < end,
    )
    return Decimal((await platform_session.execute(spent)).scalar_one()) + Decimal(
        (await platform_session.execute(reserved)).scalar_one()
    )


async def global_health_scan_spend(platform_session: Any, day: date) -> Decimal:
    """v2-3 T10 (D7): every tenant's `day` spend on scans (the records of `health_scan` jobs plus
    their open reservations). Cross-tenant: only in the read-only `platform_scope()` session."""
    start, end = day_bounds(day)
    scan_jobs = select(JobRun.id).where(JobRun.kind == JobKind.HEALTH_SCAN.value)
    spent = select(func.coalesce(func.sum(AgentRun.cost_usd), ZERO)).where(
        AgentRun.started_at >= start,
        AgentRun.started_at < end,
        AgentRun.job_id.in_(scan_jobs),
    )
    reserved = select(func.coalesce(func.sum(JobRun.cost_reserved_usd), ZERO)).where(
        JobRun.kind == JobKind.HEALTH_SCAN.value,
        JobRun.started_at >= start,
        JobRun.started_at < end,
    )
    return Decimal((await platform_session.execute(spent)).scalar_one()) + Decimal(
        (await platform_session.execute(reserved)).scalar_one()
    )


async def global_queued_health_scans(platform_session: Any) -> int:
    """v2-4 (monitor rescans): every tenant's `health_scan` jobs still `queued` (no reservation
    yet, so `global_health_scan_spend` does not see them). Cross-tenant: only in the read-only
    `platform_scope()` session (`job_runs` is a whole-table read there, 0003 grants)."""
    stmt = select(func.count()).where(
        JobRun.kind == JobKind.HEALTH_SCAN.value, JobRun.status == "queued"
    )
    return int((await platform_session.execute(stmt)).scalar_one())
