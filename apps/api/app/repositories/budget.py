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

W3 SPEND (the brand's AI spend view, decision 18(a)): `spend_by_day(start, end)` and
`spend_by_agent(start, end)` split the tenant's recorded spend over a range of UTC days (at most
`MAX_SPEND_DAYS`) in two parts that never overlap: `scan_spent`, the runs of its own `health_scan`
jobs (`_scan_job_ids`, the rule `health_scan_spend` uses: monitor rescans included), and
`drafting_spent`, every other run (the rule `tenant_state` uses: a run with no job, a run whose
job row was purged and a creation-gate `health` run inside `listing_generate` included). Both
come from one CASE on the same predicate, so each run lands in exactly one part.
`spend_by_tag(tag, start, end)` sums the same runs per 0046 cost tag (`feature`, `marketplace` or
`sku`, from the closed `SPEND_TAG_COLUMNS`), keeping a NULL tag as its own `None` line; `sku`
lists the `SPEND_SKU_LIMIT` SKUs with the highest spend and folds the rest into one line, in SQL
(the result is at most the limit plus two rows, never every SKU).

`global_state(platform_session, day)` is the same sum over every tenant, read in the read-only
platform session (the caller owns it; CANON-ADDENDUM.md:181).

`lock_tenant()` and `lock_global()` take `pg_advisory_xact_lock(hashtext('budget:' || ...))` in the
caller's tenant transaction: always the tenant first, then the global one (one order, so two
claims never deadlock).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Final, Literal, get_args

from mkos_schemas.enums import JobKind
from sqlalchemy import Date, Select, and_, case, cast, false, func, literal, null, or_, select
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from app.core.spend_view import MAX_SPEND_DAYS, SPEND_SKU_LIMIT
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


@dataclass(frozen=True, slots=True)
class DaySpendRow:
    """W3 SPEND-01: one UTC day's recorded spend of the tenant, in two disjoint parts."""

    day: date
    drafting_spent: Decimal
    scan_spent: Decimal


@dataclass(frozen=True, slots=True)
class AgentSpendRow:
    """W3 SPEND-01: one agent's recorded spend and run count over a range, split as the days."""

    agent_name: str
    drafting_spent: Decimal
    scan_spent: Decimal
    calls: int


SpendTag = Literal["feature", "marketplace", "sku"]
SPEND_TAGS: Final[tuple[str, ...]] = get_args(SpendTag)
# the closed tag -> column map: a tag name never reaches SQL any other way
SPEND_TAG_COLUMNS: Final[Mapping[str, InstrumentedAttribute[str | None]]] = MappingProxyType(
    {"feature": AgentRun.feature, "marketplace": AgentRun.marketplace, "sku": AgentRun.sku}
)
# the tags whose values are open text, so their lines past the limit fold into one
SPEND_TAG_LIMITS: Final[Mapping[str, int]] = MappingProxyType({"sku": SPEND_SKU_LIMIT})


@dataclass(frozen=True, slots=True)
class TagSpendRow:
    """W3 SPEND-02: one tag value's recorded spend and run count (`key` None: untagged)."""

    key: str | None
    spent: Decimal
    calls: int


@dataclass(frozen=True, slots=True)
class FoldedSpend:
    """W3 SPEND-02: the tag values past the limit, as one line; `keys` counts them."""

    keys: int
    spent: Decimal
    calls: int


@dataclass(frozen=True, slots=True)
class TagSpend:
    rows: list[TagSpendRow]
    other: FoldedSpend | None

    @property
    def spent(self) -> Decimal:
        """Every line, the folded one included: the range's whole recorded spend."""
        folded = self.other.spent if self.other is not None else ZERO
        return sum((row.spent for row in self.rows), folded)


def spend_bounds(start: date, end: date) -> tuple[datetime, datetime]:
    """The half-open UTC instants of the days `start..end` (inclusive), refusing a reversed range
    or one longer than `MAX_SPEND_DAYS` (the service checks first; this is the defence behind)."""
    if start > end:
        raise ValueError("start must not be after end")
    if (end - start).days + 1 > MAX_SPEND_DAYS:
        raise ValueError(f"a spend range spans at most {MAX_SPEND_DAYS} days")
    lo, _ = day_bounds(start)
    _, hi = day_bounds(end)
    return lo, hi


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

    def _split(self) -> tuple[ColumnElement[Any], ColumnElement[Any]]:
        """(drafting, scan) cost of a run: one predicate, the scan part when the run's job is one
        of this tenant's `health_scan` jobs, else the drafting part. Never `NOT IN`: a NULL
        `job_id` makes that NULL, and a job-less run would fall out of both parts."""
        is_scan = AgentRun.job_id.in_(self._scan_job_ids())
        drafting = case((is_scan, ZERO), else_=AgentRun.cost_usd)
        scan = case((is_scan, AgentRun.cost_usd), else_=ZERO)
        return drafting, scan

    def spend_by_day_stmt(self, start: date, end: date) -> Select[Any]:
        lo, hi = spend_bounds(start, end)
        day = cast(func.timezone("UTC", AgentRun.started_at), Date)
        drafting, scan = self._split()
        return (
            self._select()
            .where(AgentRun.started_at >= lo, AgentRun.started_at < hi)
            .with_only_columns(
                day,
                func.coalesce(func.sum(drafting), ZERO),
                func.coalesce(func.sum(scan), ZERO),
            )
            .group_by(day)
            .order_by(day)
        )

    async def spend_by_day(self, start: date, end: date) -> list[DaySpendRow]:
        """W3 SPEND-01: the tenant's recorded spend per UTC day of `started_at` over
        `start..end`, only the days with a run (the service zero-fills). Recorded spend only:
        reservations are not runs."""
        rows = (await self.db.execute(self.spend_by_day_stmt(start, end))).all()
        return [DaySpendRow(row[0], Decimal(row[1]), Decimal(row[2])) for row in rows]

    def spend_by_agent_stmt(self, start: date, end: date) -> Select[Any]:
        lo, hi = spend_bounds(start, end)
        drafting, scan = self._split()
        spent = func.coalesce(func.sum(AgentRun.cost_usd), ZERO)
        return (
            self._select()
            .where(AgentRun.started_at >= lo, AgentRun.started_at < hi)
            .with_only_columns(
                AgentRun.agent_name,
                func.coalesce(func.sum(drafting), ZERO),
                func.coalesce(func.sum(scan), ZERO),
                func.count(),
            )
            .group_by(AgentRun.agent_name)
            .order_by(spent.desc(), AgentRun.agent_name)
        )

    async def spend_by_agent(self, start: date, end: date) -> list[AgentSpendRow]:
        """W3 SPEND-01: the tenant's recorded spend and run count per `agent_name` over
        `start..end`, highest spend first, then by name; `[]` when nothing ran."""
        rows = (await self.db.execute(self.spend_by_agent_stmt(start, end))).all()
        return [
            AgentSpendRow(str(row[0]), Decimal(row[1]), Decimal(row[2]), int(row[3]))
            for row in rows
        ]

    def spend_by_tag_stmt(self, tag: SpendTag, start: date, end: date) -> Select[Any]:
        """One statement: the tenant's runs grouped by the tag (inner, ranked by spend within the
        tagged lines), then the lines past the tag's limit folded into one (outer)."""
        if tag not in SPEND_TAGS:
            raise ValueError(f"{tag!r} is not a spend tag")
        column = SPEND_TAG_COLUMNS[tag]
        lo, hi = spend_bounds(start, end)
        spent = func.coalesce(func.sum(AgentRun.cost_usd), ZERO)
        rank = func.row_number().over(
            partition_by=column.is_(None), order_by=(spent.desc(), column)
        )
        inner = (
            self._select()
            .where(AgentRun.started_at >= lo, AgentRun.started_at < hi)
            .with_only_columns(
                column.label("key"),
                spent.label("spent"),
                func.count().label("calls"),
                rank.label("rank"),
            )
            .group_by(column)
            .subquery("by_tag")
        )
        limit = SPEND_TAG_LIMITS.get(tag)
        folded = (
            false() if limit is None else and_(inner.c.key.is_not(None), inner.c.rank > limit)
        ).label("folded")
        ranked = select(inner.c.key, inner.c.spent, inner.c.calls, folded).subquery("ranked")
        key = case((ranked.c.folded, null()), else_=ranked.c.key)
        total = func.sum(ranked.c.spent)
        stmt = (
            select(key, ranked.c.folded, total, func.sum(ranked.c.calls), func.count())
            .group_by(key, ranked.c.folded)
            .order_by(ranked.c.folded, total.desc(), key)
        )
        return self._scoped_outer(stmt, inner)

    async def spend_by_tag(self, tag: SpendTag, start: date, end: date) -> TagSpend:
        """W3 SPEND-02: the tenant's recorded spend per value of the 0046 cost tag `tag` over
        `start..end`, highest first; NULL is kept as the line `None`. `other` is the folded
        line past `SPEND_TAG_LIMITS[tag]` (only `sku` has one), None when nothing is folded."""
        rows: list[TagSpendRow] = []
        other: FoldedSpend | None = None
        for key, folded, spent, calls, keys in (
            await self.db.execute(self.spend_by_tag_stmt(tag, start, end))
        ).all():
            if folded:
                other = FoldedSpend(int(keys), Decimal(spent), int(calls))
            else:
                rows.append(TagSpendRow(key, Decimal(spent), int(calls)))
        return TagSpend(rows, other)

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
