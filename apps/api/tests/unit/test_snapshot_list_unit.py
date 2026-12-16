"""v2-1 T28 (AC10; D18): the snapshot list without a database: its (account, SKU) cursor, the item
shape (no raw marketplace payload) and the Listing Health gate (the catalog import switch alone
never opens it). The rows and filters are `tests/integration/test_listing_health_snapshots_list_api.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.api.errors import ApiError
from app.api.pagination import (
    decode_sku_cursor,
    encode_cursor,
    encode_sku_cursor,
    encode_tagged_cursor,
)
from app.api.v1.schemas.listing_health import ListingSnapshotOut
from app.core.config import get_settings
from app.repositories.listing_health import SnapshotListRow
from app.services.listing_health import snapshot_list
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.api_requests import BEARER, PREFIX
from tests.support.fake_auth import FAKE_TENANT

ACCOUNT = uuid.UUID("0b1c2d3e-0000-4000-8000-00000000f001")
T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
URL = f"{PREFIX}/listing-health/snapshots"


def row(**over: Any) -> SnapshotListRow:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "marketplace_account_id": ACCOUNT,
        "marketplace": "amazon",
        "seller_sku": "SKU-1",
        "asin": "B0CXYZ1234",
        "listing_id": None,
        "origin": "catalog_import",
        "product_type": "SHIRT",
        "statuses": ("BUYABLE", "DISCOVERABLE"),
        "suppressed": False,
        "suppressed_signal": None,
        "title": "Linen shirt",
        "price": Decimal("499.00"),
        "content_digest": bytes(range(32)),
        "fetched_at": T0,
        **over,
    }
    return SnapshotListRow(**values)


# ---- the cursor ----


@pytest.mark.parametrize("sku", ["SKU-1", "a,b", "क-1", "x" * 40])
def test_sku_cursor_round_trips(sku: str) -> None:
    assert decode_sku_cursor(encode_sku_cursor(ACCOUNT, sku)) == (ACCOUNT, sku)


@pytest.mark.parametrize(
    "cursor",
    [
        # fixed ids: a random one changes the test id per xdist worker
        encode_cursor(T0, uuid.UUID(int=1)),  # a time cursor of another list
        encode_tagged_cursor("sku", T0, uuid.UUID(int=2)),
        "not-a-cursor!",
        "",
    ],
)
def test_other_cursors_are_422(cursor: str) -> None:
    with pytest.raises(ApiError) as caught:
        decode_sku_cursor(cursor)
    assert caught.value.status == 422


# ---- the item ----


def test_item_carries_no_raw_payload_and_validates() -> None:
    body = snapshot_list.item(row(listing_id=uuid.uuid4()))
    out = ListingSnapshotOut.model_validate(body)
    assert out.in_kuinn is True
    assert out.price is not None and out.price.amount == Decimal("499.00")
    assert out.price.currency == "INR"
    assert out.content_digest == bytes(range(32)).hex()
    assert not {"attributes", "issues", "offers", "changes", "content"} & set(body)


def test_item_without_price_and_with_unknown_statuses() -> None:
    body = snapshot_list.item(row(price=None, statuses=("BUYABLE", "SOMETHING_NEW")))
    out = ListingSnapshotOut.model_validate(body)
    assert out.price is None and out.statuses == ["BUYABLE"] and out.in_kuinn is False


# ---- the gate ----


@pytest.fixture
def client(
    make_app: Callable[[], FastAPI], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., TestClient]]:
    def factory(**env: str) -> TestClient:
        for name in ("LISTING_HEALTH_ENABLED", "CATALOG_IMPORT_ENABLED", "V2_PILOT_TENANT_IDS"):
            monkeypatch.delenv(name, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        return TestClient(make_app(), raise_server_exceptions=False)

    yield factory
    get_settings.cache_clear()


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"CATALOG_IMPORT_ENABLED": "on"},
        {"LISTING_HEALTH_ENABLED": "off", "CATALOG_IMPORT_ENABLED": "on"},
        {"LISTING_HEALTH_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": str(uuid.uuid4())},
    ],
    ids=["unset", "only_catalog_import", "health_off", "pilot_unlisted"],
)
def test_501_unless_listing_health_is_on(
    client: Callable[..., TestClient], env: dict[str, str]
) -> None:
    response = client(**env).get(URL, headers=BEARER)
    assert response.status_code == 501, response.text
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"


@pytest.mark.parametrize(
    "env",
    [
        {"LISTING_HEALTH_ENABLED": "on"},
        {"LISTING_HEALTH_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": str(FAKE_TENANT)},
    ],
    ids=["on", "pilot_listed"],
)
def test_listing_health_on_opens_it_and_pages_by_sku(
    client: Callable[..., TestClient], monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    """Guard-must-fail: a gate that always answers 501 passes the case above, never this one."""
    asked: list[dict[str, Any]] = []

    async def page(_principal: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], bool]:
        asked.append(kwargs)
        return [snapshot_list.item(row(seller_sku="SKU-9"))], True

    monkeypatch.setattr(snapshot_list, "page", page)
    app = client(**env)
    response = app.get(URL, headers=BEARER, params={"limit": 1, "suppressed": "true"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["page"]["has_more"] is True
    assert decode_sku_cursor(body["page"]["next_cursor"]) == (ACCOUNT, "SKU-9")
    assert asked[0]["suppressed"] is True and asked[0]["in_kuinn"] is None
    following = app.get(URL, headers=BEARER, params={"cursor": body["page"]["next_cursor"]})
    assert following.status_code == 200
    assert asked[1]["after"] == (ACCOUNT, "SKU-9")
