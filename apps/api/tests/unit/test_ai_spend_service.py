"""W3 SPEND-04: `services.ai_spend.get_ai_spend` on fakes (no database, no settings file).

- The switch is checked first: off, nothing else runs (no range, slot, admission or read).
- The order: switch, range, slot, admission (outside the unit of work), one bounded unit of work.
- Decision 18(a): `brand` is the drafting day only, `scans` the scan day against the brand's own
  scan cap (`scan_cap`, so an override below the limit shows), `total` = brand + scans, no cap.
- A statement timeout or a slow admission is `AnalyticsBudgetError`; any other DB error is not.
- The range rules and `resets_at`; no platform amount reaches the body (sentinel values).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from app.repositories.analytics import AnalyticsBudgetError
from app.repositories.budget import (
    AgentSpendRow,
    BudgetState,
    DaySpendRow,
    TagSpend,
)
from app.services import ai_spend
from app.services.analytics import AnalyticsRangeError, DateRange
from sqlalchemy.exc import DBAPIError

TENANT = UUID("11111111-1111-1111-1111-111111111111")
USER = UUID("22222222-2222-2222-2222-222222222222")
NOW = datetime(2026, 12, 14, 9, 30, tzinfo=UTC)
TODAY = NOW.date()
# platform figures that must never reach the body
PLATFORM_CAP = "777.777777"
PLATFORM_SCAN_CAP = "888.888888"
SCAN_LIMIT = Decimal("0.5")
FROM = TODAY - timedelta(days=6)
RANGE_READS = (
    f"spend_by_day:{FROM}:{TODAY}",
    f"spend_by_agent:{FROM}:{TODAY}",
    f"spend_by_tag:feature:{FROM}:{TODAY}",
    f"spend_by_tag:marketplace:{FROM}:{TODAY}",
    f"spend_by_tag:sku:{FROM}:{TODAY}",
)


def _settings(**over: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "ai_spend_view_enabled": "on",
        "listing_health_enabled": "on",
        "v2_pilot_tenant_ids": frozenset(),
        "health_scan_tenant_daily_budget_usd": SCAN_LIMIT,
        "health_scan_daily_budget_usd": Decimal(PLATFORM_SCAN_CAP),
        "llm_daily_budget_usd": float(PLATFORM_CAP),
        "llm_tenant_daily_budget_usd": 3.0,
    }
    values.update(over)
    return SimpleNamespace(**values)


class _Budget:
    def __init__(self, calls: list[str], scan_used: str, own_cap: str | None) -> None:
        self.calls = calls
        self.scan_used = Decimal(scan_used)
        self.own_cap = None if own_cap is None else Decimal(own_cap)
        # SPEND-05: the range reads (nothing spent unless a test sets them)
        self.days: list[DaySpendRow] = []
        self.agents: list[AgentSpendRow] = []
        self.tags: dict[str, TagSpend] = {}

    async def health_scan_spend(self, day: date) -> Decimal:
        self.calls.append(f"health_scan_spend:{day}")
        return self.scan_used

    async def scan_cap(self, limit: Decimal) -> Decimal:
        self.calls.append(f"scan_cap:{limit}")
        return limit if self.own_cap is None else min(limit, self.own_cap)

    async def spend_by_day(self, start: date, end: date) -> list[DaySpendRow]:
        self.calls.append(f"spend_by_day:{start}:{end}")
        return self.days

    async def spend_by_agent(self, start: date, end: date) -> list[AgentSpendRow]:
        self.calls.append(f"spend_by_agent:{start}:{end}")
        return self.agents

    async def spend_by_tag(self, tag: str, start: date, end: date) -> TagSpend:
        self.calls.append(f"spend_by_tag:{tag}:{start}:{end}")
        return self.tags.get(tag, TagSpend([], None))


class _World:
    """Records every step; each fake can be told to fail."""

    def __init__(
        self,
        *,
        brand: BudgetState | None = None,
        scan_used: str = "0.020000",
        own_cap: str | None = None,
        refusal: Any = None,
    ) -> None:
        self.calls: list[str] = []
        self.brand = brand or BudgetState(Decimal("0.4"), Decimal("0.1"), Decimal("3"))
        self.budget = _Budget(self.calls, scan_used, own_cap)
        self.refusal = refusal
        self.admit_delay = 0.0
        self.read_error: BaseException | None = None
        self.in_uow = False

    @asynccontextmanager
    async def inflight(self, tenant_id: UUID) -> AsyncIterator[None]:
        self.calls.append("inflight")
        try:
            yield
        finally:
            self.calls.append("inflight_release")

    async def admit(self, tenant_id: UUID, now: datetime) -> Any:
        assert not self.in_uow, "admit must run outside the unit of work"
        self.calls.append("admit")
        if self.admit_delay:
            await asyncio.sleep(self.admit_delay)
        return self.refusal

    @asynccontextmanager
    async def uow(self, tenant_id: UUID, *, user_id: UUID | None = None) -> AsyncIterator[Any]:
        assert tenant_id == TENANT and user_id == USER
        self.calls.append("uow")
        self.in_uow = True
        try:
            yield SimpleNamespace(session=object(), budget=self.budget)
        finally:
            self.in_uow = False

    async def tenant_state(self, uow: Any, now: datetime) -> BudgetState:
        self.calls.append("tenant_state")
        if self.read_error is not None:
            raise self.read_error
        return self.brand


class _Bounded:
    def __init__(self, world: _World) -> None:
        self.world = world

    def __call__(self, session: Any, tenant_id: UUID) -> _Bounded:
        assert tenant_id == TENANT
        return self

    async def one_snapshot(self) -> None:
        self.world.calls.append("one_snapshot")

    async def bounded(self) -> None:
        self.world.calls.append("bounded")


def _install(monkeypatch: pytest.MonkeyPatch, world: _World, **settings: Any) -> None:
    monkeypatch.setattr(ai_spend, "get_settings", lambda: _settings(**settings))
    monkeypatch.setattr(ai_spend, "utc_now", lambda: NOW)
    monkeypatch.setattr(ai_spend, "inflight", world.inflight)
    monkeypatch.setattr(ai_spend, "admit", world.admit)
    monkeypatch.setattr(ai_spend, "tenant_uow", world.uow)
    monkeypatch.setattr(ai_spend, "tenant_state", world.tenant_state)
    monkeypatch.setattr(ai_spend, "AnalyticsRepository", _Bounded(world))


async def _get(from_: date | None = None, to: date | None = None) -> dict[str, Any]:
    return await ai_spend.get_ai_spend(TENANT, USER, from_, to)


# ---- the switch comes first ----


@pytest.mark.parametrize(
    "over",
    [
        {"ai_spend_view_enabled": "off"},
        {"ai_spend_view_enabled": "pilot"},  # pilot, but not for this tenant
    ],
)
async def test_off_raises_before_any_read(monkeypatch: pytest.MonkeyPatch, over: Any) -> None:
    world = _World()
    _install(monkeypatch, world, **over)
    with pytest.raises(ai_spend.AiSpendOff):
        await _get(date(1, 1, 1), date(9999, 12, 31))  # a bad range is not even looked at
    assert world.calls == []


async def test_pilot_tenant_is_on(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World()
    _install(
        monkeypatch, world, ai_spend_view_enabled="pilot", v2_pilot_tenant_ids=frozenset({TENANT})
    )
    assert (await _get())["day"] == TODAY


# ---- the order ----


async def test_call_order(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World()
    _install(monkeypatch, world)
    await _get()
    assert world.calls == [
        "inflight",
        "admit",
        "uow",
        "one_snapshot",
        "bounded",
        "tenant_state",
        f"health_scan_spend:{TODAY}",
        f"scan_cap:{SCAN_LIMIT}",
        *RANGE_READS,
        "inflight_release",
    ]


async def test_a_bad_range_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World()
    _install(monkeypatch, world)
    with pytest.raises(AnalyticsRangeError):
        await _get(to=TODAY + timedelta(days=1))
    assert world.calls == []


# ---- decision 18(a) ----


async def test_brand_is_drafting_scans_own_cap_total_adds(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(scan_used="0.020000")
    _install(monkeypatch, world)
    body = await _get()
    assert body["brand"] == {
        "spent_usd": "0.400000",
        "reserved_usd": "0.100000",
        "used_usd": "0.500000",
        "cap_usd": "3.000000",
        "remaining_usd": "2.500000",
        "reached": False,
    }
    assert body["scans"] == {
        "spent_usd": None,
        "reserved_usd": None,
        "used_usd": "0.020000",
        "cap_usd": "0.500000",
        "remaining_usd": "0.480000",
        "reached": False,
    }
    assert body["total"] == {"used_usd": "0.520000"}  # amounts only, no cap


async def test_scan_cap_is_the_brands_own_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(scan_used="0", own_cap="0")  # an override of 0 stops scans too
    _install(monkeypatch, world)
    scans = (await _get())["scans"]
    assert scans["cap_usd"] == "0.000000" and scans["reached"] is True
    assert scans["remaining_usd"] == "0.000000"


async def test_over_the_cap_remaining_is_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(brand=BudgetState(Decimal("3.2"), Decimal("0"), Decimal("3")))
    _install(monkeypatch, world)
    brand = (await _get())["brand"]
    assert brand["remaining_usd"] == "0.000000" and brand["reached"] is True


@pytest.mark.parametrize(
    ("refusal", "expected"),
    [
        (None, "allowed"),
        ("tenant", "brand_cap"),
        ("global", "platform_cap"),
        ("credit_exhausted", "paused"),
        ("key_invalid", "paused"),
    ],
)
async def test_next_generation(
    monkeypatch: pytest.MonkeyPatch, refusal: Any, expected: str
) -> None:
    world = _World(refusal=refusal)
    _install(monkeypatch, world)
    assert (await _get())["next_generation"] == expected


def test_an_unknown_refusal_raises() -> None:
    with pytest.raises(ValueError, match="unknown"):
        ai_spend.next_generation("scan_tenant")  # type: ignore[arg-type]


async def test_scan_enabled_follows_listing_health(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World()
    _install(monkeypatch, world, listing_health_enabled="off")
    body = await _get()
    assert body["scan_enabled"] is False and body["scans"]["used_usd"] == "0.020000"


# ---- budget errors ----


class _OrigError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


@pytest.mark.parametrize("sqlstate", ["57014", "25P04"])
async def test_a_timeout_is_the_budget_error(
    monkeypatch: pytest.MonkeyPatch, sqlstate: str
) -> None:
    world = _World()
    world.read_error = DBAPIError("SELECT secret", {"p": "secret"}, _OrigError(sqlstate))
    _install(monkeypatch, world)
    with pytest.raises(AnalyticsBudgetError) as caught:
        await _get()
    assert "secret" not in str(caught.value) and caught.value.__cause__ is None
    assert world.calls[-1] == "inflight_release"


async def test_another_db_error_is_not_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World()
    world.read_error = DBAPIError("SELECT 1", {}, _OrigError("23505"))
    _install(monkeypatch, world)
    with pytest.raises(DBAPIError):
        await _get()


async def test_a_slow_admission_is_the_budget_error(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World()
    world.admit_delay = 1.0
    _install(monkeypatch, world)
    monkeypatch.setattr(ai_spend, "ADMIT_BUDGET_S", 0.01)
    with pytest.raises(AnalyticsBudgetError):
        await _get()
    assert "uow" not in world.calls and world.calls[-1] == "inflight_release"


# ---- range and resets_at ----


def test_range_rules() -> None:
    r = ai_spend.spend_range
    assert r(None, None, today=TODAY) == DateRange(TODAY - timedelta(days=6), TODAY)
    assert r(None, date(2026, 12, 1), today=TODAY) == DateRange(
        date(2026, 11, 25), date(2026, 12, 1)
    )
    assert r(date(2026, 12, 10), None, today=TODAY) == DateRange(date(2026, 12, 10), TODAY)
    assert r(TODAY - timedelta(days=30), TODAY, today=TODAY).start == date(2026, 11, 14)
    for args, field in [
        ((None, TODAY + timedelta(days=1)), "to"),
        ((TODAY, TODAY - timedelta(days=1)), "from"),
        ((TODAY - timedelta(days=31), TODAY), "to"),
        ((None, date(1, 1, 3)), "to"),
    ]:
        with pytest.raises(AnalyticsRangeError) as caught:
            r(*args, today=TODAY)
        assert caught.value.field == field


def test_a_range_reaching_the_job_purge_is_refused() -> None:
    """The drafting/scan split keys on the tenant's current `health_scan` job rows. Succeeded
    jobs are purged after `retention.JOB_DAYS` (failed ones are kept 180 days), so an older run
    of a succeeded scan would show as drafting spend: such a range is a 422, never a figure.
    The rule is `scan_cost_kept`'s: the day exactly `JOB_DAYS` back is partly purged."""
    from app.repositories.retention import JOB_DAYS

    r = ai_spend.spend_range
    oldest = TODAY - timedelta(days=JOB_DAYS - 1)
    assert r(oldest, oldest + timedelta(days=6), today=TODAY).start == oldest
    for args, field in [
        ((TODAY - timedelta(days=JOB_DAYS), TODAY - timedelta(days=JOB_DAYS - 6)), "from"),
        ((date(2026, 8, 1), date(2026, 8, 31)), "from"),
        ((None, TODAY - timedelta(days=JOB_DAYS - 3)), "to"),  # the default 7 days reach it
    ]:
        with pytest.raises(AnalyticsRangeError) as caught:
            r(*args, today=TODAY)
        assert caught.value.field == field


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 14, 0, 0, tzinfo=UTC), datetime(2026, 12, 15, tzinfo=UTC)),
        (
            datetime(2026, 12, 14, 23, 59, 59, 999999, tzinfo=UTC),
            datetime(2026, 12, 15, tzinfo=UTC),
        ),
        (datetime.fromisoformat("2026-12-15T05:00:00+05:30"), datetime(2026, 12, 15, tzinfo=UTC)),
    ],
)
def test_resets_at_is_the_next_utc_midnight(now: datetime, expected: datetime) -> None:
    assert ai_spend.next_midnight(now) == expected


def test_resets_at_needs_an_aware_time() -> None:
    with pytest.raises(ValueError):
        ai_spend.next_midnight(datetime(2026, 12, 14))


async def test_body_day_and_resets_at(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World()
    _install(monkeypatch, world)
    body = await _get()
    assert (body["day"], body["resets_at"]) == (TODAY, datetime(2026, 12, 15, tzinfo=UTC))
    assert (body["from"], body["to"]) == (TODAY - timedelta(days=6), TODAY)


# ---- no platform figure ----


async def test_no_platform_sentinel_in_the_body(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(refusal="global")
    _install(monkeypatch, world)
    text = json.dumps(await _get(), default=str)
    for sentinel in (PLATFORM_CAP, PLATFORM_SCAN_CAP, "777.77", "888.88"):
        assert sentinel not in text
    assert "platform" not in text.replace('"platform_cap"', "")


def test_usd_is_six_places_and_finite() -> None:
    assert ai_spend.usd(Decimal("0.0008")) == "0.000800"
    assert ai_spend.usd(Decimal("1")) == "1.000000"
    with pytest.raises(ValueError):
        ai_spend.usd(Decimal("NaN"))


def test_next_generation_matches_the_wire_literal() -> None:
    """The service cannot import the wire model (layers contract), so its `NextGeneration` is a
    copy: pinned equal here, or a new value would fail `AiSpendOut` at the router as a 500."""
    from typing import get_args

    from app.api.v1.schemas import analytics as wire

    values = set(get_args(ai_spend.NextGeneration))
    assert values == set(get_args(wire.NextGeneration))
    assert set(ai_spend.NEXT_GENERATION.values()) | {"allowed"} == values
