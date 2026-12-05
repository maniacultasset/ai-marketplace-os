"""v2-1 T12 (Week 1 part; AC4): the fake SP-API's snapshot knobs. The item GET adds `offers`
only when `includedData` names it; `spapi_offer` and `spapi_enforcement` are sticky; `spapi_get
buyable_only` reads BUYABLE without DISCOVERABLE. No network: the fake runs in process."""

from __future__ import annotations

from typing import Any

import httpx
from tests.support.fake_marketplace import build_fake, issue_token, reset_prefix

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
