"""v2-1 T10 (AC5; D11): `SpApiClient.search_listings`, searchListingsItems by SKU, over the
in-process fake (no network). Bad input is refused before the limiter or the token; the reply cap
is the route's 4 MiB; at most 2 pages are followed."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.adapters.amazon.client import UNFOLLOWED_TOKEN, ReplyTooLarge
from app.adapters.base import MarketplaceUnavailable, RateLimited
from tests.adapters.amazon_support import SELLER, spapi_client
from tests.support.fake_marketplace import build_fake

MIB = 1024 * 1024


async def _control(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        assert (await client.post("/__control", json=body)).status_code == 200


def _store(app: Any, *skus: str) -> None:
    for sku in skus:
        app.state.fake.spapi_items[(SELLER, sku)] = {
            "productType": "KURTA",
            "attributes": {"item_name": [{"value": f"Kurta {sku}"}]},
            "issues": [],
        }


async def test_twenty_skus_one_call_exact_path() -> None:
    app = build_fake()
    skus = [f"SKU-{n}" for n in range(20)]
    _store(app, *skus)
    client = spapi_client(app)
    reply = await client.search_listings(skus)
    assert reply.status == 200
    assert [i["sku"] for i in reply.json["items"]] == skus
    assert "pagination" not in reply.json
    (call,) = app.state.fake.calls
    identifiers = "%2C".join(skus)
    assert f"{call['raw_path']}?{call['query']}" == (
        f"/listings/2021-08-01/items/{SELLER}?marketplaceIds=A21TJRUUN4KGV"
        f"&identifiers={identifiers}&identifiersType=SKU"
        "&includedData=summaries%2Cattributes%2Cissues%2Coffers&pageSize=20"
    )
    assert client._limiter.calls == ["listings_search"]
    await client.aclose()


@pytest.mark.parametrize(
    "skus",
    [
        [],
        [f"S{n}" for n in range(21)],
        [""],
        ["   "],
        ["."],
        [".."],
        ["a,b"],
        ["x" * 41],
        ["bad\x01"],
        ["ok", None],
        "SKU-1",
    ],
)
async def test_bad_input_refused_before_anything(skus: Any) -> None:
    app = build_fake()
    client = spapi_client(app)
    with pytest.raises(ValueError):
        await client.search_listings(skus)
    assert client._limiter.calls == [] and client.used_secrets() == []
    assert app.state.fake.calls == []


async def test_refused_page_token_and_missing_seller() -> None:
    app = build_fake()
    with pytest.raises(ValueError):
        await spapi_client(app).search_listings(["A"], page_token="x" * 3000)
    with pytest.raises(ValueError):
        await spapi_client(app, seller_id=None).search_listings(["A"])
    assert app.state.fake.calls == []


async def test_route_cap_is_four_mib() -> None:
    app = build_fake()
    _store(app, "BIG", "HUGE")
    await _control(app, spapi_search_oversize={"BIG": int(2.5 * MIB), "HUGE": 5 * MIB})
    client = spapi_client(app)
    reply = await client.search_listings(["BIG"])
    assert len(reply.raw) > 2 * MIB
    with pytest.raises(ReplyTooLarge) as caught:
        await client.search_listings(["HUGE"])
    assert isinstance(caught.value, MarketplaceUnavailable)
    await client.aclose()


async def test_second_page_followed_third_not() -> None:
    app = build_fake()
    skus = [f"SKU-{n}" for n in range(20)]
    _store(app, *skus)
    await _control(app, spapi_search_paginate=7)
    client = spapi_client(app)
    reply = await client.search_listings(skus)
    assert [i["sku"] for i in reply.json["items"]] == skus[:14]
    assert reply.json["pagination"] == {"nextToken": "p14"}  # partial: a third page exists
    assert client._limiter.calls == ["listings_search", "listings_search"]
    await client.aclose()


async def test_unfollowable_token_marks_partial() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"items": [], "pagination": {"nextToken": "\x00bad"}})

    client = spapi_client(build_fake(), transport=httpx.MockTransport(handler))
    reply = await client.search_listings(["A"])
    assert reply.json["pagination"] == {"nextToken": UNFOLLOWED_TOKEN}


async def test_non_json_5xx_and_429_behave_as_call() -> None:
    def answering(status: int, body: bytes) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, content=body)

        return httpx.MockTransport(handler)

    app = build_fake()
    with pytest.raises(MarketplaceUnavailable):
        await spapi_client(app, transport=answering(200, b"<html>")).search_listings(["A"])
    with pytest.raises(MarketplaceUnavailable):
        await spapi_client(app, transport=answering(503, b"{}")).search_listings(["A"])
    throttled = spapi_client(app, transport=answering(429, b"{}"))
    with pytest.raises(RateLimited):
        await throttled.search_listings(["A"])
    assert throttled._limiter.calls == ["listings_search"] * 4


async def test_seller_needing_encoding_is_encoded() -> None:
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.raw_path)
        return httpx.Response(200, json={"numberOfResults": 0, "items": []})

    client = spapi_client(build_fake(), seller_id="A/B", transport=httpx.MockTransport(handler))
    await client.search_listings(["SKU/1"])
    (raw,) = seen
    assert raw.startswith(b"/listings/2021-08-01/items/A%2FB?marketplaceIds=")
    assert b"identifiers=SKU%2F1&" in raw
