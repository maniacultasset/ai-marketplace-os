"""The AI budget reads and locks (DATABASE.md:993-998; ENV.md:90-91; S18 T6, T7, D10).

A budget day is the UTC day of `started_at`. A tenant has spent `SUM(agent_runs.cost_usd)` that
day and holds `SUM(job_runs.cost_reserved_usd)` over its `listing_generate`, `brand_embed` and
(SI7) candidate `image_compliance` jobs (`RESERVING_KINDS`) claimed that day;
its cap is `tenants.llm_daily_budget_usd`, else the `LLM_TENANT_DAILY_BUDGET_USD` default the
caller passes. `global_state(platform_session, day)` is the same sum over every tenant, read in the
read-only platform session (the caller owns it; CANON-ADDENDUM.md:181).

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
from sqlalchemy import func, select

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
ZERO: Final = Decimal("0")


@dataclass(frozen=True, slots=True)
class BudgetState:
    spent: Decimal
    reserved: Decimal
    cap: Decimal

    @property
    def used(self) -> Decimal:
        return self.spent + self.reserved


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

    async def tenant_state(self, day: date, *, default_cap: Decimal) -> BudgetState:
        start, end = day_bounds(day)
        spent = (
            self._select()
            .where(AgentRun.started_at >= start, AgentRun.started_at < end)
            .with_only_columns(func.coalesce(func.sum(AgentRun.cost_usd), ZERO))
        )
        reserved = (
            _Jobs(self.db, self.tenant_id)
            ._select()
            .where(
                JobRun.kind.in_(RESERVING_KINDS),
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
        scan_jobs = (
            _Jobs(self.db, self.tenant_id)
            ._select()
            .where(JobRun.kind == JobKind.HEALTH_SCAN.value)
            .with_only_columns(JobRun.id)
        )
        spent = (
            self._select()
            .where(
                AgentRun.started_at >= start,
                AgentRun.started_at < end,
                AgentRun.job_id.in_(scan_jobs),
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
