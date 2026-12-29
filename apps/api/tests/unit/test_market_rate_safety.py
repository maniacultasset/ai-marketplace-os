"""v2-6 W3CA-27 (PLAN AC5; CODE-PLAN T25): competitor refreshes across tenants stay inside
Amazon's published quotas.

The real `RATES`, a `PgOutboundLimiter` per marketplace account over an in-memory counter, the
real `SpApiClient` and `AmazonAdapter` behind the real `MarketReaderView`, and the refresh's own
reads (`market_data._read`), all on one fake clock that moves when something sleeps and by each
request's network time (`latency`: up to Amazon, then back; the quota fake counts the arrival).
The clock starts at several phases of the limiter windows, so a call can land at a window's end
and the next at the following window's start. Each
seller account has its own in-process fake marketplace with `enforce_quotas=True` (Amazon's
published rate and burst per operation): SP-API quotas are per selling partner, a seller id is
connected once across Kuinn (`uq_marketplace_accounts_marketplace_seller_id`), and the limiter's
bucket key is the account (`bucket_key`), so one account is one Amazon quota. The platform-wide
`market_read` lock runs refreshes one after another; the simulation runs them back to back the
same way.

1. One refresh: at most 1 `catalog_item_get`, at most 2 `catalog_keyword_search` HTTP calls (each
   fake search reply carries a `nextToken`, so an unbounded page loop would show) and 1
   `pricing_competitive_get` for the own item plus 10 comparables.
2. Ten refreshes back to back, on one account and across three tenants: no (account, operation,
   window) admits more than its rate, no wait passes `MAX_WAIT_S`, each refresh ends inside the
   read budget (and far inside the 1800 s `bulk_import` timeout), and the quota fakes answer no
   429.
3. Guard-must-fail: a pricing rate above Amazon's (in a copy of `RATES`) is throttled by the
   quota fake.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from app.adapters.amazon import constants as c
from app.adapters.capabilities import CapabilityMatrix
from app.adapters.market import MarketAmount
from app.adapters.rates import Rate, as_rate
from app.services.market_data.own_price import OwnPrice
from app.workers import market_data as job
from app.workers.market_readers import MarketReaderView
from app.workers.outbound_limiter import MAX_WAIT_S, PgOutboundLimiter
from mkos_schemas.enums import Marketplace
from mkos_schemas.marketplace_config import CapabilityRow
from tests.adapters.amazon_support import spapi_client
from tests.support.fake_marketplace import FakeConfig, build_fake

MARKET = "A21TJRUUN4KGV"
NODE = "1968255031"
ANCHOR = "B0ANCHOR01"
CATALOG_ITEM = "/catalog/2022-04-01/items/"
SEARCH = "/catalog/2022-04-01/items"
PRICING = "/products/pricing/v0/competitivePrice"
OPS = ("catalog_item_get", "catalog_keyword_search", "pricing_competitive_get")
# Amazon's published rate (requests a second) and burst, SP-API-FACTS §2.3-2.4
PUBLISHED = {
    "catalog_item_get": (2.0, 2),
    "catalog_keyword_search": (2.0, 2),
    "pricing_competitive_get": (0.5, 1),
}


# (clock phase past a 60 s boundary, per-request (up, down) network times, cycled)
CASES = [
    (0.0, ((0.0, 0.0),)),
    (0.0, ((0.1, 0.1),)),
    (0.0, ((0.2, 0.2),)),
    (0.4, ((0.5, 0.3),)),
    (1.9, ((0.05, 0.05),)),
    (3.9, ((0.2, 0.2),)),
    (2.7, ((0.6, 0.1), (0.0, 0.0), (0.3, 0.4))),
]


class Clock:
    def __init__(self, phase: float = 0.0) -> None:
        self.t = 1_800_000_000.0 + phase

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)


class Recording(httpx.AsyncBaseTransport):
    def __init__(
        self,
        inner: httpx.AsyncBaseTransport,
        clock: Clock,
        latency: tuple[tuple[float, float], ...] = ((0.0, 0.0),),
    ) -> None:
        self.inner = inner
        self.clock = clock
        self.latency = latency
        self.seen: list[tuple[str, str, int, float]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        up, down = self.latency[len(self.seen) % len(self.latency)]
        self.clock.t += up
        arrived = self.clock.t
        response = await self.inner.handle_async_request(request)
        self.seen.append((request.method, request.url.path, response.status_code, arrived))
        self.clock.t += down
        return response

    def ops(self) -> Counter[str]:
        out: Counter[str] = Counter()
        for _, path, _, _ in self.seen:
            if path.startswith(CATALOG_ITEM):
                out["catalog_item_get"] += 1
            elif path == SEARCH:
                out["catalog_keyword_search"] += 1
            elif path == PRICING:
                out["pricing_competitive_get"] += 1
        return out

    def throttled(self) -> int:
        return sum(1 for _, _, s, _ in self.seen if s == 429)


@dataclass
class Counted:
    counts: Counter[tuple[str, datetime]] = field(default_factory=Counter)

    async def increment(self, key: str, window: datetime) -> int:
        self.counts[(key, window)] += 1
        return self.counts[(key, window)]


@dataclass
class Seller:
    """One tenant's marketplace account: its own Amazon quota (fake) and limiter buckets."""

    account: uuid.UUID
    app: Any
    transport: Recording
    admitted: Counter[tuple[str, float]] = field(default_factory=Counter)
    waits: list[float] = field(default_factory=list)


@dataclass
class Sim:
    clock: Clock
    counter: Counted
    rates: dict[str, int | Rate]
    latency: tuple[tuple[float, float], ...] = ((0.0, 0.0),)
    sellers: list[Seller] = field(default_factory=list)


def raw_item(asin: str, rank: int) -> dict[str, Any]:
    return {
        "asin": asin,
        "summaries": [{"marketplaceId": MARKET, "itemName": f"Linen shirt {asin}", "brand": "B"}],
        "productTypes": [{"marketplaceId": MARKET, "productType": "SHIRT"}],
        "classifications": [
            {"marketplaceId": MARKET, "classifications": [{"classificationId": NODE}]}
        ],
        "salesRanks": [
            {
                "marketplaceId": MARKET,
                "classificationRanks": [{"classificationId": NODE, "rank": rank}],
            }
        ],
    }


def comps(n: int) -> list[str]:
    return [f"B0COMP{i:04d}" for i in range(n)]


async def control(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        assert (await client.post("/__control", json=body)).status_code == 200


async def seller(sim: Sim, *, matches: int = 50) -> Seller:
    """A seller's fake: the anchor, `matches` linen shirts (more than a page, so every search
    reply carries a `nextToken`), and a price for each."""
    app = build_fake(FakeConfig(enforce_quotas=True, clock=sim.clock.now))
    anchor = raw_item(ANCHOR, 3)
    del anchor["asin"]
    found = [raw_item(a, i + 1) for i, a in enumerate(comps(matches))]
    await control(
        app,
        spapi_catalog_item={ANCHOR: anchor},
        spapi_catalog_keywords={"linen": found},
        spapi_pricing={a: {"amount": "499.00"} for a in [ANCHOR, *comps(matches)]},
    )
    made = Seller(uuid.uuid4(), app, Recording(httpx.ASGITransport(app), sim.clock, sim.latency))
    sim.sellers.append(made)
    return made


def view(sim: Sim, s: Seller, *, unbounded_search: bool = False) -> MarketReaderView:
    from app.adapters.amazon.adapter import AmazonAdapter
    from app.adapters.error_map import ErrorMapper

    limiter = PgOutboundLimiter(
        "amazon",
        s.account,
        rates=sim.rates,
        sleep=sim.clock.sleep,
        clock=sim.clock.now,
        increment=sim.counter.increment,
    )
    real = limiter.acquire

    async def acquire(operation: str) -> float:
        before = sim.clock.t
        start = await real(operation)
        s.waits.append(sim.clock.t - before)
        s.admitted[(operation, start)] += 1
        return start

    limiter.acquire = acquire  # type: ignore[method-assign]
    client = spapi_client(s.app, limiter=limiter, sleep=sim.clock.sleep, transport=s.transport)
    if unbounded_search:  # the guard: a search that follows every nextToken
        search = client.search_catalog_keywords

        async def every_page(*args: Any, **kwargs: Any) -> Any:
            kwargs.pop("max_pages", None)
            return await search(*args, **kwargs)

        client.search_catalog_keywords = every_page
    return MarketReaderView(AmazonAdapter(client, ErrorMapper(())))


def plan(s: Seller) -> job.Plan:
    rows = {
        cap: CapabilityRow(capability=cap, access="yes", status="api_validated")
        for cap in ("catalog_search", "read_offer")
    }
    return job.Plan(
        listing_id=uuid.uuid4(),
        account_id=s.account,
        anchor_sku="SKU-1",
        anchor_asin=ANCHOR,
        own_asins=(ANCHOR,),
        own_brand="Acme",
        own_price=OwnPrice(
            MarketAmount("450.00", "INR"), "kuinn", datetime(2026, 12, 18, tzinfo=UTC)
        ),
        currency="INR",
        title="Linen shirt",
        search_terms=("linen",),
        clusters=(),
        template_type=None,
        capabilities=CapabilityMatrix(Marketplace.AMAZON, rows),
    )


def make_sim(
    monkeypatch: pytest.MonkeyPatch,
    phase: float = 0.0,
    latency: tuple[tuple[float, float], ...] = ((0.0, 0.0),),
) -> Sim:
    clock = Clock(phase)
    monkeypatch.setattr(job, "_monotonic", clock.now)
    return Sim(clock=clock, counter=Counted(), rates=dict(c.RATES), latency=latency)


@pytest.fixture
def sim(monkeypatch: pytest.MonkeyPatch) -> Iterator[Sim]:
    yield make_sim(monkeypatch)


async def refresh(sim: Sim, s: Seller, **kw: Any) -> tuple[Any, float]:
    """One refresh's reads, as the body runs them (its budget on the fake clock)."""
    reader = view(sim, s, **kw)
    started = sim.clock.t
    try:
        found = await job._read(reader, plan(s), started + job.MARKET_READ_BUDGET_S)
    finally:
        await reader.aclose()
    return found, sim.clock.t - started


def assert_within_rates(sim: Sim) -> None:
    for s in sim.sellers:
        for (operation, _start), admitted in s.admitted.items():
            assert admitted <= as_rate(sim.rates[operation]).calls, operation
        assert all(w <= MAX_WAIT_S for w in s.waits), max(s.waits)
        assert s.transport.throttled() == 0
        # Amazon's own bucket: in any span of t seconds at most burst + rate * t calls per op
        for op, (rate, burst) in PUBLISHED.items():
            times = sorted(t for m, p, st, t in s.transport.seen if _op(p) == op and st != 429)
            for i, first in enumerate(times):
                for j in range(i, len(times)):
                    assert j - i + 1 <= burst + rate * (times[j] - first) + 1e-9, op


def _op(path: str) -> str | None:
    if path.startswith(CATALOG_ITEM):
        return "catalog_item_get"
    if path == SEARCH:
        return "catalog_keyword_search"
    return "pricing_competitive_get" if path == PRICING else None


def test_published_quotas_match_the_fake_and_our_rates_are_slower() -> None:
    from tests.support.fake_marketplace import QUOTAS

    for op, (rate, burst) in PUBLISHED.items():
        assert QUOTAS[op] == (rate, float(burst))
        ours = as_rate(c.RATES[op])
        assert ours.calls / ours.per_s <= rate, op


async def test_one_refresh_makes_at_most_one_item_two_search_and_one_price_call(
    sim: Sim,
) -> None:
    s = await seller(sim)
    found, took = await refresh(sim, s)
    ops = s.transport.ops()
    assert ops["catalog_item_get"] == 1
    assert 1 <= ops["catalog_keyword_search"] <= 2
    assert ops["pricing_competitive_get"] == 1
    assert {m for m, _, _, _ in s.transport.seen} == {"GET"}
    assert found is not None and len(found.items) == 10 and found.partial is False
    assert took < job.MARKET_READ_BUDGET_S
    assert_within_rates(sim)


@pytest.mark.parametrize(
    ("title", "search_terms"),
    [("Linen, summer shirt", ()), ("Linen shirt", ("linen, summer", "l" * 150))],
)
async def test_a_comma_or_long_term_still_searches(
    sim: Sim, title: str, search_terms: tuple[str, ...]
) -> None:
    """The real client refuses a keyword with a comma or over 100 characters with a bare
    ValueError; the query the refresh builds never carries one, so the search goes out."""
    s = await seller(sim)
    reader = view(sim, s)
    try:
        found = await job._read(
            reader,
            dataclasses.replace(plan(s), title=title, search_terms=search_terms),
            sim.clock.t + job.MARKET_READ_BUDGET_S,
        )
    finally:
        await reader.aclose()
    assert found is not None
    assert found.query and all("," not in t and len(t) <= 100 for t in found.query)
    assert s.transport.ops()["catalog_keyword_search"] >= 1


async def test_an_unbounded_search_would_show(sim: Sim) -> None:
    """Guard-must-fail for case 1: a search that follows `nextToken` makes more than 2 calls."""
    s = await seller(sim, matches=100)
    await refresh(sim, s, unbounded_search=True)
    assert s.transport.ops()["catalog_keyword_search"] > 2


@pytest.mark.parametrize(("phase", "latency"), CASES)
async def test_ten_back_to_back_refreshes_on_one_account_stay_inside_the_quota(
    monkeypatch: pytest.MonkeyPatch, phase: float, latency: tuple[tuple[float, float], ...]
) -> None:
    sim = make_sim(monkeypatch, phase, latency)
    s = await seller(sim)
    for _ in range(10):
        found, took = await refresh(sim, s)
        assert found is not None and found.partial is False and found.pricing == "ok"
        assert took < job.MARKET_READ_BUDGET_S < 1800
    assert s.transport.ops()["pricing_competitive_get"] == 10
    assert_within_rates(sim)


@pytest.mark.parametrize(("phase", "latency"), CASES)
async def test_ten_refreshes_across_three_tenants_stay_inside_each_quota(
    monkeypatch: pytest.MonkeyPatch, phase: float, latency: tuple[tuple[float, float], ...]
) -> None:
    """The `market_read` lock runs them one after another, in tenant order A, B, C, A, ..."""
    sim = make_sim(monkeypatch, phase, latency)
    sellers = [await seller(sim) for _ in range(3)]
    for n in range(10):
        found, took = await refresh(sim, sellers[n % 3])
        assert found is not None and found.partial is False and found.pricing == "ok"
        assert took < job.MARKET_READ_BUDGET_S
    assert [s.transport.ops()["pricing_competitive_get"] for s in sellers] == [4, 3, 3]
    assert_within_rates(sim)


async def test_a_pricing_rate_above_amazons_is_throttled(sim: Sim) -> None:
    """Guard-must-fail for case 2: our limiter at 5 price calls a second lets back-to-back
    refreshes past Amazon's 0.5/s burst 1, and the quota fake answers 429."""
    sim.rates = {**c.RATES, "pricing_competitive_get": 5}
    s = await seller(sim)
    for _ in range(3):
        await refresh(sim, s)
    assert s.transport.throttled() >= 1
