"""v2-1 T1 (AC1; PLAN B3, D16): the outbound limiter's per-operation windows, with a fake clock,
a fake sleep and an in-memory counter keyed on (bucket, window start). An int rate keeps today's
1 s windows and 30-wait bound; a `Rate(calls, per_s)` has a fractional window and a wait budget of
`min(max_waits x window, 120 s)`."""

from __future__ import annotations

import math
import uuid
from collections import Counter
from datetime import datetime
from typing import Any

import pytest
from app.adapters.base import RateLimited
from app.adapters.rates import RATE_WINDOW_MAX_S, Rate, as_rate
from app.workers import outbound_limiter as ol
from app.workers.outbound_limiter import MAX_WAIT_S, PgOutboundLimiter, bucket_key
from hypothesis import given, settings
from hypothesis import strategies as st

ACCOUNT = uuid.UUID("00000000-0000-0000-0000-0000000000a1")


class World:
    """One clock, one sleep and one counter table shared by every limiter (the "workers")."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now
        self.counts: Counter[tuple[str, datetime]] = Counter()
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay

    async def increment(self, key: str, window_start: datetime) -> int:
        self.counts[(key, window_start)] += 1
        return self.counts[(key, window_start)]

    def limiter(self, rates: Any, **over: Any) -> PgOutboundLimiter:
        return PgOutboundLimiter(
            "amazon",
            ACCOUNT,
            rates=rates,
            sleep=self.sleep,
            clock=self.clock,
            increment=self.increment,
            **over,
        )


async def test_int_rate_second_call_waits_to_the_next_second() -> None:
    world = World(1_000.25)
    limiter = world.limiter({"get": 1})
    assert await limiter.acquire("get") == 1_000.0
    assert await limiter.acquire("get") == 1_001.0
    assert world.sleeps == [0.75]


async def test_int_rate_bucket_and_window_rows_unchanged() -> None:
    world = World(1_000.5)
    limiter = world.limiter({"get": 1})
    await limiter.acquire("get")
    ((key, start),) = world.counts
    assert key == bucket_key("amazon", ACCOUNT, "get") == f"mkt:amazon:{ACCOUNT}:get"
    assert start.timestamp() == 1_000.0


async def test_int_rate_raises_after_exactly_30_waits() -> None:
    world = World(1_000.0)

    async def full(key: str, window_start: datetime) -> int:
        return 2

    limiter = PgOutboundLimiter(
        "amazon",
        ACCOUNT,
        rates={"get": 1},
        sleep=world.sleep,
        clock=world.clock,
        increment=full,
    )
    with pytest.raises(RateLimited):
        await limiter.acquire("get")
    assert len(world.sleeps) == 30
    assert math.isclose(sum(world.sleeps), 30.0)


async def test_rate_1_per_60_second_call_waits_to_t60() -> None:
    world = World(0.0)
    limiter = world.limiter({"report_create": Rate(1, 60)})
    assert await limiter.acquire("report_create") == 0.0
    world.now = 1.0
    assert await limiter.acquire("report_create") == 60.0
    assert world.sleeps == [59.0]


async def test_rate_1_per_60_wait_budget_is_120_s() -> None:
    world = World(0.0)
    rates = {"report_create": Rate(1, 60)}
    first, second, third, fourth = (world.limiter(rates) for _ in range(4))
    assert await first.acquire("report_create") == 0.0
    world.now = 1.0
    assert await second.acquire("report_create") == 60.0
    world.now = 1.0
    world.sleeps.clear()
    assert await third.acquire("report_create") == 120.0  # 59 + 60 = 119 s slept
    world.now = 1.0
    world.sleeps.clear()
    with pytest.raises(RateLimited):
        await fourth.acquire("report_create")  # 59 + 60 + 60 would pass 120 s
    assert sum(world.sleeps) <= MAX_WAIT_S
    assert world.sleeps == [59.0, 60.0]


async def test_budget_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the time budget lifted, the same fourth caller sleeps past 120 s."""
    monkeypatch.setattr(ol, "MAX_WAIT_S", 1e9)
    world = World(0.0)
    rates = {"report_create": Rate(1, 60)}
    for _ in range(3):
        world.now = 1.0
        await world.limiter(rates).acquire("report_create")
    world.now = 1.0
    world.sleeps.clear()
    assert await world.limiter(rates).acquire("report_create") == 180.0
    assert sum(world.sleeps) > 120


async def test_rate_2_per_10_admits_two_per_window() -> None:
    world = World(0.0)
    limiter = world.limiter({"op": Rate(2, 10)})
    assert await limiter.acquire("op") == 0.0
    assert await limiter.acquire("op") == 0.0
    assert await limiter.acquire("op") == 10.0
    assert world.sleeps == [10.0]


async def test_a_spaced_rate_sends_at_the_end_of_its_window() -> None:
    """v2-6 W3CA-27: a fixed window lets one call go at a window's end and the next at the
    following window's start; a spaced rate holds each admitted call to its window's end, so two
    sends are at least one window apart from any start phase."""
    world = World(1.9)
    limiter = world.limiter({"op": Rate(1, 3, spaced=True)})
    starts: list[float] = []
    sent: list[float] = []
    for _ in range(4):
        starts.append(await limiter.acquire("op"))
        sent.append(world.now)
    assert starts == [0.0, 3.0, 6.0, 9.0]
    assert sent == [3.0, 6.0, 9.0, 12.0]


async def test_a_spaced_rate_late_and_early_calls_stay_a_window_apart() -> None:
    """Guard-must-fail pair: the plain `Rate(1, 3)` lets calls at 2.9 and 3.0 through."""
    for spaced, gap_ok in ((False, False), (True, True)):
        world = World(2.9)
        limiter = world.limiter({"op": Rate(1, 3, spaced=spaced)})
        await limiter.acquire("op")
        first = world.now
        world.now = max(world.now, 3.0)
        await limiter.acquire("op")
        assert (world.now - first >= 3.0) is gap_ok


def test_a_spaced_rate_admits_one_call() -> None:
    with pytest.raises(ValueError):
        Rate(2, 3, spaced=True)
    assert Rate(1, 3, spaced=True) != Rate(1, 3)
    assert as_rate(1) == Rate(1, 1.0, spaced=False)


@pytest.mark.parametrize(
    ("calls", "per_s"),
    [(1, 0), (0, 1), (1, -1), (1, math.nan), (1, math.inf), (1, 301), (True, 1)],
)
def test_rate_boundaries_refused(calls: Any, per_s: float) -> None:
    with pytest.raises(ValueError):
        Rate(calls, per_s)


def test_rate_boundaries_accepted() -> None:
    assert Rate(1, 300).per_s == RATE_WINDOW_MAX_S
    assert as_rate(3) == Rate(3, 1.0)
    assert as_rate(Rate(1, 60)) == Rate(1, 60.0)
    with pytest.raises(ValueError):
        as_rate(0)
    with pytest.raises(ValueError):
        as_rate(1.5)  # type: ignore[arg-type]


def test_invalid_rate_refused_at_construction() -> None:
    world = World()
    with pytest.raises(ValueError):
        world.limiter({"get": 0})


async def test_unknown_operation_still_refused() -> None:
    limiter = World().limiter({"get": 1})
    with pytest.raises(ValueError, match="unknown marketplace operation"):
        await limiter.acquire("delete")


def test_window_bound_equals_the_prune_keep() -> None:
    from app.workers.periodic import RATE_LIMIT_KEEP

    assert RATE_LIMIT_KEEP.total_seconds() == RATE_WINDOW_MAX_S


@settings(max_examples=60, deadline=None)
@given(
    calls=st.integers(min_value=1, max_value=5),
    per_s=st.sampled_from([1.0, 2.0, 10.0, 30.0, 60.0]),
    arrivals=st.lists(st.floats(min_value=0, max_value=200, allow_nan=False), max_size=25),
)
async def test_no_window_admits_more_than_calls(
    calls: int, per_s: float, arrivals: list[float]
) -> None:
    world = World(0.0)
    admitted: Counter[float] = Counter()
    for at in sorted(arrivals):
        world.now = max(world.now, at)
        try:
            start = await world.limiter({"op": Rate(calls, per_s)}).acquire("op")
        except RateLimited:
            continue
        admitted[start] += 1
    assert all(n <= calls for n in admitted.values())


# ---- v2-1 T3 (AC9; D15): the Amazon RATES rows ----

# Amazon's published rates in calls per second (SP-API-FACTS §2.2-2.3), for the new read ops
PUBLISHED_PER_S = {
    "listings_search": 5.0,
    "report_create": 0.0167,
    "report_get": 2.0,
    "report_document_get": 0.0167,
    "catalog_keyword_search": 2.0,
    # v2-6 W3CA-16 (SP-API-FACTS §2.3-2.4): getCatalogItem 2 req/s, getCompetitivePricing 0.5 req/s
    "catalog_item_get": 2.0,
    "pricing_competitive_get": 0.5,
}


def test_every_amazon_rate_is_valid() -> None:
    from app.adapters.amazon import constants as c

    for value in c.RATES.values():
        as_rate(value)
    assert tuple(c.RATES) == c.OPERATIONS


def test_new_ops_at_or_below_amazon_published_rate() -> None:
    from app.adapters.amazon import constants as c

    for op, published in PUBLISHED_PER_S.items():
        rate = as_rate(c.RATES[op])
        assert rate.calls / rate.per_s <= published, op
    assert c.RATES["report_create"] == Rate(1, 60)
    assert c.RATES["report_document_get"] == Rate(1, 60)
    assert c.RATES["pricing_competitive_get"] == Rate(1, 3, spaced=True)


async def test_amazon_limiter_accepts_the_new_ops() -> None:
    from app.adapters.amazon import constants as c

    world = World(0.0)
    limiter = world.limiter(c.RATES)
    for op in PUBLISHED_PER_S:
        await limiter.acquire(op)
    # only the spaced pricing op waits, to the end of its first 3 s window (W3CA-27)
    assert world.sleeps == [3.0]
