"""V2 Week 1 item 7 (DOC 2.9 capacity, M4-02; V2-0046-DESIGN section 6): scans never touch a
brand's drafting capacity.

- Budget split: the drafting sums (`tenant_state`) leave every scan out (no `health_scan`
  reservation, no run of a `health_scan` job, a run with no job still counted); `RESERVING_KINDS`
  keeps `health_scan` (the 0042 index predicate and test_0025 are unchanged).
- A scan is admitted against its own per-brand scan budget (a real, positive cap), never the
  drafting cap; a drafting claim never reads the scan budget.
- Rate-limit share: the scan lane counts in `mkt:<mp>:<account>:scan:<op>` at its own rate, and
  the sync and scan lanes together stay inside the marketplace's published quota.
- Worker slots: the scan kinds run only on `scan`; nothing else does.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.adapters.amazon import constants as amazon_constants
from app.adapters.base import MarketplaceDisabled
from app.adapters.flipkart import constants as flipkart_constants
from app.core.config import Settings
from app.db.guard import TENANT_INFO_KEY
from app.repositories.ai_credit import CreditRow
from app.repositories.budget import (
    DRAFTING_KINDS,
    RESERVING_KINDS,
    SCAN_KIND,
    BudgetRepository,
    BudgetState,
)
from app.services.ai_credit import admission_refusal
from app.services.bulk_draft.budget import BULK_DRAFT_COST_ESTIMATE_USD, unstarted_usd
from app.workers import budget as worker_budget
from app.workers.budget import (
    HEALTH_SCAN_RESERVATION_USD,
    SCAN_BATCH_FIT,
    BudgetRefused,
    HealthScanLimits,
    outside_drafting_cap,
)
from app.workers.outbound_limiter import (
    PUBLISHED_RATES,
    SCAN_LANE,
    SCAN_LANE_WRITE_MESSAGE,
    SCAN_RATES,
    PgOutboundLimiter,
    bucket_key,
    lane_rates_fit,
    scan_rates,
)
from app.workers.policy import POLICIES
from app.workers.settings import QUEUE_CONCURRENCY
from mkos_schemas.enums import JobKind
from sqlalchemy.dialects import postgresql

TENANT = uuid.uuid4()
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000aa")
DAY = date(2026, 12, 8)
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
SCAN_LIMITS = HealthScanLimits(Decimal("0.50"), Decimal("2.00"))


@pytest.fixture(autouse=True)
def _no_dotenv(clean_env: Path) -> None:
    """Boot from the given env only."""


# ---- budget split: the statements ----


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one(self) -> Any:
        return self._value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _Session:
    def __init__(self) -> None:
        self.info = {TENANT_INFO_KEY: TENANT}
        self.executed: list[Any] = []

    async def execute(self, stmt: Any) -> _Result:
        self.executed.append(stmt)
        return _Result(Decimal("0") if len(self.executed) < 3 else None)


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return " ".join(str(compiled).split()), dict(compiled.params)


def _bound(params: dict[str, Any]) -> set[Any]:
    return {v for p in params.values() for v in (p if isinstance(p, list) else [p])}


def test_drafting_kinds_are_the_reserving_kinds_less_the_scan() -> None:
    assert JobKind.HEALTH_SCAN.value == SCAN_KIND == "health_scan"
    assert SCAN_KIND in RESERVING_KINDS  # the 0042 index predicate (test_0025) is unchanged
    assert set(DRAFTING_KINDS) == set(RESERVING_KINDS) - {SCAN_KIND}
    assert tuple(k for k in RESERVING_KINDS if k != SCAN_KIND) == DRAFTING_KINDS


async def test_tenant_state_leaves_scans_out() -> None:
    session = _Session()
    state = await BudgetRepository(session, TENANT).tenant_state(  # type: ignore[arg-type]
        DAY, default_cap=Decimal("2.5")
    )
    assert state == BudgetState(Decimal("0"), Decimal("0"), Decimal("2.5"))
    spent_sql, spent_params = _sql(session.executed[0])
    _, reserved_params = _sql(session.executed[1])
    # spent: a run with no job still counts; a run of a health_scan job does not. The scan test
    # is a NOT EXISTS correlated to each run's own job (the job_runs primary key, same tenant),
    # never a scan of the tenant's whole job history.
    assert spent_sql.startswith("SELECT coalesce(sum(agent_runs.cost_usd)")
    assert "FROM agent_runs WHERE agent_runs.tenant_id = " in spent_sql
    inner = spent_sql.split("agent_runs.job_id IS NULL OR NOT (EXISTS (", 1)[1]
    assert inner.split(" WHERE ", 1)[0].endswith("FROM job_runs")  # correlated, not a join
    assert (
        "WHERE job_runs.tenant_id = agent_runs.tenant_id AND job_runs.id = agent_runs.job_id "
        "AND job_runs.kind = "
    ) in inner
    assert "NOT IN" not in spent_sql
    assert SCAN_KIND in _bound(spent_params)
    # reserved: the drafting kinds only
    assert set(DRAFTING_KINDS) <= _bound(reserved_params)
    assert SCAN_KIND not in _bound(reserved_params)


async def test_scan_spend_still_counts_scans_only() -> None:
    session = _Session()
    await BudgetRepository(session, TENANT).health_scan_spend(DAY)  # type: ignore[arg-type]
    spent_sql, spent_params = _sql(session.executed[0])
    _, reserved_params = _sql(session.executed[1])
    assert "agent_runs.job_id IN" in spent_sql and SCAN_KIND in _bound(spent_params)
    assert _bound(reserved_params) >= {SCAN_KIND}
    assert not set(DRAFTING_KINDS) & _bound(reserved_params)


class _CapSession(_Session):
    def __init__(self, override: Decimal | None) -> None:
        super().__init__()
        self.override = override

    async def execute(self, stmt: Any) -> _Result:
        self.executed.append(stmt)
        return _Result(self.override)


@pytest.mark.parametrize(
    ("override", "expected"),
    [(None, "0.50"), ("0", "0"), ("0.10", "0.10"), ("0.50", "0.50"), ("5", "0.50")],
)
async def test_scan_cap_is_the_lower_of_the_scan_cap_and_the_override(
    override: str | None, expected: str
) -> None:
    session = _CapSession(None if override is None else Decimal(override))
    repo = BudgetRepository(session, TENANT)  # type: ignore[arg-type]
    assert await repo.scan_cap(Decimal("0.50")) == Decimal(expected)
    sql, params = _sql(session.executed[0])
    assert sql.startswith("SELECT tenants.llm_daily_budget_usd FROM tenants WHERE tenants.id = ")
    assert TENANT in _bound(params)


def test_platform_unstarted_prices_a_queued_scan_at_its_reservation() -> None:
    assert unstarted_usd({("health_scan", "health_scan"): 100}, BULK_DRAFT_COST_ESTIMATE_USD) == (
        HEALTH_SCAN_RESERVATION_USD * 100
    )


# ---- budget split: the claim ----


def test_outside_drafting_cap_never_refuses_the_brand() -> None:
    own = outside_drafting_cap(HEALTH_SCAN_RESERVATION_USD)
    amount = HEALTH_SCAN_RESERVATION_USD
    room = BudgetState(Decimal("0"), Decimal("0"), Decimal("12"))
    full = BudgetState(Decimal("12"), Decimal("0"), Decimal("12"))
    assert admission_refusal(CreditRow(), own, None, amount=amount, now=NOW) is None
    assert admission_refusal(CreditRow(), own, room, amount=amount, now=NOW) is None
    assert admission_refusal(CreditRow(), own, full, amount=amount, now=NOW) == "global"


class _ClaimWorld:
    """The claim's reads, faked: `drafting` and `scans` are the brand's days, `everyone` the
    platform's; records which sums the claim read."""

    def __init__(
        self, *, drafting: str, scans: str, everyone: str = "0", override: str | None = None
    ) -> None:
        self.drafting = Decimal(drafting)
        self.scans = Decimal(scans)
        self.everyone = Decimal(everyone)
        self.override = None if override is None else Decimal(override)
        self.read: list[str] = []
        self.reserved: list[Decimal] = []


def _install(monkeypatch: pytest.MonkeyPatch, world: _ClaimWorld) -> None:
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def unit_of_work(tenant_id: uuid.UUID) -> Any:
        yield object()

    @asynccontextmanager
    async def platform_scope() -> Any:
        yield object()

    class Budget:
        def __init__(self, session: Any, tenant_id: uuid.UUID) -> None:
            pass

        async def lock_tenant(self) -> None:
            pass

        async def lock_global(self) -> None:
            pass

        async def tenant_state(self, day: date, *, default_cap: Decimal) -> BudgetState:
            world.read.append("drafting")
            return BudgetState(world.drafting, Decimal(0), Decimal("2.5"))

        async def health_scan_spend(self, day: date) -> Decimal:
            world.read.append("scan")
            return world.scans

        async def scan_cap(self, scan_cap: Decimal) -> Decimal:
            if world.override is None:
                return scan_cap
            return min(scan_cap, world.override)

    class Credit:
        def __init__(self, session: Any) -> None:
            pass

        async def read(self) -> CreditRow:
            return CreditRow()

    class Jobs:
        def __init__(self, session: Any, tenant_id: uuid.UUID) -> None:
            pass

        async def reserve_cost(self, job_id: uuid.UUID, attempt: int, amount: Decimal) -> bool:
            world.reserved.append(amount)
            return True

    async def global_state(platform: Any, day: date, *, cap: Decimal) -> BudgetState:
        return BudgetState(world.everyone, Decimal(0), Decimal("12"))

    async def scan_spend(day: date) -> Decimal:
        return Decimal(0)

    monkeypatch.setattr(worker_budget, "unit_of_work", unit_of_work)
    monkeypatch.setattr(worker_budget, "platform_scope", platform_scope)
    monkeypatch.setattr(worker_budget, "BudgetRepository", Budget)
    monkeypatch.setattr(worker_budget, "AiCreditRepository", Credit)
    monkeypatch.setattr(worker_budget, "JobRunRepository", Jobs)
    monkeypatch.setattr(worker_budget, "global_state", global_state)
    monkeypatch.setattr(worker_budget, "platform_scan_spend", scan_spend)
    monkeypatch.setattr(worker_budget, "credit_refusal", lambda row, at: None)
    monkeypatch.setattr(worker_budget, "tenant_default_cap", lambda: Decimal("2.5"))
    monkeypatch.setattr(worker_budget, "platform_cap", lambda: Decimal("12"))


async def test_a_scan_claim_ignores_a_spent_drafting_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _ClaimWorld(drafting="2.5", scans="0")  # drafting used up, scan budget untouched
    _install(monkeypatch, world)
    ok = await worker_budget.reserve(
        TENANT,
        uuid.uuid4(),
        1,
        now=NOW,
        amount=HEALTH_SCAN_RESERVATION_USD,
        health_scan=SCAN_LIMITS,
    )
    assert ok and world.reserved == [HEALTH_SCAN_RESERVATION_USD]
    assert world.read == ["scan"]  # the drafting day is never read for a scan


async def test_a_drafting_claim_ignores_a_spent_scan_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _ClaimWorld(drafting="0", scans="0.50")  # scan budget used up
    _install(monkeypatch, world)
    ok = await worker_budget.reserve(TENANT, uuid.uuid4(), 1, now=NOW)
    assert ok and world.reserved == [worker_budget.GENERATION_RESERVATION_USD]
    assert world.read == ["drafting"]  # the scan budget is never read for drafting


async def test_a_scan_over_its_own_cap_is_refused_as_scan_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _ClaimWorld(drafting="0", scans="0.498")
    _install(monkeypatch, world)
    with pytest.raises(BudgetRefused) as caught:
        await worker_budget.reserve(
            TENANT,
            uuid.uuid4(),
            1,
            now=NOW,
            amount=HEALTH_SCAN_RESERVATION_USD,
            health_scan=SCAN_LIMITS,
        )
    assert caught.value.scope == "scan_tenant"
    assert world.reserved == []


@pytest.mark.parametrize(
    ("scans", "override", "expected"),
    [
        ("0.495", None, None),  # the 100th scan of a fresh day: 99 x 0.005 + 0.005 = 0.50
        ("0.4951", None, "scan_tenant"),  # no headroom past the 100th (M4-02)
        ("0", "0", "scan_tenant"),  # the brand's AI is switched off: no scan either
        ("0.095", "0.10", None),
        ("0.0951", "0.10", "scan_tenant"),
    ],
)
async def test_the_scan_claim_boundary(
    monkeypatch: pytest.MonkeyPatch, scans: str, override: str | None, expected: str | None
) -> None:
    world = _ClaimWorld(drafting="0", scans=scans, override=override)
    _install(monkeypatch, world)
    call = worker_budget.reserve(
        TENANT,
        uuid.uuid4(),
        1,
        now=NOW,
        amount=HEALTH_SCAN_RESERVATION_USD,
        health_scan=SCAN_LIMITS,
    )
    if expected is None:
        assert await call and world.reserved == [HEALTH_SCAN_RESERVATION_USD]
    else:
        with pytest.raises(BudgetRefused) as caught:
            await call
        assert caught.value.scope == expected and world.reserved == []
    assert "drafting" not in world.read


async def test_a_scan_still_respects_the_platform_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _ClaimWorld(drafting="0", scans="0", everyone="11.999")
    _install(monkeypatch, world)
    with pytest.raises(BudgetRefused) as caught:
        await worker_budget.reserve(
            TENANT,
            uuid.uuid4(),
            1,
            now=NOW,
            amount=HEALTH_SCAN_RESERVATION_USD,
            health_scan=SCAN_LIMITS,
        )
    assert caught.value.scope == "global"


async def test_scan_admission_reads_no_drafting_day(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _ClaimWorld(drafting="2.5", scans="0")
    _install(monkeypatch, world)
    amount = HEALTH_SCAN_RESERVATION_USD * 200
    assert await worker_budget.scan_admission(TENANT, NOW, amount=amount) is None
    assert world.read == []
    world.everyone = Decimal("11.5")
    assert await worker_budget.scan_admission(TENANT, NOW, amount=amount) == "global"


async def test_scan_admission_honours_the_credit_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _ClaimWorld(drafting="0", scans="0")
    _install(monkeypatch, world)
    monkeypatch.setattr(worker_budget, "credit_refusal", lambda row, at: "credit_exhausted")
    got = await worker_budget.scan_admission(TENANT, NOW, amount=HEALTH_SCAN_RESERVATION_USD)
    assert got == "credit_exhausted"


# ---- the scan budget is a real cap ----


def test_the_scan_budget_default_is_a_real_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in {
        "APP_ENV": "local",
        "APP_ROLE": "worker",
        "DATABASE_URL": "postgresql+psycopg://postgres:postgres@localhost:5432/marketplace_os",
    }.items():
        monkeypatch.setenv(key, value)
    settings = Settings(_env_file=None)
    cap = settings.health_scan_tenant_daily_budget_usd
    assert cap == Decimal("0.50")
    assert 0 < cap < Decimal(str(settings.llm_tenant_daily_budget_usd))
    # a 100-listing scan fits a fresh day (M4-02 Done-when), and a cap is a cap. No headroom:
    # 100 x 0.005 is exactly 0.50 (re-derive both once the engine's real cost is known)
    assert cap >= HEALTH_SCAN_RESERVATION_USD * SCAN_BATCH_FIT
    assert SCAN_BATCH_FIT == 100
    assert cap <= settings.health_scan_daily_budget_usd


# ---- rate-limit share ----


def test_bucket_names() -> None:
    assert bucket_key("amazon", ACCOUNT, "get") == f"mkt:amazon:{ACCOUNT}:get"
    assert bucket_key("amazon", ACCOUNT, "get", "scan") == f"mkt:amazon:{ACCOUNT}:scan:get"
    assert bucket_key("amazon", ACCOUNT, "get", "sync") == bucket_key("amazon", ACCOUNT, "get")
    assert SCAN_LANE == "scan"


def test_sync_and_scan_lanes_fit_the_published_quota() -> None:
    sync = {"amazon": amazon_constants.RATES, "flipkart": flipkart_constants.RATES}
    for marketplace, scan in SCAN_RATES.items():
        assert scan, marketplace
        assert lane_rates_fit(sync[marketplace], scan, PUBLISHED_RATES[marketplace]) == []
    assert dict(scan_rates("amazon")) == {"get": 1}
    assert dict(scan_rates("flipkart")) == {}  # no published quota: no scan lane


def test_lane_fit_guard_must_fail() -> None:
    assert lane_rates_fit({"get": 1}, {"get": 5}, {"get": 5}) == ["get"]
    assert lane_rates_fit({"get": 1}, {"get": 1, "put": 1}, {"get": 5}) == ["put"]
    assert lane_rates_fit({"get": 4}, {"get": 1}, {"get": 5}) == []


def test_the_scan_lane_only_reads() -> None:
    writes = {"put", "patch", "put_preview", "create", "update"}
    for scan in SCAN_RATES.values():
        assert not writes & set(scan)


class _Counter:
    def __init__(self) -> None:
        self.counts: dict[tuple[str, datetime], int] = {}

    async def increment(self, key: str, window: datetime) -> int:
        self.counts[(key, window)] = self.counts.get((key, window), 0) + 1
        return self.counts[(key, window)]


class _Clock:
    def __init__(self) -> None:
        self.now = 1_900_000_000.25
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay


async def test_scan_lane_counts_in_its_own_bucket() -> None:
    counter, clock = _Counter(), _Clock()
    scan = PgOutboundLimiter(
        "amazon",
        ACCOUNT,
        rates=scan_rates("amazon"),
        lane="scan",
        increment=counter.increment,
        clock=clock.clock,
        sleep=clock.sleep,
    )
    sync = PgOutboundLimiter(
        "amazon",
        ACCOUNT,
        rates=amazon_constants.RATES,
        increment=counter.increment,
        clock=clock.clock,
        sleep=clock.sleep,
    )
    first_scan = await scan.acquire("get")
    first_sync = await sync.acquire("get")
    # both admitted in the same window: the scan did not take the sync lane's call
    assert first_scan == first_sync and clock.sleeps == []
    keys = {key for key, _ in counter.counts}
    assert keys == {f"mkt:amazon:{ACCOUNT}:scan:get", f"mkt:amazon:{ACCOUNT}:get"}
    # a second scan call in the window waits for the next one (its own rate, 1/s)
    second = await scan.acquire("get")
    assert second == first_scan + 1 and len(clock.sleeps) == 1
    assert "scan" in repr(scan) and "scan" not in repr(sync)


async def test_scan_lane_refuses_a_write() -> None:
    counter = _Counter()
    scan = PgOutboundLimiter(
        "amazon", ACCOUNT, rates=scan_rates("amazon"), lane="scan", increment=counter.increment
    )
    for write in ("put", "patch"):
        with pytest.raises(MarketplaceDisabled) as caught:
            await scan.acquire(write)
        error = caught.value.report.errors[0]
        assert error.error_code == "NOT_IMPLEMENTED" and error.message == SCAN_LANE_WRITE_MESSAGE
    assert counter.counts == {}  # nothing counted
    # the sync lane keeps its old refusal of an unknown operation
    sync = PgOutboundLimiter("amazon", ACCOUNT, rates=amazon_constants.RATES)
    with pytest.raises(ValueError, match="unknown marketplace operation"):
        await sync.acquire("no_such_op")


# ---- own worker slots ----


def test_only_scan_kinds_run_on_the_scan_queue() -> None:
    on_scan = {kind for kind, policy in POLICIES.items() if policy.queue == "scan"}
    assert on_scan == {JobKind.HEALTH_SCAN, JobKind.MONITOR_PASS}
    for kind in (JobKind.LISTING_GENERATE, JobKind.BULK_IMPORT, JobKind.BRAND_EMBED):
        assert POLICIES[kind].queue != "scan"
    slots = dict(QUEUE_CONCURRENCY)
    assert slots["scan"] >= 1 and slots["default"] >= 1
    assert [name for name, _ in QUEUE_CONCURRENCY].count("scan") == 1
