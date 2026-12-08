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
    AuthExpired,
    MarketplaceAmbiguous,
    MarketplaceUnavailable,
    RateLimited,
    retry_after_s,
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


def test_retry_after_seconds_only_capped() -> None:
    assert retry_after_s(None, cap=60.0) is None
    assert retry_after_s("7", cap=60.0) == 7.0
    assert retry_after_s(" 2.5 ", cap=60.0) == 2.5
    assert retry_after_s("600", cap=60.0) == 60.0
    assert retry_after_s("Wed, 21 Oct 2026 07:28:00 GMT", cap=60.0) is None
    assert retry_after_s("-1", cap=60.0) is None
    assert retry_after_s("nan", cap=60.0) is None
    assert retry_after_s("inf", cap=60.0) is None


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
async def test_retry_after_is_capped_and_budget_still_ends_rate_limited(market: str) -> None:
    build, call = CLIENTS[market]
    transport, seen = _replies(_throttled("3600"))
    client = build(transport)
    with pytest.raises(RateLimited) as caught:
        await call(client)
    assert caught.value.report.error_code == "RATE_LIMITED"
    assert client.sleeps == [60.0, 60.0, 60.0]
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
