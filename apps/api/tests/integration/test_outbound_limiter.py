"""S20 T13 (AC3; D3, D11; C5; G17): the Postgres outbound limiter per (marketplace, account,
operation), with an injected clock and sleep (deterministic, well under a second)."""

from __future__ import annotations

import asyncio
import contextlib
import math
import uuid
from collections import Counter
from collections.abc import AsyncIterator
from typing import Any

import psycopg
import pytest

from .conftest import LOCAL_HOSTS, Conn, libpq_url

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


class FakeTime:
    """One clock shared by every limiter; `sleep(d)` moves it to `max(now, start + d)`."""

    def __init__(self, start: float) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        start = self.now
        self.sleeps.append(delay)
        await asyncio.sleep(0)
        self.now = max(self.now, start + delay)


@pytest.fixture
async def limiter_db(db_settings: Any) -> AsyncIterator[None]:
    from app.db.session import dispose_engine

    yield
    await dispose_engine()


def _limiter(account: uuid.UUID, fake: FakeTime, **over: Any) -> Any:
    from app.workers.outbound_limiter import PgOutboundLimiter

    return PgOutboundLimiter(
        "amazon",
        account,
        rates=over.pop("rates", {"put": 1, "patch": 1, "get": 1}),
        sleep=fake.sleep,
        clock=fake.clock,
        **over,
    )


def _start() -> float:
    # a window range no other test uses: a random hour in 2031
    return 1_930_000_000.0 + uuid.uuid4().int % 3_000_000


async def test_outbound_limiter_two_adapters_40_calls(limiter_db: None) -> None:
    from tests.adapters.amazon_support import amazon_adapter, amazon_item
    from tests.support.fake_marketplace import build_fake

    app = build_fake()
    account = uuid.uuid4()
    fake = FakeTime(_start())
    admitted: list[float] = []

    class Recording:
        def __init__(self) -> None:
            self.inner = _limiter(account, fake)

        async def acquire(self, operation: str) -> float:
            window = float(await self.inner.acquire(operation))
            admitted.append(window)
            return window

    first, second = (amazon_adapter(app, limiter=Recording()) for _ in range(2))
    sent = amazon_item()
    from app.adapters.base import ListingNotFound

    async def worker(adapter: Any) -> None:
        for _ in range(20):
            with contextlib.suppress(ListingNotFound):
                await adapter.get_listing(sent.seller_sku)

    await asyncio.gather(worker(first), worker(second))
    per_window = Counter(admitted)
    assert len(admitted) == 40 and max(per_window.values()) <= 1
    assert len(app.state.fake.calls) == 40
    assert all(0 < s <= 1.0 for s in fake.sleeps)


async def test_outbound_limiter_other_account_independent(limiter_db: None) -> None:
    fake = FakeTime(_start())
    a, b = _limiter(uuid.uuid4(), fake), _limiter(uuid.uuid4(), fake)
    assert await a.acquire("put") == await b.acquire("put")  # same window, both admitted
    assert fake.sleeps == []
    await a.acquire("get")  # another operation is another bucket
    assert fake.sleeps == []


async def test_outbound_limiter_bounded_waits_rate_limited(limiter_db: None) -> None:
    from app.adapters.base import RateLimited

    fake = FakeTime(_start())

    async def always_full(key: str, window: Any) -> int:
        return 99

    limiter = _limiter(uuid.uuid4(), fake, increment=always_full)
    with pytest.raises(RateLimited) as caught:
        await limiter.acquire("put")
    assert len(fake.sleeps) == 30
    assert caught.value.report.error_code == "RATE_LIMITED"


async def test_outbound_limiter_autocommit_outside_business_tx(
    limiter_db: None, superuser_conn: Conn
) -> None:
    """A transaction holding a lock on the same counter row on another connection does not
    block `acquire` past its own statement: the increment autocommits on its own connection."""
    import os

    fake = FakeTime(_start())
    account = uuid.uuid4()
    limiter = _limiter(account, fake, rates={"put": 5, "patch": 1, "get": 1})
    window = await limiter.acquire("put")
    from datetime import UTC, datetime

    from app.workers.outbound_limiter import bucket_key

    with psycopg.connect(libpq_url(os.environ["DATABASE_URL"])) as other:
        other.execute("BEGIN")
        other.execute("SELECT 1")  # an open business transaction, holding nothing we need
        await asyncio.wait_for(limiter.acquire("put"), timeout=5)
        other.execute("ROLLBACK")
    row = superuser_conn.execute(
        "SELECT n FROM rate_limit_counters WHERE bucket_key = %s AND window_start = %s",
        [bucket_key("amazon", account, "put"), datetime.fromtimestamp(window, UTC)],
    ).fetchone()
    assert row == (2,)


def test_outbound_limiter_bucket_key_shape() -> None:
    from app.workers.outbound_limiter import bucket_key

    account = uuid.UUID("00000000-0000-0000-0000-000000000001")
    assert bucket_key("amazon", account, "put") == f"mkt:amazon:{account}:put"


def test_outbound_limiter_unknown_operation_refused() -> None:
    from app.workers.outbound_limiter import PgOutboundLimiter

    with pytest.raises(ValueError, match="at least 1"):
        PgOutboundLimiter("amazon", uuid.uuid4(), rates={"put": 0})
    limiter = PgOutboundLimiter("amazon", uuid.uuid4(), rates={"put": 1})
    with pytest.raises(ValueError, match="unknown"):
        asyncio.run(limiter.acquire("delete"))


async def test_outbound_limiter_flipkart(limiter_db: None, superuser_conn: Conn) -> None:
    """S22 T13 (AC6, AC12): two Flipkart adapters on one account, 40 creates: at most one call
    per 1 s window per operation, bucket `mkt:flipkart:<account>:create`, and a past-budget
    refusal reports from `flipkart_adapter`."""
    from app.adapters.base import RateLimited
    from app.adapters.flipkart.constants import RATES
    from app.workers.outbound_limiter import PgOutboundLimiter, bucket_key
    from tests.adapters.flipkart_support import fk_item, flipkart_adapter
    from tests.support.fake_marketplace import build_fake

    app = build_fake()
    account = uuid.uuid4()
    fake = FakeTime(_start())
    admitted: list[tuple[str, float]] = []

    class Recording:
        def __init__(self) -> None:
            self.inner = PgOutboundLimiter(
                "flipkart", account, rates=RATES, sleep=fake.sleep, clock=fake.clock
            )

        async def acquire(self, operation: str) -> float:
            window = float(await self.inner.acquire(operation))
            admitted.append((operation, window))
            return window

    first, second = (flipkart_adapter(app, limiter=Recording()) for _ in range(2))

    async def worker(adapter: Any) -> None:
        for _ in range(20):
            await adapter.create_listing(fk_item())

    await asyncio.gather(worker(first), worker(second))
    per_window = Counter(admitted)
    assert len(admitted) == 40 and max(per_window.values()) <= 1
    assert {op for op, _ in admitted} == {"create"}
    key = bucket_key("flipkart", account, "create")
    assert key == f"mkt:flipkart:{account}:create"
    rows = superuser_conn.execute(
        "SELECT count(*) FROM rate_limit_counters WHERE bucket_key = %s", [key]
    ).fetchone()
    assert rows is not None and rows != (0,)

    async def always_full(key: str, window: Any) -> int:
        return 99

    full = PgOutboundLimiter(
        "flipkart", account, rates=RATES, sleep=fake.sleep, clock=fake.clock,
        increment=always_full,
    )  # fmt: skip
    with pytest.raises(RateLimited) as caught:
        await full.acquire("create")
    (item,) = caught.value.report.errors
    assert item.source == "flipkart_adapter" and item.marketplace == "flipkart"


async def test_outbound_limiter_amazon_preview_bucket(limiter_db: None) -> None:
    """SI11 T5: a limiter built from the Amazon RATES admits `put_preview` in its own bucket
    (the per-name refusal of `acquire` would otherwise stop every dry run)."""
    from app.adapters.amazon.constants import RATES
    from app.workers.outbound_limiter import bucket_key

    account = uuid.uuid4()
    fake = FakeTime(_start())
    limiter = _limiter(account, fake, rates=RATES)
    await limiter.acquire("put_preview")
    await limiter.acquire("put")  # the write bucket is not the preview's
    assert fake.sleeps == []
    assert bucket_key("amazon", account, "put_preview").endswith(":put_preview")


# ---- v2-1 T2 (AC1): fractional windows over the real rate_limit_counters ----


def _aligned(per_s: float) -> float:
    return math.floor(_start() / per_s) * per_s


async def test_outbound_limiter_rate_1_per_60_shared_by_two_workers(limiter_db: None) -> None:
    """Two limiters (two workers) on one account and one clock admit one `report_create` per
    60 s window between them."""
    from app.adapters.rates import Rate

    account = uuid.uuid4()
    start = _aligned(60.0)
    fake = FakeTime(start)
    rates = {"report_create": Rate(1, 60)}
    a, b = _limiter(account, fake, rates=rates), _limiter(account, fake, rates=rates)
    assert await a.acquire("report_create") == start
    fake.now = start + 1
    assert await b.acquire("report_create") == start + 60
    assert fake.sleeps == [59.0]
    fake.now = start + 61
    assert await a.acquire("report_create") == start + 120


async def test_outbound_limiter_300_s_window_survives_the_prune(limiter_db: None) -> None:
    """The longest window (300 s): the 5-minute prune at window start + 299 s keeps the row, so
    another caller in that window is still held back."""
    from datetime import UTC, datetime

    from app.adapters.base import RateLimited
    from app.adapters.rates import RATE_WINDOW_MAX_S, Rate
    from app.repositories.rate_limits import prune
    from app.workers.periodic import RATE_LIMIT_KEEP

    assert RATE_LIMIT_KEEP.total_seconds() == RATE_WINDOW_MAX_S
    account = uuid.uuid4()
    start = _aligned(300.0)
    fake = FakeTime(start)
    rates = {"report_get": Rate(1, 300)}
    first = _limiter(account, fake, rates=rates)
    assert await first.acquire("report_get") == start
    fake.now = start + 299
    await prune(datetime.fromtimestamp(fake.now, UTC) - RATE_LIMIT_KEEP)
    second = _limiter(account, fake, rates=rates, max_waits=0)
    with pytest.raises(RateLimited):
        await second.acquire("report_get")  # the window's row is still there: full
