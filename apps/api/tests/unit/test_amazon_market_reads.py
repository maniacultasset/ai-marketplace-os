"""v2-6 W3CA-17: the SP-API client's two competitor reads, getCatalogItem (2022-04-01) and
getCompetitivePricing (v0). Both are GETs built by `_read_route`: every bad input is refused
before the limiter, the token or the network; the request carries only the ASINs and the
marketplace (never a seller id or SKU); a 403 after the fresh token names the role; a 429 waits
out `Retry-After`; and the pricing reply keeps Amazon's exact amount text (`Decimal`).

The fake marketplace's own routes for both reads arrive with W3CA-21; these tests answer through
a stub transport so they pin the client alone."""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.adapters.amazon.client import (
    CATALOG_DENIED,
    PRICING_DENIED,
    ReplyTooLarge,
)
from app.adapters.base import MarketplaceUnavailable, PermissionDenied, RateLimited
from tests.adapters.amazon_support import FixedRng, spapi_client
from tests.support.fake_marketplace import build_fake, catalog_attributes, catalog_images

ASIN = "B0ABCDEF12"
OTHER = "B0ZZZZZZ99"
MARKET = "A21TJRUUN4KGV"
PRICE_REPLY = (
    b'{"payload": [{"status": "Success", "ASIN": "B0ABCDEF12", "Product": {'
    b'"CompetitivePricing": {"CompetitivePrices": [{"CompetitivePriceId": "1", "condition": "New", '
    b'"Price": {"LandedPrice": {"CurrencyCode": "INR", "Amount": 499.50}, '
    b'"ListingPrice": {"CurrencyCode": "INR", "Amount": 449.50}}}], '
    b'"NumberOfOfferListings": [{"condition": "New", "Count": 3}]}}}]}'
)

Answer = Callable[[httpx.Request], httpx.Response]


class Stub(httpx.AsyncBaseTransport):
    """Records each request and answers with `answer` (default: 200 `{}`)."""

    def __init__(self, answer: Answer | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._answer = answer or (lambda _request: httpx.Response(200, json={}))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._answer(request)


def _client(stub: Stub, **over: Any) -> Any:
    return spapi_client(build_fake(), transport=stub, **over)


def _target(request: httpx.Request) -> str:
    return request.url.raw_path.decode("ascii")


# ---- exact path, query and op ----


async def test_catalog_item_exact_path_query_and_op() -> None:
    stub = Stub()
    client = _client(stub)
    reply = await client.get_catalog_item(ASIN)
    assert reply.status == 200
    (request,) = stub.requests
    assert request.method == "GET" and request.content == b""
    assert _target(request) == (
        f"/catalog/2022-04-01/items/{ASIN}?marketplaceIds={MARKET}"
        "&includedData=summaries%2Cclassifications%2CsalesRanks%2CproductTypes"
    )
    assert client._limiter.calls == ["catalog_item_get"]


async def test_competitive_pricing_exact_path_query_and_op() -> None:
    stub = Stub()
    client = _client(stub)
    await client.get_competitive_pricing([ASIN, OTHER])
    (request,) = stub.requests
    assert request.method == "GET" and request.content == b""
    assert _target(request) == (
        f"/products/pricing/v0/competitivePrice?MarketplaceId={MARKET}&ItemType=Asin"
        f"&Asins={ASIN}%2C{OTHER}"
    )
    assert client._limiter.calls == ["pricing_competitive_get"]


async def test_item_offers_exact_path_query_and_op() -> None:
    stub = Stub()
    client = _client(stub)
    await client.get_item_offers(ASIN)
    (request,) = stub.requests
    assert request.method == "GET" and request.content == b""
    assert _target(request) == (
        f"/products/pricing/v0/items/{ASIN}/offers?MarketplaceId={MARKET}&ItemCondition=New"
    )
    assert client._limiter.calls == ["pricing_item_offers_get"]


@pytest.mark.parametrize("asin", [None, "", "b0abcdef12", "B0ABCDEF1", "B0ABCDEF1/", "../../../.."])
async def test_item_offers_refused_before_anything(asin: Any) -> None:
    stub = Stub()
    client = _client(stub)
    with pytest.raises(ValueError, match="refused ASIN"):
        await client.get_item_offers(asin)
    assert stub.requests == [] and client._limiter.calls == []


async def test_catalog_item_takes_other_included_data() -> None:
    stub = Stub()
    client = _client(stub)
    await client.get_catalog_item(ASIN, included="attributes,images")
    (request,) = stub.requests
    assert request.url.params["includedData"] == "attributes,images"
    for bad in ("", "attributes,attributes", "prices", None):
        with pytest.raises(ValueError, match="refused included data"):
            await client.get_catalog_item(ASIN, included=bad)
    assert len(stub.requests) == 1


async def test_twenty_asins_fit_one_call() -> None:
    stub = Stub()
    client = _client(stub)
    asins = [f"B0{n:08d}" for n in range(20)]
    await client.get_competitive_pricing(asins)
    (request,) = stub.requests
    assert request.url.params["Asins"].split(",") == asins


@pytest.mark.parametrize("call", ["catalog", "pricing"])
async def test_no_seller_id_sku_or_offer_id_leaves(call: str) -> None:
    stub = Stub()
    client = _client(stub)
    if call == "catalog":
        await client.get_catalog_item(ASIN)
    else:
        await client.get_competitive_pricing([ASIN])
    (request,) = stub.requests
    text = _target(request).lower()
    for word in ("seller", "sku", "offer", "customertype", "a1fakeseller"):
        assert word not in text, word


@pytest.mark.parametrize("call", ["catalog", "pricing"])
async def test_both_reads_work_without_a_seller(call: str) -> None:
    stub = Stub()
    client = _client(stub, seller_id=None)
    if call == "catalog":
        await client.get_catalog_item(ASIN)
    else:
        await client.get_competitive_pricing([ASIN])
    assert len(stub.requests) == 1


# ---- refused before the limiter, the token or the network ----


@pytest.mark.parametrize(
    "asin",
    [
        "",
        "b0abcdef12",
        "B0ABCDEF1",
        "B0ABCDEF123",
        "B0 BCDEF12",
        "B0ABCDEF1/",
        "B0ABCDEF1.",
        "\uff220ABCDEF12",
        "B0ABCDEF1\u0661",
        None,
        12,
        ["B0ABCDEF12"],
    ],
)
async def test_catalog_item_refused_before_anything(asin: Any) -> None:
    stub = Stub()
    client = _client(stub)
    with pytest.raises(ValueError):
        await client.get_catalog_item(asin)
    assert stub.requests == [] and client._limiter.calls == []
    assert client.used_secrets() == []


@pytest.mark.parametrize(
    "asins",
    [
        [],
        [f"B0{n:08d}" for n in range(21)],
        [ASIN, ASIN],
        ["b0abcdef12"],
        ["B0 12345678"],
        ["\uff220ABCDEF12"],
        [ASIN, None],
        [ASIN, "B0ABCDEF1,"],
        ASIN,
        None,
    ],
)
async def test_competitive_pricing_refused_before_anything(asins: Any) -> None:
    stub = Stub()
    client = _client(stub)
    with pytest.raises((ValueError, TypeError)):
        await client.get_competitive_pricing(asins)
    assert stub.requests == [] and client._limiter.calls == []
    assert client.used_secrets() == []


# ---- 403, 429 and failures ----


@pytest.mark.parametrize(
    ("call", "message"), [("catalog", CATALOG_DENIED), ("pricing", PRICING_DENIED)]
)
async def test_403_after_the_fresh_token_names_the_role(call: str, message: str) -> None:
    stub = Stub(lambda _r: httpx.Response(403, json={"errors": [{"code": "Unauthorized"}]}))
    client = _client(stub)
    with pytest.raises(PermissionDenied) as raised:
        if call == "catalog":
            await client.get_catalog_item(ASIN)
        else:
            await client.get_competitive_pricing([ASIN])
    assert raised.value.report.errors[0].message == message
    assert len(stub.requests) == 2  # one forced refresh, then the denial


def test_pricing_denied_names_both_roles() -> None:
    assert "Pricing" in PRICING_DENIED and "Product Listing" in PRICING_DENIED


@pytest.mark.parametrize("call", ["catalog", "pricing"])
async def test_429_waits_out_retry_after_then_answers(call: str) -> None:
    seen = {"n": 0}

    def answer(_request: httpx.Request) -> httpx.Response:
        seen["n"] += 1
        if seen["n"] == 1:
            return httpx.Response(
                429, json={"errors": [{"code": "QuotaExceeded"}]}, headers={"Retry-After": "3"}
            )
        return httpx.Response(200, json={})

    stub = Stub(answer)
    client = _client(stub, rng=FixedRng(0.25))
    if call == "catalog":
        reply = await client.get_catalog_item(ASIN)
        op = "catalog_item_get"
    else:
        reply = await client.get_competitive_pricing([ASIN])
        op = "pricing_competitive_get"
    assert reply.status == 200
    assert client.sleeps == [3.0]  # the longer of the 1.25 s backoff and Retry-After
    assert client._limiter.calls == [op, op]  # each try through the limiter


async def test_429_storm_ends_rate_limited() -> None:
    stub = Stub(lambda _r: httpx.Response(429, json={"errors": [{"code": "QuotaExceeded"}]}))
    client = _client(stub)
    with pytest.raises(RateLimited):
        await client.get_competitive_pricing([ASIN])
    assert client._limiter.calls == ["pricing_competitive_get"] * 4


@pytest.mark.parametrize("call", ["catalog", "pricing"])
async def test_5xx_is_unavailable_never_ambiguous(call: str) -> None:
    stub = Stub(lambda _r: httpx.Response(500, json={"errors": [{"code": "InternalFailure"}]}))
    client = _client(stub)
    with pytest.raises(MarketplaceUnavailable):
        if call == "catalog":
            await client.get_catalog_item(ASIN)
        else:
            await client.get_competitive_pricing([ASIN])


@pytest.mark.parametrize("call", ["catalog", "pricing"])
async def test_oversized_reply_is_reply_too_large(call: str) -> None:
    """S5: both reads use the client's own reply cap (1 MiB by default)."""
    stub = Stub(lambda _r: httpx.Response(200, content=b'{"x": "' + b"a" * 2048 + b'"}'))
    client = _client(stub, max_body=1024)
    with pytest.raises(ReplyTooLarge):
        if call == "catalog":
            await client.get_catalog_item(ASIN)
        else:
            await client.get_competitive_pricing([ASIN])


def test_both_routes_use_the_client_cap() -> None:
    client = _client(Stub())
    route = client._read_route("catalog_item_get", f"/catalog/2022-04-01/items/{ASIN}", {})
    assert route.max_body is None and route.decimal_json is False


# ---- exact amounts: the pricing reply's numbers are Decimal ----


async def test_pricing_amount_keeps_amazons_text() -> None:
    stub = Stub(lambda _r: httpx.Response(200, content=PRICE_REPLY))
    client = _client(stub)
    reply = await client.get_competitive_pricing([ASIN])
    (price,) = reply.json["payload"][0]["Product"]["CompetitivePricing"]["CompetitivePrices"]
    landed = price["Price"]["LandedPrice"]["Amount"]
    assert isinstance(landed, Decimal) and str(landed) == "499.50"
    assert (
        reply.json["payload"][0]["Product"]["CompetitivePricing"]["NumberOfOfferListings"][0][
            "Count"
        ]
        == 3
    )


async def test_other_routes_still_parse_floats() -> None:
    """Guard-must-fail: set `decimal_json` on every route and this sees a Decimal."""
    stub = Stub(lambda _r: httpx.Response(200, content=b'{"amount": 499.50}'))
    client = _client(stub)
    reply = await client.get_catalog_item(ASIN)
    assert isinstance(reply.json["amount"], float)


@pytest.mark.parametrize(
    "token",
    # the last is past Decimal's exponent limit: InvalidOperation is not a ValueError
    [b"NaN", b"Infinity", b"-Infinity", b"1e1000000000000000000000"],
)
async def test_pricing_refuses_non_json_numbers(token: bytes) -> None:
    stub = Stub(lambda _r: httpx.Response(200, content=b'{"Amount": ' + token + b"}"))
    client = _client(stub)
    with pytest.raises(MarketplaceUnavailable):
        await client.get_competitive_pricing([ASIN])


def test_only_the_pricing_route_parses_decimals() -> None:
    from pathlib import Path

    from app.adapters.amazon import client as cl

    text = Path(cl.__file__).read_text(encoding="utf-8")
    assert text.count("decimal_json=True") == 1
    start = text.index("async def get_competitive_pricing")
    assert "decimal_json=True" in text[start : text.index("async def search_listings")]


# ---- v2-6 W3CA-21: the same reads end to end over the fake marketplace ----


async def _fake_control(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        assert (await client.post("/__control", json=body)).status_code == 200


def _fake_item() -> dict[str, Any]:
    return {
        "summaries": [{"marketplaceId": MARKET, "itemName": "Cotton Kurta", "brand": "Acme"}],
        "productTypes": [{"marketplaceId": MARKET, "productType": "KURTA"}],
    }


async def test_fake_catalog_item_through_the_client_and_parser() -> None:
    from app.adapters.amazon.market import parse_catalog_item

    app = build_fake()
    await _fake_control(app, spapi_catalog_item={ASIN: _fake_item()})
    client = spapi_client(app)
    reply = await client.get_catalog_item(ASIN)
    read = parse_catalog_item(reply.json, marketplace_id=MARKET)
    assert read is not None and (read.asin, read.product_type) == (ASIN, "KURTA")
    await client.aclose()


async def test_fake_pricing_amount_exact_and_ids_dropped() -> None:
    import dataclasses
    import json

    from app.adapters.amazon.market import parse_competitive_pricing
    from tests.support.fake_marketplace import FAKE_PRICE_SELLER

    app = build_fake()
    await _fake_control(app, spapi_pricing={ASIN: {"amount": "499.50"}})
    client = spapi_client(app)
    reply = await client.get_competitive_pricing([ASIN, OTHER])
    reads = parse_competitive_pricing(reply.json, asins=[ASIN, OTHER], currency="INR")
    price = reads[ASIN].price
    assert price is not None and (price.amount, price.currency) == ("499.50", "INR")
    assert reads[OTHER].price is None and reads[OTHER].cannot_measure == ("price",)
    text = json.dumps([dataclasses.asdict(r) for r in reads.values()])
    assert FAKE_PRICE_SELLER not in text and "sellerId" not in text
    await client.aclose()


async def test_fake_pricing_403_is_pricing_denied() -> None:
    app = build_fake()
    await _fake_control(app, spapi_market_fail={"pricing_competitive_get": "403"})
    client = spapi_client(app)
    with pytest.raises(PermissionDenied) as raised:
        await client.get_competitive_pricing([ASIN])
    assert raised.value.report.errors[0].message == PRICING_DENIED
    assert client._tokens.refreshes == 1


async def test_fake_429_with_retry_after_then_answers() -> None:
    app = build_fake()
    await _fake_control(
        app,
        spapi_catalog_item={ASIN: _fake_item()},
        spapi_market_fail={"catalog_item_get": {"mode": "429", "times": 1}},
    )
    client = spapi_client(app, rng=FixedRng(0.0))
    reply = await client.get_catalog_item(ASIN)
    assert reply.status == 200
    assert client.sleeps == [1.0]  # Retry-After 1, backoff 1.0: the longer
    assert client._limiter.calls == ["catalog_item_get"] * 2


async def test_fake_client_error_and_non_inr_reach_the_parser() -> None:
    from app.adapters.amazon.market import parse_competitive_pricing

    app = build_fake()
    await _fake_control(
        app,
        spapi_pricing={ASIN: {"amount": "10.00"}},
        spapi_market_fail={"pricing_competitive_get": {"mode": "client_error", "times": 1}},
    )
    client = spapi_client(app)
    first = await client.get_competitive_pricing([ASIN])
    read = parse_competitive_pricing(first.json, asins=[ASIN], currency="INR")[ASIN]
    assert read.price is None and read.cannot_measure == ("price",)
    await _fake_control(app, spapi_market_fail={"pricing_competitive_get": "non_inr"})
    second = await client.get_competitive_pricing([ASIN])
    read = parse_competitive_pricing(second.json, asins=[ASIN], currency="INR")[ASIN]
    assert read.price is not None and read.price.currency == "USD"
    assert read.cannot_measure == ("currency",)


async def test_fake_catalog_item_404_reaches_the_adapter_as_unavailable() -> None:
    from app.adapters.base import MarketplaceUnavailable
    from app.adapters.capabilities import CapabilityMatrix
    from mkos_schemas.enums import Marketplace
    from mkos_schemas.marketplace_config import CapabilityRow
    from tests.adapters.amazon_support import amazon_adapter

    cell = CapabilityRow(capability="catalog_search", access="yes", status="api_validated")
    matrix = CapabilityMatrix(Marketplace.AMAZON, {"catalog_search": cell})
    adapter = amazon_adapter(build_fake())
    with pytest.raises(MarketplaceUnavailable):
        await adapter.read_catalog_item(ASIN, capabilities=matrix)
    await adapter.aclose()


# ---- V2 week 2 T12: the family of a found item, in the same search ----


def _search_item(n: int, **relationship: Any) -> dict[str, Any]:
    """One item of a search page, about as long as the one in Amazon's own sample."""
    node = {"displayName": "Clothing", "classificationId": "1571271031"}
    for name in ("Men", "Western Wear", "T-Shirts and Polos", "T-Shirts"):
        node = {"displayName": name, "classificationId": "1968024031", "parent": node}  # type: ignore[dict-item]
    item: dict[str, Any] = {
        "asin": f"B0{n:08d}",
        "summaries": [
            {
                "marketplaceId": MARKET,
                "adultProduct": False,
                "brand": "Acme",
                "browseClassification": {k: v for k, v in node.items() if k != "parent"},
                "color": "Navy Blue",
                "itemClassification": "BASE_PRODUCT",
                "itemName": f"Men's Cotton Tee {n} " + "Regular Fit " * 12,
                "size": "XL",
                "websiteDisplayGroup": "apparel_display_on_website",
            }
        ],
        "classifications": [{"marketplaceId": MARKET, "classifications": [node]}],
        "salesRanks": [
            {
                "marketplaceId": MARKET,
                "classificationRanks": [
                    {"classificationId": "1968024031", "title": "T-Shirts", "rank": n + 1}
                ],
            }
        ],
        "productTypes": [{"marketplaceId": MARKET, "productType": "SHIRT"}],
    }
    if relationship:
        item["relationships"] = [
            {
                "marketplaceId": MARKET,
                "relationships": [
                    {
                        "type": "VARIATION",
                        "variationTheme": {
                            "attributes": ["color", "size"],
                            "theme": "SIZE_NAME/COLOR_NAME",
                        },
                        **relationship,
                    }
                ],
            }
        ]
    return item


async def _search(
    items: list[dict[str, Any]], **knobs: Any
) -> tuple[tuple[Any, ...], int, list[dict[str, Any]]]:
    """The found items, the size of the reply in bytes and the calls the fake saw."""
    from app.adapters.capabilities import CapabilityMatrix
    from mkos_schemas.enums import Marketplace
    from mkos_schemas.marketplace_config import CapabilityRow
    from tests.adapters.amazon_support import amazon_adapter

    app = build_fake()
    await _fake_control(app, spapi_catalog_keywords={"tee": items}, **knobs)
    sizes: list[int] = []

    class Sized(httpx.ASGITransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            response = await super().handle_async_request(request)
            body = await response.aread()
            sizes.append(len(body))
            return httpx.Response(response.status_code, headers=response.headers, content=body)

    cell = CapabilityRow(capability="catalog_search", access="yes", status="api_validated")
    adapter = amazon_adapter(app, transport=Sized(app))
    read = await adapter.search_comparables(
        ["tee"], capabilities=CapabilityMatrix(Marketplace.AMAZON, {"catalog_search": cell})
    )
    await adapter.aclose()
    assert read.value is not None
    return read.value, sum(sizes), app.state.fake.calls


async def test_the_family_comes_with_the_one_search_call() -> None:
    items = [_search_item(1, parentAsins=["B0PARENT01"]), _search_item(2)]
    found, _, calls = await _search(items)
    assert [i.parent_asin for i in found] == ["B0PARENT01", None]
    assert [c["path"] for c in calls] == ["/catalog/2022-04-01/items"]


async def test_the_family_makes_a_page_of_twenty_a_little_longer() -> None:
    _, plain, _ = await _search([_search_item(n) for n in range(20)])
    found, more, _ = await _search([_search_item(n, parentAsins=["B0PARENT01"]) for n in range(20)])
    assert len(found) == 20 and all(i.parent_asin == "B0PARENT01" for i in found)
    assert 0 < more - plain < 5_000 and more < 1.25 * plain


def _described(n: int, text: int = 0) -> dict[str, Any]:
    """A search item with the usual facts, 7 pictures and, when asked, `text` more characters."""
    item = _search_item(n, parentAsins=["B0PARENT01"])
    item["attributes"] = catalog_attributes(
        fit_type="Oversized",
        fabric_type="100% Cotton",
        bullet_point=["Soft 220 GSM fabric"] + ["x" * 500] * (4 + text // 500),
        product_description="y" * 2_000,
    )
    item["images"] = catalog_images(7)
    return item


async def test_the_facts_and_the_image_count_come_with_the_one_search_call() -> None:
    found, _, calls = await _search([_described(1), _search_item(2)])
    assert dict(found[0].attributes) == {
        "fit": "Oversized",
        "fabric": "100% Cotton",
        "gsm": "220",
        "image_count": "7",
    }
    assert found[1].attributes == ()
    assert [c["path"] for c in calls] == ["/catalog/2022-04-01/items"]


async def test_a_very_large_page_is_still_read_in_one_call() -> None:
    """Guard-must-fail: with the client's own 1 MiB cap this page is `ReplyTooLarge`, and the
    seller gets no research at all."""
    from app.adapters.amazon.client import MAX_BODY
    from app.adapters.amazon.constants import CATALOG_SEARCH_MAX_BODY

    found, size, calls = await _search([_described(n, text=150_000) for n in range(20)])
    assert 2 * MAX_BODY < size < CATALOG_SEARCH_MAX_BODY
    assert len(calls) == 1 and len(found) == 20
    assert all(dict(i.attributes)["image_count"] == "7" for i in found)


@pytest.mark.parametrize("mode", ["403", "client_error", "oversize"])
async def test_a_refused_search_with_facts_is_asked_once_more_without_them(mode: str) -> None:
    """Nobody has seen yet that amazon.in gives the facts and the pictures of other sellers'
    products. When it does not, the seller still gets the products."""
    found, _, calls = await _search(
        [_described(1), _described(2)], spapi_market_fail={"catalog_facts_search": mode}
    )
    assert [i.parent_asin for i in found] == ["B0PARENT01"] * 2
    assert all(i.attributes == () for i in found)
    plain = [c for c in calls if "attributes" not in c["query"]]
    assert len(plain) == 1 and "relationships" in plain[0]["query"]


async def test_twenty_parents_with_two_thousand_children_fit_the_clients_cap() -> None:
    from app.adapters.amazon.client import MAX_BODY

    children = [f"B0{n:08d}" for n in range(2_000)]
    found, size, calls = await _search([_search_item(n, childAsins=children) for n in range(20)])
    assert len(found) == 20 and len(calls) == 1
    assert 500_000 < size < 0.6 * MAX_BODY
