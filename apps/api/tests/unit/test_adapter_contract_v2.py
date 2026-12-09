"""Week 1 item 6 (DOC 2.11 "Every method", M2-02 done-when): the adapter contract legs every
marketplace client and adapter keeps: pagination, auth refresh, rate limits (backoff and
`Retry-After`), timeouts and error normalisation, with typed results, never a bare bool.

Amazon and Flipkart run over `httpx.MockTransport` (no network, no shared fake edits); the fake
marketplace app only issues the tokens the clients send.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from app.adapters.base import (
    RETRY_AFTER_MAX_S,
    THROTTLE_BUDGET_S,
    AuthExpired,
    MarketplaceAmbiguous,
    MarketplaceUnavailable,
    RateLimited,
    retry_after_s,
    throttle_wait,
)
from tests.adapters.amazon_support import FakeTokens, FixedRng, spapi_client
from tests.adapters.flipkart_support import flipkart_client
from tests.support.fake_marketplace import build_fake

Handler = Callable[[httpx.Request], httpx.Response]
BODY = {"productType": "KURTA", "requirements": "LISTING", "attributes": {}}


def _replies(*answers: httpx.Response | Exception) -> tuple[httpx.MockTransport, list[httpx.Request]]:  # fmt: skip
    """A transport answering each request with the next answer (an exception is raised)."""
    seen: list[httpx.Request] = []
    queue = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return httpx.MockTransport(handler), seen


def _throttled(retry_after: str | None = None) -> httpx.Response:
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return httpx.Response(429, json={"errors": [{"code": "QuotaExceeded"}]}, headers=headers)


OK = httpx.Response(200, json={})


def _amazon(transport: httpx.MockTransport, **over: Any) -> Any:
    return spapi_client(build_fake(), transport=transport, rng=FixedRng(0.25), **over)


def _flipkart(transport: httpx.MockTransport, **over: Any) -> Any:
    return flipkart_client(build_fake(), transport=transport, rng=FixedRng(0.25), **over)


async def _amazon_get(client: Any) -> Any:
    return await client.get("SKU-1")


async def _flipkart_get(client: Any) -> Any:
    return await client.get(["SKU-1"])


Build = Callable[..., Any]
Call = Callable[[Any], Awaitable[Any]]
CLIENTS: dict[str, tuple[Build, Call]] = {
    "amazon": (_amazon, _amazon_get),
    "flipkart": (_flipkart, _flipkart_get),
}


# ---- rate limits: backoff and Retry-After ----


def test_retry_after_seconds_only() -> None:
    assert retry_after_s(None) is None
    assert retry_after_s("7") == 7.0
    assert retry_after_s(" 2.5 ") == 2.5
    assert retry_after_s("600") == 600.0  # read as sent; `throttle_wait` decides
    assert retry_after_s("Wed, 21 Oct 2026 07:28:00 GMT") is None
    assert retry_after_s("-1") is None
    assert retry_after_s("nan") is None
    assert retry_after_s("inf") is None


def test_throttle_wait_caps_the_ask_and_the_budget() -> None:
    assert RETRY_AFTER_MAX_S == 10.0 and THROTTLE_BUDGET_S == 20.0
    assert throttle_wait(1.25, None, waited=0.0) == 1.25  # V1 exactly
    assert throttle_wait(1.25, "7", waited=0.0) == 7.0
    assert throttle_wait(4.25, "1", waited=0.0) == 4.25
    assert throttle_wait(1.25, "10", waited=0.0) == 10.0
    assert throttle_wait(1.25, "10.5", waited=0.0) is None  # asks too long: stop now
    assert throttle_wait(1.25, "3600", waited=0.0) is None
    assert throttle_wait(1.25, "10", waited=10.5) is None  # would pass the budget
    assert throttle_wait(4.5, None, waited=4.0) == 4.5  # V1's longest run fits the budget


@pytest.mark.parametrize("market", sorted(CLIENTS))
async def test_backoff_without_retry_after_is_unchanged(market: str) -> None:
    build, call = CLIENTS[market]
    transport, seen = _replies(_throttled(), _throttled(), OK)
    client = build(transport)
    response = await call(client)
    assert response.status == 200
    assert client.sleeps == [1.25, 2.25]  # V1: 2**k + jitter
    assert len(seen) == 3


@pytest.mark.parametrize("market", sorted(CLIENTS))
async def test_retry_after_longer_than_backoff_wins(market: str) -> None:
    build, call = CLIENTS[market]
    transport, _ = _replies(_throttled("9"), _throttled("1"), OK)
    client = build(transport)
    await call(client)
    assert client.sleeps == [9.0, 2.25]  # the longer of the two, each time


@pytest.mark.parametrize("market", sorted(CLIENTS))
async def test_a_long_retry_after_is_rate_limited_without_sleeping(market: str) -> None:
    build, call = CLIENTS[market]
    transport, seen = _replies(_throttled("3600"))
    client = build(transport)
    with pytest.raises(RateLimited) as caught:
        await call(client)
    assert caught.value.report.error_code == "RATE_LIMITED"
    assert client.sleeps == []  # the job's retry policy handles it, never a sleep in its timeout
    assert len(seen) == 1


@pytest.mark.parametrize("market", sorted(CLIENTS))
async def test_throttle_waits_never_pass_the_budget(market: str) -> None:
    build, call = CLIENTS[market]
    transport, seen = _replies(_throttled("9"))
    client = build(transport)
    with pytest.raises(RateLimited):
        await call(client)
    assert client.sleeps == [9.0, 9.0]  # a third 9 s would pass 20 s: stop
    assert sum(client.sleeps) <= THROTTLE_BUDGET_S
    assert len(seen) == 3


@pytest.mark.parametrize("market", sorted(CLIENTS))
async def test_without_retry_after_the_retries_end_rate_limited(market: str) -> None:
    build, call = CLIENTS[market]
    transport, seen = _replies(_throttled())
    client = build(transport)
    with pytest.raises(RateLimited):
        await call(client)
    assert client.sleeps == [1.25, 2.25, 4.25]  # V1 exactly: 3 retries, 4 tries
    assert len(seen) == 4


@pytest.mark.parametrize("market", sorted(CLIENTS))
async def test_limiter_admits_every_try(market: str) -> None:
    build, call = CLIENTS[market]
    transport, _ = _replies(_throttled("1"), OK)
    client = build(transport)
    await call(client)
    assert len(client._limiter.calls) == 2


# ---- auth refresh ----


@pytest.mark.parametrize("market", sorted(CLIENTS))
async def test_auth_refresh_once_then_retry(market: str) -> None:
    build, call = CLIENTS[market]
    transport, seen = _replies(httpx.Response(401, json={}), OK)
    tokens = FakeTokens(build_fake())
    client = build(transport, tokens=tokens)
    response = await call(client)
    assert response.status == 200
    assert tokens.refreshes == 1 and client.refreshed
    sent = [r.headers.get("x-amz-access-token") or r.headers.get("authorization") for r in seen]
    assert sent[0] != sent[1]  # the retry carries the fresh token


@pytest.mark.parametrize("market", sorted(CLIENTS))
async def test_auth_refused_after_refresh_is_typed(market: str) -> None:
    build, call = CLIENTS[market]
    transport, seen = _replies(httpx.Response(401, json={}))
    client = build(transport)
    with pytest.raises(AuthExpired) as caught:
        await call(client)
    assert caught.value.report.error_code == "AUTH_EXPIRED"
    assert len(seen) == 2  # one refresh per session, never a loop


# ---- timeouts ----


@pytest.mark.parametrize("market", sorted(CLIENTS))
async def test_read_timeout_on_a_read_is_unavailable(market: str) -> None:
    build, call = CLIENTS[market]
    transport, _ = _replies(httpx.ReadTimeout("slow"))
    with pytest.raises(MarketplaceUnavailable):
        await call(build(transport))


@pytest.mark.parametrize("market", sorted(CLIENTS))
async def test_connect_timeout_is_unavailable_before_send(market: str) -> None:
    build, call = CLIENTS[market]
    transport, _ = _replies(httpx.ConnectTimeout("no route"))
    with pytest.raises(MarketplaceUnavailable) as caught:
        await call(build(transport))
    assert caught.value.report.error_code == "MARKETPLACE_UNAVAILABLE"


async def test_read_timeout_after_a_write_is_ambiguous(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.adapters.amazon import client as amazon_client

    monkeypatch.setattr(amazon_client, "publish_enabled", lambda *_a, **_k: True)
    transport, _ = _replies(httpx.ReadTimeout("slow"))
    with pytest.raises(MarketplaceAmbiguous):
        await _amazon(transport).put("SKU-1", BODY)


def test_client_timeouts_are_bounded() -> None:
    from app.adapters.amazon.client import TIMEOUT as AMAZON
    from app.adapters.flipkart.client import TIMEOUT as FLIPKART

    for timeout in (AMAZON, FLIPKART):
        assert timeout.connect is not None and timeout.connect <= 5.0
        assert timeout.read is not None and timeout.read <= 10.0


# ---- pagination (the one paginated call: Amazon catalog search) ----


def _page(items: list[str], token: str | None) -> httpx.Response:
    body: dict[str, Any] = {"items": [{"asin": a} for a in items]}
    if token is not None:
        body["pagination"] = {"nextToken": token}
    return httpx.Response(200, json=body)


async def test_pagination_follows_next_token_through_the_limiter() -> None:
    transport, seen = _replies(_page(["B01"], "t2"), _page(["B02"], "t3"), _page(["B03"], None))
    client = _amazon(transport)
    reply = await client.search_catalog(["8901234567890"], "EAN")
    assert [i["asin"] for i in reply.json["items"]] == ["B01", "B02", "B03"]
    assert "pagination" not in reply.json  # complete
    assert [r.url.params.get("pageToken") for r in seen] == [None, "t2", "t3"]
    assert client._limiter.calls == ["catalog_search"] * 3


async def test_pagination_is_bounded_and_marks_a_partial_search() -> None:
    from app.adapters.amazon import constants as c

    transport, seen = _replies(_page(["B0"], "again"))
    reply = await _amazon(transport).search_catalog(["8901234567890"], "EAN")
    assert len(seen) == c.CATALOG_MAX_PAGES
    assert reply.json["pagination"] == {"nextToken": "again"}  # the caller knows it is partial


async def test_pagination_failed_later_page_keeps_the_token() -> None:
    transport, _ = _replies(_page(["B01"], "t2"), httpx.Response(500, json={}))
    reply = await _amazon(transport).search_catalog(["8901234567890"], "EAN")
    assert [i["asin"] for i in reply.json["items"]] == ["B01"]
    assert reply.json["pagination"] == {"nextToken": "t2"}


# ---- the same legs through read_snapshot (M2-02 done-when, DOC:621) ----


class _FrontOfFake(httpx.AsyncBaseTransport):
    """The fake marketplace, with the first listing GETs answered from `front` instead."""

    def __init__(self, app: Any, *front: httpx.Response) -> None:
        self._inner = httpx.ASGITransport(app)
        self.front = list(front)
        self.gets = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/listings/" in request.url.path:
            self.gets += 1
            if self.front:
                return self.front.pop(0)
        return await self._inner.handle_async_request(request)


async def _live_sku(*front: httpx.Response) -> tuple[Any, Any, str]:
    from tests.adapters.amazon_support import amazon_adapter

    from .test_amazon_adapter import _five

    app = build_fake()
    transport = _FrontOfFake(app)
    tokens = FakeTokens(app)
    adapter = amazon_adapter(app, transport=transport, rng=FixedRng(0.25), tokens=tokens)
    adapter.tokens = tokens
    sent = _five()
    await adapter.create_listing(sent)
    transport.front = list(front)
    transport.gets = 0
    return adapter, transport, sent.seller_sku


async def test_read_snapshot_waits_out_a_retry_after_then_reads() -> None:
    adapter, transport, sku = await _live_sku(_throttled("5"))
    got = await adapter.read_snapshot(sku)
    assert got.outcome == "read" and got.snapshot is not None
    assert adapter._client.sleeps == [5.0]
    assert transport.gets == 2


async def test_read_snapshot_refreshes_the_token_once_then_reads() -> None:
    adapter, transport, sku = await _live_sku(httpx.Response(401, json={}))
    got = await adapter.read_snapshot(sku)
    assert got.outcome == "read" and adapter.tokens.refreshes == 1
    assert transport.gets == 2


async def test_read_snapshot_throttled_past_the_retries_is_a_typed_unavailable() -> None:
    adapter, transport, sku = await _live_sku(*[_throttled() for _ in range(4)])
    got = await adapter.read_snapshot(sku)  # never a raise
    assert got.outcome == "unavailable" and got.snapshot is None
    assert got.error_code == "RATE_LIMITED"
    assert transport.gets == 4


async def test_read_snapshot_and_the_status_sync_read_agree() -> None:
    """The status sync's own read (`get_listing(with_snapshot=True)`) and `read_snapshot` give
    the same snapshot for one reply: one read path, two entry points."""
    adapter, _, sku = await _live_sku()
    via_contract = await adapter.read_snapshot(sku)
    via_sync = await adapter.get_listing(sku, with_snapshot=True)
    assert via_contract.snapshot == via_sync.snapshot
