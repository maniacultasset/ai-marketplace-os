"""v2-1 T12 (Week 1 part; AC4): the fake SP-API's snapshot knobs. The item GET adds `offers`
only when `includedData` names it; `spapi_offer` and `spapi_enforcement` are sticky; `spapi_get
buyable_only` reads BUYABLE without DISCOVERABLE. No network: the fake runs in process."""

from __future__ import annotations

import gzip
import hashlib
import zlib
from typing import Any

import httpx
import pytest
from tests.support.fake_marketplace import (
    FakeConfig,
    build_fake,
    catalog_attributes,
    catalog_images,
    issue_token,
    reset_prefix,
)

SELLER = "A1FAKESELLER"
ITEMS = f"/listings/2021-08-01/items/{SELLER}"
V1_QUERY = {"marketplaceIds": "A21TJRUUN4KGV", "includedData": "summaries,attributes,issues"}
SNAPSHOT_QUERY = {**V1_QUERY, "includedData": "summaries,attributes,issues,offers"}
OFFER_ATTRIBUTE = {
    "purchasable_offer": [
        {
            "marketplace_id": "A21TJRUUN4KGV",
            "currency": "INR",
            "our_price": [{"schedule": [{"value_with_tax": 649.5}]}],
        }
    ]
}


def _store(app: Any, sku: str, attributes: dict[str, Any] | None = None) -> None:
    app.state.fake.spapi_items[(SELLER, sku)] = {
        "productType": "KURTA",
        "attributes": {"item_name": [{"value": "Kurta"}], **(attributes or {})},
        "issues": [],
    }


async def _get(app: Any, path: str, query: dict[str, str]) -> httpx.Response:
    token = issue_token(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        return await client.get(path, params=query, headers={"x-amz-access-token": token})


async def _control(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        response = await client.post("/__control", json=body)
        assert response.status_code == 200


async def test_v1_get_has_no_offers_key() -> None:
    app = build_fake()
    _store(app, "SKU-1", OFFER_ATTRIBUTE)
    body = (await _get(app, f"{ITEMS}/SKU-1", V1_QUERY)).json()
    assert "offers" not in body
    assert set(body) == {"sku", "summaries", "attributes", "issues"}


async def test_offers_default_to_the_stored_purchasable_offer() -> None:
    app = build_fake()
    _store(app, "SKU-1", OFFER_ATTRIBUTE)
    body = (await _get(app, f"{ITEMS}/SKU-1", SNAPSHOT_QUERY)).json()
    assert body["offers"] == [
        {
            "marketplaceId": "A21TJRUUN4KGV",
            "offerType": "B2C",
            "price": {"currencyCode": "INR", "amount": "649.50"},
        }
    ]


async def test_offers_empty_without_a_stored_offer() -> None:
    app = build_fake()
    _store(app, "SKU-1")
    body = (await _get(app, f"{ITEMS}/SKU-1", SNAPSHOT_QUERY)).json()
    assert body["offers"] == []


async def test_spapi_offer_is_sticky() -> None:
    app = build_fake()
    _store(app, "SKU-1", OFFER_ATTRIBUTE)
    await _control(app, spapi_offer={"SKU-1": "499.00"})
    for _ in range(2):
        body = (await _get(app, f"{ITEMS}/SKU-1", SNAPSHOT_QUERY)).json()
        assert body["offers"][0]["price"] == {"currencyCode": "INR", "amount": "499.00"}


async def test_spapi_enforcement_adds_a_sticky_issue() -> None:
    app = build_fake()
    _store(app, "SKU-1")
    await _control(
        app,
        spapi_enforcement={"SKU-1": {"action": "SEARCH_SUPPRESSED", "exemption": "NOT_EXEMPT"}},
    )
    for _ in range(2):
        issues = (await _get(app, f"{ITEMS}/SKU-1", V1_QUERY)).json()["issues"]
        enforced = [i for i in issues if "enforcements" in i]
        assert len(enforced) == 1
        assert enforced[0]["enforcements"] == {
            "actions": [{"action": "SEARCH_SUPPRESSED"}],
            "exemption": {"status": "NOT_EXEMPT"},
        }


async def test_spapi_enforcement_can_carry_an_expiry_date() -> None:
    app = build_fake()
    _store(app, "SKU-1")
    until = {"exemption": "EXEMPT_UNTIL_EXPIRY_DATE", "expiry_date": "2999-01-01T00:00:00.000Z"}
    await _control(app, spapi_enforcement={"SKU-1": {"action": "LISTING_SUPPRESSED", **until}})
    issues = (await _get(app, f"{ITEMS}/SKU-1", V1_QUERY)).json()["issues"]
    (found,) = [i["enforcements"]["exemption"] for i in issues if "enforcements" in i]
    assert found == {"status": until["exemption"], "expiryDate": until["expiry_date"]}


async def test_buyable_only_reads_buyable_without_discoverable() -> None:
    app = build_fake()
    _store(app, "SKU-1")
    await _control(app, spapi_get={"SKU-1": "buyable_only"})
    summary = (await _get(app, f"{ITEMS}/SKU-1", V1_QUERY)).json()["summaries"][0]
    assert summary["status"] == ["BUYABLE"]
    assert summary["asin"]


async def test_unknown_knob_values_are_ignored() -> None:
    app = build_fake()
    await _control(
        app,
        spapi_offer=["not", "a", "dict"],
        spapi_enforcement={"SKU-1": "not a dict"},
        spapi_get={"SKU-1": "nonsense"},
    )
    assert app.state.fake.spapi_offer == {}
    assert app.state.fake.spapi_enforcement == {}
    assert app.state.fake.spapi_get == {}


async def test_reset_prefix_clears_the_new_knobs() -> None:
    app = build_fake()
    _store(app, "RUN1-A")
    await _control(
        app,
        spapi_offer={"RUN1-A": "1.00", "RUN2-A": "2.00"},
        spapi_enforcement={"RUN1-A": {"action": "LISTING_SUPPRESSED"}},
    )
    reset_prefix(app.state.fake, "RUN1-")
    assert app.state.fake.spapi_offer == {"RUN2-A": "2.00"}
    assert app.state.fake.spapi_enforcement == {}


async def test_calls_record_the_included_data() -> None:
    app = build_fake()
    _store(app, "SKU-1")
    await _get(app, f"{ITEMS}/SKU-1", SNAPSHOT_QUERY)
    (call,) = app.state.fake.calls
    assert call["method"] == "GET"
    assert call["query"] == (
        "marketplaceIds=A21TJRUUN4KGV&includedData=summaries%2Cattributes%2Cissues%2Coffers"
    )


# ---- v2-1 T12 (rest): searchListingsItems and the keyword search ----

SEARCH = {"marketplaceIds": "A21TJRUUN4KGV", "identifiersType": "SKU", "pageSize": "20"}


async def _search(app: Any, skus: list[str], **extra: str) -> httpx.Response:
    return await _get(app, ITEMS, {**SEARCH, "identifiers": ",".join(skus), **extra})


async def test_listings_search_answers_stored_and_catalog_skus() -> None:
    app = build_fake()
    _store(app, "SKU-1", OFFER_ATTRIBUTE)
    await _control(app, spapi_catalog_listings={"rows": [{"sku": "CAT-1", "price": "399.00"}]})
    response = await _search(app, ["SKU-1", "CAT-1", "UNKNOWN"])
    assert response.status_code == 200
    body = response.json()
    assert body["numberOfResults"] == 2
    assert [item["sku"] for item in body["items"]] == ["SKU-1", "CAT-1"]
    for item in body["items"]:
        assert set(item) >= {"sku", "summaries", "attributes", "issues", "offers"}
    assert body["items"][1]["offers"][0]["price"]["amount"] == "399.00"
    (call,) = app.state.fake.calls
    assert call["path"] == ITEMS and "identifiersType=SKU" in call["query"]


async def test_listings_search_catalog_row_text() -> None:
    """A catalog row's optional bullets and description read as Amazon attributes; a row
    without them carries `item_name` only."""
    app = build_fake()
    rows = [
        {
            "sku": "CAT-1",
            "item_name": "Tee",
            "bullets": ["Cotton", "Regular fit"],
            "description": "A tee.",
        },
        {"sku": "CAT-2", "item_name": "Plain"},
    ]
    await _control(app, spapi_catalog_listings={"rows": rows})
    items = (await _search(app, ["CAT-1", "CAT-2"])).json()["items"]
    full, plain = items[0]["attributes"], items[1]["attributes"]
    assert [b["value"] for b in full["bullet_point"]] == ["Cotton", "Regular fit"]
    assert full["product_description"][0]["value"] == "A tee."
    assert set(plain) == {"item_name"}


async def test_listings_search_400s() -> None:
    app = build_fake()
    assert (await _search(app, ["A"], identifiersType="ASIN")).status_code == 400
    assert (await _search(app, [f"S{n}" for n in range(21)])).status_code == 400
    assert (await _get(app, ITEMS, {**SEARCH, "identifiers": ""})).status_code == 400
    assert (await _search(app, ["A"], pageSize="21")).status_code == 400


async def test_listings_search_oversize_pads_twenty_past_4_mib_and_ten_under() -> None:
    app = build_fake()
    skus = [f"SKU-{n}" for n in range(20)]
    for sku in skus:
        _store(app, sku)
    await _control(app, spapi_search_oversize=skus)
    full = await _search(app, skus)
    half = await _search(app, skus[:10])
    assert len(full.content) > 4 * 1024 * 1024
    assert len(half.content) < 4 * 1024 * 1024


async def test_listings_search_paginates_on_request() -> None:
    app = build_fake()
    for n in range(5):
        _store(app, f"SKU-{n}")
    await _control(app, spapi_search_paginate=2)
    skus = [f"SKU-{n}" for n in range(5)]
    first = (await _search(app, skus)).json()
    assert len(first["items"]) == 2 and first["pagination"] == {"nextToken": "p2"}
    second = (await _search(app, skus, pageToken="p2")).json()
    assert [i["sku"] for i in second["items"]] == ["SKU-2", "SKU-3"]


CATALOG = "/catalog/2022-04-01/items"


async def test_keyword_search_answers_scripted_items() -> None:
    app = build_fake()
    item = {"asin": "B0KEYWORD1", "summaries": [{"itemName": "Kurta"}]}
    await _control(app, spapi_catalog_keywords={"kurta": [item]})
    query = {"marketplaceIds": "A21TJRUUN4KGV", "keywords": "kurta", "pageSize": "20"}
    body = (await _get(app, CATALOG, query)).json()
    assert body == {"numberOfResults": 1, "items": [item]}
    with_class = {**query, "classificationIds": "1968024031"}
    assert (await _get(app, CATALOG, with_class)).status_code == 200


async def test_keyword_search_gives_attributes_and_images_only_when_asked() -> None:
    app = build_fake()
    item: dict[str, Any] = {
        "asin": "B0KEYWORD1",
        "attributes": catalog_attributes(fit_type="Slim"),
        "images": catalog_images(2),
    }
    await _control(app, spapi_catalog_keywords={"kurta": [item]})
    query = {"marketplaceIds": "A21TJRUUN4KGV", "keywords": "kurta", "includedData": "summaries"}
    assert (await _get(app, CATALOG, query)).json()["items"] == [{"asin": "B0KEYWORD1"}]
    query["includedData"] = "attributes,images"
    assert (await _get(app, CATALOG, query)).json()["items"] == [item]
    # as in Amazon's sample: each picture in two sizes, and the colour picture beside them
    assert [i["variant"] for i in item["images"][0]["images"]] == [
        *("MAIN", "MAIN", "PT01", "PT01", "SWCH", "SWCH")
    ]


async def test_keyword_search_400s() -> None:
    app = build_fake()
    base = {"marketplaceIds": "A21TJRUUN4KGV"}
    both = {**base, "keywords": "kurta", "identifiers": "8901234567890", "identifiersType": "EAN"}
    assert (await _get(app, CATALOG, both)).status_code == 400
    assert (await _get(app, CATALOG, {**base, "classificationIds": "1"})).status_code == 400
    barcode = {**base, "identifiers": "8901234567890", "identifiersType": "EAN"}
    assert (await _get(app, CATALOG, barcode)).status_code == 200  # the barcode search as before


# ---- v2-1 T13: reports, documents, the download, quotas ----


async def _post(app: Any, path: str, body: Any, token: str | None = None) -> httpx.Response:
    token = token or issue_token(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        return await client.post(path, json=body, headers={"x-amz-access-token": token})


async def _plain(app: Any, url: str, **headers: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        return await client.get(url, headers=headers)


REPORTS = "/reports/2021-06-30/reports"
MERCHANT = {"reportType": "GET_MERCHANT_LISTINGS_ALL_DATA", "marketplaceIds": ["A21TJRUUN4KGV"]}


async def test_report_create_and_state_walk() -> None:
    app = build_fake()
    await _control(app, spapi_report={"states": ["IN_QUEUE", "IN_PROGRESS", "DONE"]})
    created = await _post(app, REPORTS, MERCHANT)
    assert created.status_code == 202
    report_id = created.json()["reportId"]
    assert report_id.isdigit()
    seen = [(await _get(app, f"{REPORTS}/{report_id}", {})).json() for _ in range(4)]
    assert [s["processingStatus"] for s in seen] == ["IN_QUEUE", "IN_PROGRESS", "DONE", "DONE"]
    assert "reportDocumentId" not in seen[0] and seen[2]["reportDocumentId"]
    assert app.state.fake.calls[0]["method"] == "POST"
    assert app.state.fake.calls[0]["body_sha256"] != hashlib.sha256(b"").hexdigest()


async def test_report_fatal_and_cancelled_are_scriptable() -> None:
    app = build_fake()
    for final in ("FATAL", "CANCELLED"):
        await _control(app, spapi_report={"states": [final]})
        report_id = (await _post(app, REPORTS, MERCHANT)).json()["reportId"]
        got = (await _get(app, f"{REPORTS}/{report_id}", {})).json()
        assert got["processingStatus"] == final


async def test_report_create_400s() -> None:
    app = build_fake()
    assert (await _post(app, REPORTS, {**MERCHANT, "reportType": "X"})).status_code == 400
    two = {**MERCHANT, "marketplaceIds": ["A21TJRUUN4KGV", "A1F83G8C2ARO7P"]}
    assert (await _post(app, REPORTS, two)).status_code == 400
    assert (await _post(app, REPORTS, MERCHANT, token="not-issued")).status_code == 403


async def _document(app: Any, **listings: Any) -> dict[str, Any]:
    await _control(app, spapi_catalog_listings=listings)
    report_id = (await _post(app, REPORTS, MERCHANT)).json()["reportId"]
    doc_id = (await _get(app, f"{REPORTS}/{report_id}", {})).json()["reportDocumentId"]
    reply = await _get(app, f"/reports/2021-06-30/documents/{doc_id}", {})
    assert reply.status_code == 200
    document: dict[str, Any] = reply.json()
    return document


async def test_document_download_bom_tsv_and_token_refusal() -> None:
    app = build_fake()
    doc = await _document(app, rows=[{"sku": "SKU-1", "asin": "B0AAAAAAA1", "price": "499.00"}])
    assert "compressionAlgorithm" not in doc
    assert doc["url"].startswith("http://fake.test/__report_docs/")
    assert "X-Amz-Signature=" in doc["url"]
    with_token = await _plain(app, doc["url"], **{"x-amz-access-token": issue_token(app)})
    assert with_token.status_code == 400
    plain = await _plain(app, doc["url"])
    assert plain.status_code == 200
    assert plain.content.startswith(b"\xef\xbb\xbfitem-name\t")
    assert b"\tSKU-1\t499.00\t" in plain.content


async def test_document_gzip_and_base() -> None:
    app = build_fake(FakeConfig(report_doc_base="https://reports.fake.amazonaws.com"))
    doc = await _document(app, rows=[{"sku": "SKU-1"}], gzip=True)
    assert doc["compressionAlgorithm"] == "GZIP"
    assert doc["url"].startswith("https://reports.fake.amazonaws.com/__report_docs/")
    path = doc["url"].split("amazonaws.com", 1)[1]
    raw = (await _plain(app, path)).content
    assert gzip.decompress(raw).startswith(b"\xef\xbb\xbf")


async def test_document_pad_to() -> None:
    app = build_fake()
    doc = await _document(app, rows=[{"sku": "SKU-1"}], pad_to=3 * 1024 * 1024)
    assert len((await _plain(app, doc["url"])).content) >= 3 * 1024 * 1024


async def test_download_expiry_and_one_shot_faults() -> None:
    app = build_fake()
    doc = await _document(app, rows=[{"sku": "SKU-1"}])
    await _control(app, spapi_report_body="redirect")
    assert (await _plain(app, doc["url"])).status_code == 302
    await _control(app, spapi_report_body="content_encoding")
    encoded = await _plain(app, doc["url"])
    assert encoded.headers["content-encoding"] == "gzip"
    await _control(app, spapi_report_body="corrupt_gzip")
    corrupt = (await _plain(app, doc["url"])).content
    with pytest.raises((EOFError, OSError)):
        gzip.decompress(corrupt)
    assert (await _plain(app, doc["url"])).status_code == 200  # one-shot
    await _control(app, spapi_report_expire_after=1)
    assert (await _plain(app, doc["url"])).status_code == 200
    assert (await _plain(app, doc["url"])).status_code == 403


async def test_download_gzip_bomb_fault() -> None:
    app = build_fake()
    doc = await _document(app, rows=[{"sku": "SKU-1"}])
    await _control(app, spapi_report_body="gzip_bomb")
    bomb = (await _plain(app, doc["url"])).content
    assert len(bomb) < 1024 * 1024
    assert len(zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(bomb, 64 * 1024 * 1024 + 2)) > (
        64 * 1024 * 1024
    )


async def test_quota_bucket_answers_429_past_the_burst() -> None:
    now = [1_000.0]
    app = build_fake(FakeConfig(enforce_quotas=True, clock=lambda: now[0]))
    token = issue_token(app)
    statuses = [(await _post(app, REPORTS, MERCHANT, token=token)).status_code for _ in range(16)]
    assert statuses[:15] == [202] * 15 and statuses[15] == 429
    now[0] += 60  # one token per 60 s at 0.0167/s
    assert (await _post(app, REPORTS, MERCHANT, token=token)).status_code == 202


async def test_quotas_off_by_default() -> None:
    app = build_fake()
    token = issue_token(app)
    for _ in range(20):
        assert (await _post(app, REPORTS, MERCHANT, token=token)).status_code == 202


# ---- v2-6 W3CA-21: getCatalogItem and getCompetitivePricing ----

ASIN = "B0ABCDEF12"
OTHER = "B0ZZZZZZ99"
ITEM_PATH = f"/catalog/2022-04-01/items/{ASIN}"
ITEM_QUERY = {"marketplaceIds": "A21TJRUUN4KGV", "includedData": "summaries,productTypes"}
PRICE_PATH = "/products/pricing/v0/competitivePrice"
PRICE_QUERY = {"MarketplaceId": "A21TJRUUN4KGV", "ItemType": "Asin", "Asins": ASIN}
ITEM = {
    "summaries": [{"marketplaceId": "A21TJRUUN4KGV", "itemName": "Kurta", "brand": "Acme"}],
    "productTypes": [{"marketplaceId": "A21TJRUUN4KGV", "productType": "KURTA"}],
}


async def test_catalog_item_answers_the_scripted_item() -> None:
    app = build_fake()
    await _control(app, spapi_catalog_item={ASIN: ITEM})
    response = await _get(app, ITEM_PATH, ITEM_QUERY)
    assert response.status_code == 200
    assert response.json() == {"asin": ASIN, **ITEM}
    (call,) = app.state.fake.calls
    assert call["path"] == ITEM_PATH and call["method"] == "GET"


async def test_catalog_item_404_400_and_auth() -> None:
    app = build_fake()
    assert (await _get(app, ITEM_PATH, ITEM_QUERY)).status_code == 404
    bad = await _get(app, "/catalog/2022-04-01/items/b0abcdef12", ITEM_QUERY)
    assert bad.status_code == 400
    assert (await _get(app, ITEM_PATH, {})).status_code == 400  # marketplaceIds required
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        assert (await client.get(ITEM_PATH, params=ITEM_QUERY)).status_code == 403


async def test_pricing_writes_the_amount_as_raw_number_text() -> None:
    app = build_fake()
    await _control(app, spapi_pricing={ASIN: {"amount": "499.50", "currency": "INR"}})
    response = await _get(app, PRICE_PATH, {**PRICE_QUERY, "Asins": f"{ASIN},{OTHER}"})
    assert response.status_code == 200
    assert b'"Amount": 499.50' in response.content  # not 499.5, not a string
    first, second = response.json()["payload"]
    assert first["ASIN"] == ASIN and first["status"] == "Success"
    (price,) = first["Product"]["CompetitivePricing"]["CompetitivePrices"]
    assert price["CompetitivePriceId"] == "1"
    assert price["sellerId"] and price["belongsToRequester"] is False  # B12: ids to drop
    assert price["Price"]["ListingPrice"]["CurrencyCode"] == "INR"
    assert second["Product"]["CompetitivePricing"]["CompetitivePrices"] == []  # unscripted


@pytest.mark.parametrize(
    "query",
    [
        {**PRICE_QUERY, "ItemType": "Sku"},
        {k: v for k, v in PRICE_QUERY.items() if k != "MarketplaceId"},
        {**PRICE_QUERY, "Asins": ""},
        {**PRICE_QUERY, "Asins": ",".join(f"B0{n:08d}" for n in range(21))},
        {**PRICE_QUERY, "Asins": "b0abcdef12"},
        {**PRICE_QUERY, "Skus": "SKU-1"},
    ],
)
async def test_pricing_400s(query: dict[str, str]) -> None:
    app = build_fake()
    assert (await _get(app, PRICE_PATH, query)).status_code == 400


@pytest.mark.parametrize(
    ("op", "path", "query"),
    [
        ("catalog_item_get", ITEM_PATH, ITEM_QUERY),
        ("pricing_competitive_get", PRICE_PATH, PRICE_QUERY),
    ],
)
@pytest.mark.parametrize(("mode", "status"), [("403", 403), ("429", 429), ("500", 500)])
async def test_market_fail_status_faults(
    op: str, path: str, query: dict[str, str], mode: str, status: int
) -> None:
    app = build_fake()
    await _control(app, spapi_catalog_item={ASIN: ITEM}, spapi_market_fail={op: mode})
    first = await _get(app, path, query)
    assert first.status_code == status
    if mode == "429":
        assert first.headers["Retry-After"] == "1"
    assert (await _get(app, path, query)).status_code == status  # sticky


async def test_market_fail_times_then_clears() -> None:
    app = build_fake()
    await _control(
        app,
        spapi_catalog_item={ASIN: ITEM},
        spapi_market_fail={"catalog_item_get": {"mode": "429", "times": 1}},
    )
    assert (await _get(app, ITEM_PATH, ITEM_QUERY)).status_code == 429
    assert (await _get(app, ITEM_PATH, ITEM_QUERY)).status_code == 200


async def test_market_fail_client_error_and_non_inr() -> None:
    app = build_fake()
    await _control(app, spapi_pricing={ASIN: {"amount": "10.00"}})
    await _control(app, spapi_market_fail={"pricing_competitive_get": "client_error"})
    (entry,) = (await _get(app, PRICE_PATH, PRICE_QUERY)).json()["payload"]
    assert entry["status"] == "ClientError"
    await _control(app, spapi_market_fail={"pricing_competitive_get": "non_inr"})
    (entry,) = (await _get(app, PRICE_PATH, PRICE_QUERY)).json()["payload"]
    (price,) = entry["Product"]["CompetitivePricing"]["CompetitivePrices"]
    assert price["Price"]["ListingPrice"]["CurrencyCode"] == "USD"
    await _control(app, spapi_market_fail={"catalog_item_get": "client_error"})
    await _control(app, spapi_catalog_item={ASIN: ITEM})
    assert (await _get(app, ITEM_PATH, ITEM_QUERY)).status_code == 400


async def test_edit_changes_a_stored_item_until_the_next_write_of_it() -> None:
    app = build_fake()
    title = {"value": "Kurta", "language_tag": "en_IN", "marketplace_id": "A21TJRUUN4KGV"}
    _store(app, "SKU-1", {"item_name": [title], "color": [{"value": "Blue"}]})
    _store(app, "SKU-2")
    await _control(app, spapi_edit={"SKU-1": {"item_name": "Their kurta", "color": None}})

    async def read(sku: str) -> Any:
        return (await _get(app, f"{ITEMS}/{sku}", V1_QUERY)).json()["attributes"]

    # Only the text is another one: the entry keeps its language and marketplace.
    assert await read("SKU-1") == {"item_name": [{**title, "value": "Their kurta"}]}
    assert await read("SKU-2") == {"item_name": [{"value": "Kurta"}]}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        patch = {"op": "replace", "path": "/attributes/item_name", "value": [title]}
        response = await client.patch(
            f"{ITEMS}/SKU-1",
            params={"marketplaceIds": "A21TJRUUN4KGV"},
            json={"productType": "KURTA", "patches": [patch]},
            headers={"x-amz-access-token": issue_token(app)},
        )
        assert response.json()["status"] == "ACCEPTED"
    assert await read("SKU-1") == {"item_name": [title]}


async def test_edit_of_a_new_attribute_and_of_an_item_that_is_not_there() -> None:
    app = build_fake()
    _store(app, "SKU-1")
    await _control(app, spapi_edit={"SKU-1": {"product_description": "Soft"}, "SKU-9": {"a": "b"}})
    fake = app.state.fake
    assert fake.spapi_items[(SELLER, "SKU-1")]["attributes"]["product_description"] == [
        {"value": "Soft"}
    ]
    assert (SELLER, "SKU-9") not in fake.spapi_items


async def test_market_reset_clears_the_knobs() -> None:
    app = build_fake()
    await _control(
        app,
        spapi_catalog_item={ASIN: ITEM},
        spapi_pricing={ASIN: {"amount": "1"}},
        spapi_market_fail={"pricing_competitive_get": "403"},
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        response = await client.post("/__control/reset", json={"market": True})
        assert response.json() == {"reset": "market"}
    fake = app.state.fake
    assert fake.spapi_catalog_item == {} and fake.spapi_pricing == {}
    assert fake.spapi_market_fail == {}


async def test_market_quota_buckets() -> None:
    clock = {"t": 0.0}
    app = build_fake(FakeConfig(enforce_quotas=True, clock=lambda: clock["t"]))
    await _control(app, spapi_catalog_item={ASIN: ITEM})
    assert (await _get(app, PRICE_PATH, PRICE_QUERY)).status_code == 200
    assert (await _get(app, PRICE_PATH, PRICE_QUERY)).status_code == 429  # burst 1
    clock["t"] = 2.0  # 0.5/s refills one token
    assert (await _get(app, PRICE_PATH, PRICE_QUERY)).status_code == 200
    assert (await _get(app, ITEM_PATH, ITEM_QUERY)).status_code == 200
    assert (await _get(app, ITEM_PATH, ITEM_QUERY)).status_code == 200
    assert (await _get(app, ITEM_PATH, ITEM_QUERY)).status_code == 429  # burst 2


def test_fake_runs_as_a_script_with_the_market_read_routes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    """The launchers (Makefile, scripts/ci/fake_marketplace.sh, scripts/e2e/lib/fresh_stack.sh)
    run the file as a script, so every route name must exist before the `__main__` guard runs."""
    import runpy
    import sys
    import types
    from pathlib import Path

    import tests.support.fake_marketplace as fake_module

    served: list[Any] = []
    stub = types.ModuleType("uvicorn")
    stub.run = lambda app, **_: served.append(app)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "uvicorn", stub)
    monkeypatch.setattr(sys, "argv", ["fake_marketplace.py", "--port", "4999"])
    monkeypatch.chdir(tmp_path)  # no local .env: the run must not depend on this machine
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(str(Path(fake_module.__file__)), run_name="__main__")
    assert exit_info.value.code == 0
    paths = {getattr(route, "path", None) for route in served[0].routes}
    assert {"/catalog/2022-04-01/items/{asin}", "/products/pricing/v0/competitivePrice"} <= paths
