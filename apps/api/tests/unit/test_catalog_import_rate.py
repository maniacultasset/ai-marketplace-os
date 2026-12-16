"""v2-1 T25 (AC9; D15, D16; B9): the catalog import at 10,000 SKUs stays inside Amazon's quotas.

The real `RATES`, a `PgOutboundLimiter` over an in-memory counter, the real `SpApiClient` and
`AmazonAdapter` over the in-process fake with `enforce_quotas=True` (Amazon's published rate and
burst per op), and `run_catalog_import`, all on one fake clock that only moves when something
sleeps. The unit of work is a fake (no database); the snapshot writes are counted."""

from __future__ import annotations

import itertools
import math
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from app.adapters.amazon import constants as amazon_constants
from app.adapters.amazon import constants as c
from app.adapters.rates import Rate, as_rate
from app.services import listing_snapshots
from app.workers import catalog_import as job
from app.workers.catalog_readers import CatalogReaderView
from app.workers.outbound_limiter import PgOutboundLimiter
from app.workers.registry import JobContext
from mkos_schemas.enums import JobKind
from tests.adapters.amazon_support import SELLER, spapi_client
from tests.support.fake_marketplace import FakeConfig, build_fake

TENANT = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000000e1")
ACCOUNT = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000000e2")
JOB = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000000e3")
DOC_BASE = "https://reports.fake.amazonaws.com"
T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
SEARCH = f"/listings/2021-08-01/items/{SELLER}"


class Clock:
    def __init__(self) -> None:
        self.t = 1_800_000_000.0
        self.start = self.t

    def now(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += max(0.0, seconds)

    def wall(self) -> datetime:
        return T0 + timedelta(seconds=self.t - self.start)


class Recording(httpx.AsyncBaseTransport):
    """The client's transport, recording each (method, path, status)."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.seen: list[tuple[str, str, int]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self.inner.handle_async_request(request)
        self.seen.append((request.method, request.url.path, response.status_code))
        return response

    def count(self, method: str, prefix: str) -> int:
        return sum(1 for m, p, _ in self.seen if m == method and p.startswith(prefix))

    def throttled(self) -> int:
        return sum(1 for _, _, s in self.seen if s == 429)


@dataclass
class Counted:
    """The in-memory limiter counter, plus every admitted (operation, window start)."""

    counts: Counter[tuple[str, datetime]] = field(default_factory=Counter)
    admitted: Counter[tuple[str, float]] = field(default_factory=Counter)

    async def increment(self, key: str, window: datetime) -> int:
        self.counts[(key, window)] += 1
        return self.counts[(key, window)]


async def public(host: str) -> list[str]:
    return ["52.95.1.1"]


@dataclass
class Sim:
    clock: Clock
    app: Any
    transport: Recording
    counter: Counted
    rates: dict[str, int | Rate]
    recorded: list[str] = field(default_factory=list)
    saved: list[dict[str, Any]] = field(default_factory=list)
    content_s: float = 0.0


def _adapter(sim: Sim) -> Any:
    from app.adapters.amazon.adapter import AmazonAdapter
    from app.adapters.error_map import ErrorMapper

    limiter = PgOutboundLimiter(
        "amazon",
        ACCOUNT,
        rates=sim.rates,
        sleep=sim.clock.sleep,
        clock=sim.clock.now,
        increment=sim.counter.increment,
    )
    real = limiter.acquire

    async def acquire(operation: str) -> float:
        start = await real(operation)
        sim.counter.admitted[(operation, start)] += 1
        return start

    limiter.acquire = acquire  # type: ignore[method-assign]
    client = spapi_client(sim.app, limiter=limiter, sleep=sim.clock.sleep, transport=sim.transport)
    return AmazonAdapter(
        client,
        ErrorMapper(()),
        report_transport=httpx.ASGITransport(sim.app),
        report_resolver=public,
    )


async def _control(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        assert (await client.post("/__control", json=body)).status_code == 200


def _sim(rates: dict[str, int | Rate] | None = None) -> Sim:
    clock = Clock()
    app = build_fake(FakeConfig(report_doc_base=DOC_BASE, enforce_quotas=True, clock=clock.now))
    return Sim(
        clock=clock,
        app=app,
        transport=Recording(httpx.ASGITransport(app)),
        counter=Counted(),
        rates=dict(rates or c.RATES),
    )


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Wire `run_catalog_import` to a simulation: its clock, a fake unit of work, the view."""
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    monkeypatch.setenv("CATALOG_IMPORT_ENABLED", "on")
    get_settings.cache_clear()

    def wire(sim: Sim) -> None:
        result: dict[str, Any] = {"value": None}

        @dataclass
        class Row:
            entity_type: str = "catalog_import"
            entity_id: uuid.UUID = ACCOUNT

            @property
            def result_json(self) -> Any:
                return result["value"]

        @dataclass
        class Account:
            id: uuid.UUID = ACCOUNT
            marketplace: str = "amazon"
            status: str = "active"

        class Jobs:
            async def get_by_id(self, _id: uuid.UUID) -> Row:
                return Row()

            async def set_result(self, _id: uuid.UUID, _a: int, value: dict[str, Any]) -> bool:
                result["value"] = value
                sim.saved.append(value)
                if value.get("phase") == "content" and value.get("next_index") == 0:
                    sim.content_s = sim.clock.t
                return True

        class Accounts:
            async def active_by_id(self, _id: uuid.UUID) -> Account:
                return Account()

        class Items:
            async def listing_ids_by_sku(self, _a: uuid.UUID, _s: Any) -> dict[str, uuid.UUID]:
                return {}

        class Uow:
            job_runs = Jobs()
            marketplace_accounts = Accounts()
            listing_items = Items()

        @asynccontextmanager
        async def tenant_uow(_tenant: uuid.UUID, **_: Any) -> AsyncIterator[Uow]:
            yield Uow()

        async def record(_uow: Any, **kwargs: Any) -> None:
            sim.recorded.extend(s.seller_sku for s, _ in kwargs["items"])

        async def open_reader(_t: uuid.UUID, _a: uuid.UUID) -> CatalogReaderView:
            return CatalogReaderView(_adapter(sim))

        monkeypatch.setattr(job, "tenant_uow", tenant_uow)
        monkeypatch.setattr(listing_snapshots, "record", record)
        monkeypatch.setattr(job, "open_catalog_reader", open_reader)
        monkeypatch.setattr(job, "_sleep", sim.clock.sleep)
        monkeypatch.setattr(job, "_now", sim.clock.wall)
        monkeypatch.setattr(job, "_monotonic", sim.clock.now)

    yield wire
    get_settings.cache_clear()


def ctx() -> JobContext:
    payload = {"op": "catalog_import", "marketplace_account_id": str(ACCOUNT)}
    return JobContext(JOB, TENANT, JobKind.BULK_IMPORT, "req-rate", payload)


def catalog(n: int, prefix: str = "SKU") -> list[dict[str, Any]]:
    return [{"sku": f"{prefix}-{i:05d}", "price": "499.00"} for i in range(n)]


def _assert_windows_within_rates(sim: Sim) -> None:
    for (operation, _start), admitted in sim.counter.admitted.items():
        assert admitted <= as_rate(sim.rates[operation]).calls, operation


async def test_10000_skus_one_report_500_searches_no_throttle(wired: Any) -> None:
    sim = _sim()
    wired(sim)
    await _control(
        sim.app,
        spapi_report={"states": ["IN_QUEUE", "IN_PROGRESS", "DONE"]},
        spapi_catalog_listings={"rows": catalog(10_000)},
    )
    out = await job.run_catalog_import(ctx())
    assert out.result is not None and out.result["phase"] == "done", out.result
    assert out.result["skus_done"] == 10_000 and out.result["partial"] is False
    t = sim.transport
    assert t.count("POST", c.REPORTS_PATH) == 1
    assert t.count("GET", c.REPORT_DOCUMENTS_PATH) <= 2
    assert t.count("GET", SEARCH) == 500
    assert t.throttled() == 0
    # no (operation, window) pair admitted more than its rate
    _assert_windows_within_rates(sim)
    # the content phase took at most 600 s of fake time
    assert sim.clock.t - sim.content_s <= 600
    assert len(sim.recorded) == 10_000


async def test_10001_skus_read_the_first_10000_and_is_partial(
    wired: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # the same rule at a tenth of the size (the 10,000 run above proves the rates)
    monkeypatch.setattr(amazon_constants, "MAX_CATALOG_SKUS", 1_000)
    sim = _sim()
    wired(sim)
    await _control(sim.app, spapi_report={"states": ["DONE"]},
                   spapi_catalog_listings={"rows": catalog(1_001)})  # fmt: skip
    out = await job.run_catalog_import(ctx())
    assert out.result is not None
    assert out.result["partial"] is True and out.result["skus_total"] == 1_000
    assert "SKU-01000" not in sim.recorded and len(sim.recorded) == 1_000
    sent = [p for m, p, _ in sim.transport.seen if m == "GET" and p == SEARCH]
    assert len(sent) == 50


async def test_whole_second_rates_would_be_throttled_by_amazon() -> None:
    """Guard-must-fail for the fractional rate: at `1` (a call a second) the 16th back-to-back
    createReport passes Amazon's burst of 15 and is throttled; `Rate(1, 60)` admits one a minute,
    so the quota bucket refills between calls."""
    whole = _sim({**c.RATES, "report_create": 1})
    adapter = _adapter(whole)
    for _ in range(16):
        try:
            await adapter.start_catalog_export()
        except Exception:
            break
    assert whole.transport.throttled() >= 1

    real = _sim()
    adapter = _adapter(real)
    for _ in range(16):
        await adapter.start_catalog_export()
    assert real.transport.throttled() == 0
    _assert_windows_within_rates(real)
    starts = sorted(s for (op, s) in real.counter.admitted if op == "report_create")
    assert all(b - a >= 60 for a, b in itertools.pairwise(starts))


async def test_hostile_catalog_stays_inside_the_call_budget_and_time(
    wired: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B9: 10,000 comma SKUs plus 2,000 padded SKUs that force halving. The padding is scaled
    down with the search reply cap (64 KiB cap, 5 KiB a SKU: 20 pass the cap, 10 fit), so the
    run moves megabytes, not gigabytes; the call counts are the real constants'."""
    monkeypatch.setattr(c, "LISTINGS_SEARCH_MAX_BODY", 64 * 1024)
    sim = _sim()
    wired(sim)
    comma = [{"sku": f"C,{i:05d}"} for i in range(10_000)]
    padded = catalog(2_000, "PAD")
    await _control(
        sim.app,
        spapi_report={"states": ["DONE"]},
        spapi_catalog_listings={"rows": comma + padded},
        spapi_search_oversize={r["sku"]: 5 * 1024 for r in padded},
    )
    for row in comma[: c.MAX_SINGLE_GETS]:  # the GETs the budget allows find their item
        sim.app.state.fake.spapi_items[(SELLER, row["sku"])] = {
            "productType": "SHIRT",
            "attributes": {"item_name": [{"value": "A comma SKU"}]},
            "issues": [],
        }
    out = await job.run_catalog_import(ctx())
    assert out.result is not None and out.result["phase"] == "done", out.result
    item_gets = sum(
        1 for m, p, _ in sim.transport.seen if m == "GET" and p.startswith(SEARCH + "/")
    )
    searches = sim.transport.count("GET", SEARCH) - item_gets
    assert item_gets <= c.MAX_SINGLE_GETS
    assert searches <= math.ceil(2_000 / 20) + c.MAX_EXTRA_SEARCH_CALLS
    reasons = out.result["skipped_reasons"]
    assert reasons["single_get_cap"] == 10_000 - c.MAX_SINGLE_GETS
    assert sim.clock.t - sim.content_s <= c.CATALOG_IMPORT_BUDGET_S
    assert sim.transport.throttled() == 0
    _assert_windows_within_rates(sim)
