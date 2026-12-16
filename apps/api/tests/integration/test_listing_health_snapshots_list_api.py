"""v2-1 T28 (AC10; D18) [DB]: `GET /listing-health/snapshots` over HTTP, with its case matrix.

The latest row of each (account, SKU) only, then the filters (`marketplace_account_id`,
`in_kuinn`, `suppressed`), keyset on (account, SKU); a SKU suppressed once and live again is
not listed under `suppressed=true`; no raw `attributes`, `issues`, `offers` or `changes` key is
in the body. 501 unless `LISTING_HEALTH_ENABLED` is on for the caller's tenant (the catalog
import switch alone does not open it)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .products_support import bad_bearer

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world"]

URL = "/api/v1/listing-health/snapshots"
OPERATOR = "operator@acme.test"
T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
RAW_KEYS = {"attributes", "issues", "offers", "changes", "content", "digest_basis"}
OFFERS = [
    {
        "marketplaceId": "A21TJRUUN4KGV",
        "offerType": "B2C",
        "price": {"amount": "499.00", "currencyCode": "INR"},
    }
]


@pytest.fixture
def health_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def account(world: GenWorld, slug: str = "acme") -> uuid.UUID:
    tenant = world.tenant(slug)
    row = world.conn.execute(
        "SELECT id FROM marketplace_accounts WHERE tenant_id = %s AND marketplace = 'amazon'"
        " AND status <> 'revoked'",
        (tenant,),
    ).fetchone()
    if row is not None:
        return uuid.UUID(str(row[0]))
    return f.marketplace_account(world.conn, tenant)


def snapshot(
    world: GenWorld, account_id: uuid.UUID, sku: str, *, ago_h: float = 1, slug: str = "acme",
    **columns: Any,
) -> uuid.UUID:  # fmt: skip
    values: dict[str, Any] = {
        "seller_sku": sku,
        "origin": "catalog_import",
        "statuses": ["BUYABLE", "DISCOVERABLE"],
        "content": Jsonb({"title": f"Shirt {sku}"}),
        "offers": Jsonb(OFFERS),
        "attributes": Jsonb({"secret_raw": [{"value": "never in the body"}]}),
        "fetched_at": T0 - timedelta(hours=ago_h),
        **columns,
    }
    return f.listing_snapshot(world.conn, world.tenant(slug), account_id, **values)


def headers(world: GenWorld, email: str = OPERATOR) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key")
    return out


async def get(
    api: httpx.AsyncClient, world: GenWorld, email: str = OPERATOR, **params: Any
) -> httpx.Response:
    return await api.get(URL, params=params, headers=headers(world, email))


@pytest.mark.endpoint("listing_health_snapshots_list", case="success")
@pytest.mark.parametrize("email", ["owner@acme.test", OPERATOR, "reviewer@acme.test"])
async def test_success_latest_row_per_sku(
    api: httpx.AsyncClient, gen_world: GenWorld, health_on: None, email: str
) -> None:
    acct = account(gen_world)
    snapshot(gen_world, acct, "S-1", ago_h=5, content=Jsonb({"title": "Old"}))
    newest = snapshot(gen_world, acct, "S-1", ago_h=1)
    other = snapshot(gen_world, acct, "S-2")
    response = await get(api, gen_world, email)
    assert response.status_code == 200, response.text
    body = response.json()
    data = [d for d in body["data"] if d["marketplace_account_id"] == str(acct)]
    assert [d["id"] for d in data] == [str(newest), str(other)]
    first = data[0]
    assert first["title"] == "Shirt S-1" and first["in_kuinn"] is False
    assert first["price"] == {"amount": "499.00", "currency": "INR"}
    assert first["origin"] == "catalog_import" and len(first["content_digest"]) == 64
    assert body["page"]["has_more"] is False


async def test_no_raw_marketplace_payload_in_the_body(
    api: httpx.AsyncClient, gen_world: GenWorld, health_on: None
) -> None:
    snapshot(gen_world, account(gen_world), "RAW-1")
    response = await get(api, gen_world)
    assert response.status_code == 200
    for row in response.json()["data"]:
        assert not RAW_KEYS & set(row)
    assert "never in the body" not in response.text and "secret_raw" not in response.text


def ids(response: httpx.Response) -> set[str]:
    return {d["id"] for d in response.json()["data"]}


async def test_filters(api: httpx.AsyncClient, gen_world: GenWorld, health_on: None) -> None:
    acct = account(gen_world)
    tenant = gen_world.tenant("acme")
    listing = f.listing(gen_world.conn, tenant, marketplace_account_id=acct)
    kuinn = snapshot(gen_world, acct, "K-1", listing_id=listing)
    plain = snapshot(gen_world, acct, "P-1")
    hidden = snapshot(gen_world, acct, "H-1", suppressed=True,
                      suppressed_signal="search_suppressed", statuses=["BUYABLE"])  # fmt: skip
    assert ids(await get(api, gen_world, in_kuinn="true")) >= {str(kuinn)}
    assert str(plain) not in ids(await get(api, gen_world, in_kuinn="true"))
    assert str(kuinn) not in ids(await get(api, gen_world, in_kuinn="false"))
    assert ids(await get(api, gen_world, suppressed="true")) == {str(hidden)}
    assert ids(await get(api, gen_world, marketplace_account_id=str(acct))) >= {
        str(kuinn),
        str(plain),
        str(hidden),
    }
    assert ids(await get(api, gen_world, marketplace_account_id=str(uuid.uuid4()))) == set()


async def test_suppressed_then_cleared_is_not_suppressed(
    api: httpx.AsyncClient, gen_world: GenWorld, health_on: None
) -> None:
    """Guard-must-fail: filter inside the latest-row query and the old suppressed row shows."""
    acct = account(gen_world)
    snapshot(gen_world, acct, "C-1", ago_h=5, suppressed=True,
             suppressed_signal="listing_suppressed", statuses=[])  # fmt: skip
    snapshot(gen_world, acct, "C-1", ago_h=1)
    response = await get(api, gen_world, suppressed="true")
    assert all(d["seller_sku"] != "C-1" for d in response.json()["data"])


async def test_keyset_pages_have_no_gap_or_repeat(
    api: httpx.AsyncClient, gen_world: GenWorld, health_on: None
) -> None:
    acct = account(gen_world)
    for i in range(5):
        snapshot(gen_world, acct, f"PG-{i}")
    seen: list[str] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 2, "marketplace_account_id": str(acct)}
        if cursor:
            params["cursor"] = cursor
        body = (await get(api, gen_world, **params)).json()
        seen += [d["seller_sku"] for d in body["data"]]
        cursor = body["page"]["next_cursor"]
        if not body["page"]["has_more"]:
            break
    assert seen == [f"PG-{i}" for i in range(5)]


@pytest.mark.endpoint("listing_health_snapshots_list", case="validation")
@pytest.mark.parametrize(
    "params",
    [{"cursor": "not-a-cursor!"}, {"suppressed": "maybe"}, {"in_kuinn": "2"},
     {"marketplace_account_id": "x"}, {"limit": 0}],
)  # fmt: skip
async def test_validation(
    api: httpx.AsyncClient, gen_world: GenWorld, health_on: None, params: dict[str, Any]
) -> None:
    response = await get(api, gen_world, **params)
    assert response.status_code == 422


async def test_a_time_cursor_from_another_list_is_refused(
    api: httpx.AsyncClient, gen_world: GenWorld, health_on: None
) -> None:
    from app.api.pagination import encode_cursor

    response = await get(api, gen_world, cursor=encode_cursor(T0, uuid.uuid4()))
    assert response.status_code == 422


@pytest.mark.endpoint("listing_health_snapshots_list", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    assert (await api.get(URL)).status_code == 401


@pytest.mark.endpoint("listing_health_snapshots_list", case="invalid_token", variant="expired")
@pytest.mark.endpoint(
    "listing_health_snapshots_list", case="invalid_token", variant="bad_signature"
)
@pytest.mark.endpoint("listing_health_snapshots_list", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    response = await api.get(URL, headers=bad_bearer(gen_world, variant))
    assert response.status_code == 401


@pytest.mark.endpoint("listing_health_snapshots_list", case="wrong_tenant")
async def test_wrong_tenant(api: httpx.AsyncClient, gen_world: GenWorld, health_on: None) -> None:
    acct = account(gen_world, "acme")
    mine = snapshot(gen_world, acct, "T-1")
    response = await get(api, gen_world, "operator@bharat.test")
    assert response.status_code == 200
    assert str(mine) not in {d["id"] for d in response.json()["data"]}
    filtered = await get(api, gen_world, "operator@bharat.test", marketplace_account_id=str(acct))
    assert filtered.json()["data"] == []


@pytest.mark.parametrize(
    "env",
    [{}, {"CATALOG_IMPORT_ENABLED": "on"}, {"LISTING_HEALTH_ENABLED": "off"}],
    ids=["both_off", "only_catalog_import", "health_off"],
)
async def test_501_unless_listing_health_is_on(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
) -> None:
    from app.core.config import get_settings

    for name in ("LISTING_HEALTH_ENABLED", "CATALOG_IMPORT_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    response = await get(api, gen_world)
    get_settings.cache_clear()
    assert response.status_code == 501
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
