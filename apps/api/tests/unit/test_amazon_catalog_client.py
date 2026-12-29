"""SI13 T3 (P:A3; AC6): the SP-API client's two read-only pre-check calls, searchCatalogItems and
getListingsRestrictions, over the in-process fake. Every refusal happens before the limiter or a
token is touched; the request carries only barcodes, the ASIN, the seller id and the marketplace."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.adapters.amazon.client import UNFOLLOWED_TOKEN, SpApiResponse
from tests.adapters.amazon_support import SELLER, FixedRng, spapi_client
from tests.support.fake_marketplace import build_fake

EAN = "8901234567890"


async def _control(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        await client.post("/__control", json=body)


def _calls(app: Any) -> list[dict[str, Any]]:
    return list(app.state.fake.calls)


# ---- happy paths: byte-exact URLs and the limiter bucket ----


async def test_search_catalog_url_and_bucket() -> None:
    app = build_fake()
    client = spapi_client(app)
    response = await client.search_catalog([EAN, "8900000000017"], "EAN")
    assert response.status == 200 and response.json == {"numberOfResults": 0, "items": []}
    (call,) = _calls(app)
    assert f"{call['raw_path']}?{call['query']}" == (
        "/catalog/2022-04-01/items?identifiers=8901234567890%2C8900000000017"
        "&identifiersType=EAN&marketplaceIds=A21TJRUUN4KGV&includedData=summaries%2Cidentifiers"
        "&pageSize=20"
    )
    assert client._limiter.calls == ["catalog_search"]


async def test_get_restrictions_url_and_bucket() -> None:
    app = build_fake()
    client = spapi_client(app)
    response = await client.get_restrictions("B0ABCDEF12")
    assert response.json == {"restrictions": []}
    (call,) = _calls(app)
    assert f"{call['raw_path']}?{call['query']}" == (
        f"/listings/2021-08-01/restrictions?asin=B0ABCDEF12&sellerId={SELLER}"
        "&marketplaceIds=A21TJRUUN4KGV&conditionType=new_new"
    )
    assert client._limiter.calls == ["restrictions_get"]


async def test_only_ids_are_sent() -> None:
    app = build_fake()
    client = spapi_client(app)
    await client.search_catalog([EAN], "EAN")
    await client.get_restrictions("B0ABCDEF12")
    for call in _calls(app):
        assert call["method"] == "GET"
        assert call["body_sha256"] == (
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"  # empty body
        )
        names = {pair.split("=")[0] for pair in call["query"].split("&")}
        assert names <= {
            "identifiers",
            "identifiersType",
            "marketplaceIds",
            "includedData",
            "pageSize",
            "pageToken",
            "asin",
            "sellerId",
            "conditionType",
        }


# ---- refusals: before the limiter and the token ----


@pytest.mark.parametrize(
    "identifiers",
    [
        [f"89000000000{i:02d}" for i in range(21)],
        [],
        [""],
        ["89012345678a"],
        [
            "\uff18\uff19\uff10\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19\uff10"
        ],  # full-width digits
        ["8901-234567890"],
        ["1234567"],
        ["123456789012345"],
        EAN,  # a bare string is not a list of barcodes
    ],
)
async def test_search_refusals(identifiers: Any) -> None:
    app = build_fake()
    client = spapi_client(app)
    with pytest.raises(ValueError):
        await client.search_catalog(identifiers, "EAN")
    assert client._limiter.calls == [] and _calls(app) == []


async def test_search_refuses_an_unknown_type() -> None:
    client = spapi_client(build_fake())
    with pytest.raises(ValueError):
        await client.search_catalog([EAN], "ISBN")
    assert client._limiter.calls == []


@pytest.mark.parametrize(
    "asin", ["B0ABC/EF12", "B0ABCDEF1", "b0abcdef12", "B0ABCDEF12 ", "", "../x"]
)
async def test_restriction_refusals(asin: str) -> None:
    app = build_fake()
    client = spapi_client(app)
    with pytest.raises(ValueError):
        await client.get_restrictions(asin)
    assert client._limiter.calls == [] and _calls(app) == []


async def test_restrictions_need_a_seller() -> None:
    app = build_fake()
    client = spapi_client(app, seller_id=None)
    with pytest.raises(ValueError, match="seller_id"):
        await client.get_restrictions("B0ABCDEF12")
    assert client._limiter.calls == []


# ---- errors follow `_call` ----


async def test_catalog_5xx_is_unavailable() -> None:
    from app.adapters.base import MarketplaceUnavailable

    app = build_fake()
    await _control(app, spapi_catalog={EAN: {"scenario": "catalog_5xx"}})
    with pytest.raises(MarketplaceUnavailable):
        await spapi_client(app).search_catalog([EAN], "EAN")


async def test_catalog_429_backs_off_then_answers() -> None:
    app = build_fake()
    client = spapi_client(app, rng=FixedRng(0.25))
    app.state.fake.spapi_429 = 0
    calls = {"n": 0}
    inner = httpx.ASGITransport(app)

    class Throttle(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429, json={"errors": [{"code": "QuotaExceeded"}]})
            return await inner.handle_async_request(request)

    client = spapi_client(app, transport=Throttle(), rng=FixedRng(0.25))
    response = await client.search_catalog([EAN], "EAN")
    assert response.status == 200
    assert client.sleeps == [1.25]
    assert client._limiter.calls == ["catalog_search", "catalog_search"]


async def test_the_limiter_refuses_an_unknown_operation() -> None:
    from app.adapters.amazon import constants as c
    from app.workers.outbound_limiter import PgOutboundLimiter

    limiter = PgOutboundLimiter("amazon", "00000000-0000-0000-0000-000000000000", rates=c.RATES)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unknown marketplace operation"):
        await limiter.acquire("catalog_delete")
    assert {"catalog_search", "restrictions_get"} <= set(c.RATES)
    assert tuple(c.RATES) == c.OPERATIONS
    # v2-1 T3: the five read ops of the catalog import, the listing and keyword searches
    assert {
        "listings_search",
        "report_create",
        "report_get",
        "report_document_get",
        "catalog_keyword_search",
    } <= set(c.OPERATIONS)


# ---- round 1 fix: pages (pageSize default 10, max 20; nextToken -> pageToken) ----


async def test_search_follows_next_token_and_merges_pages() -> None:
    app = build_fake()
    eans = [f"89000000{n:05d}" for n in range(15)]
    await _control(
        app, spapi_catalog={e: {"scenario": "other_brand_ean", "copies": "2"} for e in eans}
    )
    client = spapi_client(app)
    response = await client.search_catalog(eans, "EAN")
    assert len(response.json["items"]) == 30 and "pagination" not in response.json
    calls = _calls(app)
    assert len(calls) == 2 and "pageToken=o20" in calls[1]["query"]
    assert client._limiter.calls == ["catalog_search", "catalog_search"]


async def test_search_stops_at_the_page_bound_and_keeps_the_token() -> None:
    app = build_fake()
    eans = [f"89000000{n:05d}" for n in range(20)]
    await _control(
        app, spapi_catalog={e: {"scenario": "other_brand_ean", "copies": "6"} for e in eans}
    )
    response = await spapi_client(app).search_catalog(eans, "EAN")
    assert len(_calls(app)) == 5 and len(response.json["items"]) == 100
    assert response.json["pagination"] == {"nextToken": "o100"}


async def test_a_failed_later_page_keeps_the_token() -> None:
    app = build_fake()
    eans = [f"89000000{n:05d}" for n in range(15)]
    await _control(
        app,
        spapi_catalog={e: {"scenario": "other_brand_ean", "copies": "2"} for e in eans},
        spapi_catalog_page_5xx=True,
    )
    response = await spapi_client(app).search_catalog(eans, "EAN")
    assert len(response.json["items"]) == 20
    assert response.json["pagination"] == {"nextToken": "o20"}


# ---- a next token the client will not follow still marks the search partial ----


@pytest.mark.parametrize("token", ["x" * 3000, "o20\n", "bad\x00token"])
async def test_an_unfollowable_next_token_still_marks_the_search_partial(token: str) -> None:
    client = spapi_client(build_fake())
    body = {"items": [], "pagination": {"nextToken": token}}
    calls: list[Any] = []

    async def fake_call(route: Any, payload: Any) -> SpApiResponse:
        calls.append(route)
        return SpApiResponse(status=200, json=body, headers={}, raw=b"")

    client._call = fake_call
    merged = await client.search_catalog([EAN], "EAN")
    assert len(calls) == 1  # the refused token is never sent
    assert merged.json["pagination"] == {"nextToken": UNFOLLOWED_TOKEN}


async def test_no_next_token_is_a_complete_search() -> None:
    client = spapi_client(build_fake())

    async def fake_call(route: Any, payload: Any) -> SpApiResponse:
        return SpApiResponse(status=200, json={"items": [], "pagination": {}}, headers={}, raw=b"")

    client._call = fake_call
    merged = await client.search_catalog([EAN], "EAN")
    assert "pagination" not in merged.json


# ---- v2-1 T11 (AC5): searchCatalogItems by keywords, its own op ----


async def test_keyword_search_devanagari_exact_and_own_bucket() -> None:
    app = build_fake()
    client = spapi_client(app)
    reply = await client.search_catalog_keywords(
        ["सूती कुर्ता", "kurta"], classification_ids=["1968024031"]
    )
    assert reply.status == 200 and reply.json == {"numberOfResults": 0, "items": []}
    (call,) = _calls(app)
    assert f"{call['raw_path']}?{call['query']}" == (
        "/catalog/2022-04-01/items?keywords=%E0%A4%B8%E0%A5%82%E0%A4%A4%E0%A5%80"
        "+%E0%A4%95%E0%A5%81%E0%A4%B0%E0%A5%8D%E0%A4%A4%E0%A4%BE%2Ckurta"
        "&marketplaceIds=A21TJRUUN4KGV"
        "&includedData=summaries%2Cclassifications%2CsalesRanks%2Cattributes"
        "&pageSize=20&classificationIds=1968024031"
    )
    assert client._limiter.calls == ["catalog_keyword_search"]
    assert "identifiers" not in call["query"]


@pytest.mark.parametrize(
    ("keywords", "classes"),
    [
        ([], ()),
        ([f"k{n}" for n in range(21)], ()),
        ([" "], ()),
        (["a,b"], ()),
        (["x" * 101], ()),
        (["bad\x00"], ()),
        ("kurta", ()),
        (["kurta"], ["\uff11\uff12\uff13"]),
        (["kurta"], ["12a"]),
        (["kurta"], ["1" * 21]),
        (["kurta"], [str(n) for n in range(21)]),
        (["kurta"], "123"),
    ],
)
async def test_keyword_search_refused_before_anything(keywords: Any, classes: Any) -> None:
    app = build_fake()
    client = spapi_client(app)
    with pytest.raises(ValueError):
        await client.search_catalog_keywords(keywords, classification_ids=classes)
    assert client._limiter.calls == [] and _calls(app) == []


@pytest.mark.parametrize("size", [0, 21, True])
async def test_keyword_search_page_size_bounds(size: Any) -> None:
    app = build_fake()
    with pytest.raises(ValueError):
        await spapi_client(app).search_catalog_keywords(["kurta"], page_size=size)


async def test_keyword_search_pages_to_the_bound_then_marks_partial() -> None:
    app = build_fake()
    items = [{"asin": f"B0KW{n:06d}"} for n in range(15)]
    await _control(app, spapi_catalog_keywords={"kurta": items})
    client = spapi_client(app)
    reply = await client.search_catalog_keywords(["kurta"], page_size=2)
    assert [i["asin"] for i in reply.json["items"]] == [i["asin"] for i in items[:10]]
    assert reply.json["pagination"] == {"nextToken": "k10"}  # CATALOG_MAX_PAGES (5) reached
    assert client._limiter.calls == ["catalog_keyword_search"] * 5


async def test_barcode_search_unchanged_beside_keywords() -> None:
    app = build_fake()
    client = spapi_client(app)
    await client.search_catalog([EAN], "EAN")
    assert client._limiter.calls == ["catalog_search"]


# ---- v2-6 W3CA-16: the competitor read constants (GET only) ----


def test_competitor_read_ops_are_gets_with_their_own_rates() -> None:
    from app.adapters.amazon import constants as c
    from app.adapters.rates import Rate

    assert tuple(c.RATES) == c.OPERATIONS
    assert c.OPERATIONS[-3:] == (
        "catalog_item_get",
        "pricing_competitive_get",
        "pricing_item_offers_get",
    )
    assert c.RATES["catalog_item_get"] == 1  # Amazon publishes 2 req/s, burst 2
    assert c.RATES["pricing_competitive_get"] == Rate(1, 3, spaced=True)  # Amazon: 0.5/s, burst 1
    # V2 week 2 T01, a staff report only; Amazon: 0.5/s, burst 1
    assert c.RATES["pricing_item_offers_get"] == Rate(1, 3, spaced=True)
    # no POST op: the kill switch's POST allow-list is still createReport alone
    assert {op for op, _, _ in c.POST_READ_ROUTES} == {"report_create"}
    assert not {"pricing_competitive_summary", "fees_estimate_sku"} & set(c.OPERATIONS)


def test_competitor_read_paths_and_included_data() -> None:
    from app.adapters.amazon import constants as c

    assert c.CATALOG_ITEM_PATH == "/catalog/2022-04-01/items/{asin}"
    assert c.COMPETITIVE_PRICE_PATH == "/products/pricing/v0/competitivePrice"
    included = c.CATALOG_ITEM_INCLUDED.split(",")
    # the own item's read: no `attributes`, its facts are the seller's own
    assert included == ["summaries", "classifications", "salesRanks", "productTypes"]
    assert "attributes" not in included
    assert len(set(included)) == len(included)
    # V2 week 2 T12, T20: only the search asks for the family, the facts and the images
    searched = c.CATALOG_SEARCH_INCLUDED.split(",")
    assert searched == [*included, "relationships", "attributes", "images"]
    assert set(searched) <= c.CATALOG_INCLUDED_DATA
    # the keyword search's default set stays as it was: W3CA-18 lets a caller pass this one
    assert c.CATALOG_KEYWORD_INCLUDED == "summaries,classifications,salesRanks,attributes"


def test_competitor_rate_comments_cite_amazon_quota() -> None:
    from pathlib import Path

    from app.adapters.amazon import constants as c

    text = Path(c.__file__).read_text(encoding="utf-8")
    block = text[text.index("v2-6 W3CA-16") : text.index("OPERATIONS: Final")]
    assert "getCatalogItem" in block and "2 req/s burst 2" in block
    assert "getCompetitivePricing" in block and "0.5 req/s burst 1" in block


# ---- v2-6 W3CA-18: the keyword search's `included` and `max_pages` ----

DEFAULT_KEYWORD_URL = (
    "/catalog/2022-04-01/items?keywords=kurta&marketplaceIds=A21TJRUUN4KGV"
    "&includedData=summaries%2Cclassifications%2CsalesRanks%2Cattributes&pageSize=20"
)


async def test_keyword_defaults_are_byte_identical() -> None:
    app = build_fake()
    client = spapi_client(app)
    await client.search_catalog_keywords(["kurta"])
    from app.adapters.amazon import constants as c

    await client.search_catalog_keywords(
        ["kurta"], included=c.CATALOG_KEYWORD_INCLUDED, max_pages=c.CATALOG_MAX_PAGES
    )
    first, second = _calls(app)
    assert f"{first['raw_path']}?{first['query']}" == DEFAULT_KEYWORD_URL
    assert f"{second['raw_path']}?{second['query']}" == DEFAULT_KEYWORD_URL


async def test_keyword_search_can_ask_for_product_types() -> None:
    from app.adapters.amazon import constants as c

    app = build_fake()
    client = spapi_client(app)
    await client.search_catalog_keywords(["kurta"], included=c.CATALOG_ITEM_INCLUDED)
    (call,) = _calls(app)
    assert "includedData=summaries%2Cclassifications%2CsalesRanks%2CproductTypes" in (call["query"])
    assert client._limiter.calls == ["catalog_keyword_search"]


async def test_max_pages_one_makes_one_call_and_keeps_the_token() -> None:
    """Guard-must-fail: ignore `max_pages` and the search follows the token (2+ calls)."""
    app = build_fake()
    items = [{"asin": f"B0KW{n:06d}"} for n in range(5)]
    await _control(app, spapi_catalog_keywords={"kurta": items})
    client = spapi_client(app)
    reply = await client.search_catalog_keywords(["kurta"], page_size=2, max_pages=1)
    assert [i["asin"] for i in reply.json["items"]] == [i["asin"] for i in items[:2]]
    assert reply.json["pagination"] == {"nextToken": "k2"}  # partial: the next token stays
    assert client._limiter.calls == ["catalog_keyword_search"]
    assert len(_calls(app)) == 1


async def test_max_pages_bounds_the_walk() -> None:
    app = build_fake()
    items = [{"asin": f"B0KW{n:06d}"} for n in range(9)]
    await _control(app, spapi_catalog_keywords={"kurta": items})
    client = spapi_client(app)
    reply = await client.search_catalog_keywords(["kurta"], page_size=2, max_pages=3)
    assert len(reply.json["items"]) == 6
    assert reply.json["pagination"] == {"nextToken": "k6"}
    assert client._limiter.calls == ["catalog_keyword_search"] * 3


@pytest.mark.parametrize(
    "over",
    [
        {"max_pages": 0},
        {"max_pages": 6},
        {"max_pages": True},
        {"max_pages": 1.0},
        {"max_pages": "1"},
        {"included": ""},
        {"included": "summaries,summaries"},
        {"included": "summaries,offers"},
        {"included": "summaries, productTypes"},
        {"included": "summaries&pageSize=1"},
        {"included": ["summaries"]},
    ],
)
async def test_included_and_max_pages_refused_before_anything(over: dict[str, Any]) -> None:
    app = build_fake()
    client = spapi_client(app)
    with pytest.raises(ValueError):
        await client.search_catalog_keywords(["kurta"], **over)
    assert client._limiter.calls == [] and _calls(app) == []
    assert client.used_secrets() == []
