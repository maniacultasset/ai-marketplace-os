"""W4-P3 PROFIT-09 (v2-6 T35) [DB]: `GET /profit/fee-tables` over HTTP, with its case matrix.

Tier A: one entry per pair of the current templates (Q49), every one `not_set`, version 0, no
rules, with `id = fee_table_id(...)` and `etag = uuid5(id, "0")`. A table seeded straight into
`fee_tables` (no route writes one until PROFIT-B5) reads `seller`. Every member role reads it,
another tenant's tables never show, the list writes nothing, and it is 501 unless
`PROFIT_ENABLED` is on for the caller's tenant (alone, Q46)."""

from __future__ import annotations

import uuid

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .products_support import bad_bearer
from .profit_support import (
    LIST_URL,
    ROLES,
    RULES,
    current_pairs,
    fee_table_count,
    profit_on,
    read_headers,
    set_switch,
    stored_table,
)

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world", "profit_on"]


@pytest.mark.endpoint("profit_fee_tables_list", case="success")
@pytest.mark.parametrize("email", ROLES)
async def test_success_every_pair_not_set_with_an_etag(
    api: httpx.AsyncClient, gen_world: GenWorld, profit_on: None, email: str
) -> None:
    from app.services.market_data.fee_tables import fee_table_id

    before = fee_table_count(gen_world)
    response = await api.get(LIST_URL, headers=read_headers(gen_world, email))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    pairs = current_pairs(gen_world)
    assert pairs, "the demo seed has current templates"
    assert [(e["marketplace"], e["category"]) for e in data] == pairs
    tenant = gen_world.tenant("acme")
    for entry in data:
        table = fee_table_id(tenant, entry["marketplace"], entry["category"])
        assert entry == {
            "id": str(table),
            "marketplace": entry["marketplace"],
            "category": entry["category"],
            "source": "not_set",
            "version": 0,
            "etag": str(uuid.uuid5(table, "0")),
            "rules": None,
        }
    assert fee_table_count(gen_world) == before  # zero writes


async def test_a_stored_table_reads_seller(
    api: httpx.AsyncClient, gen_world: GenWorld, profit_on: None
) -> None:
    marketplace, category = current_pairs(gen_world)[0]
    table = stored_table(gen_world, "acme", marketplace, category, version=2)
    response = await api.get(LIST_URL, headers=read_headers(gen_world))
    found = {e["id"]: e for e in response.json()["data"]}
    entry = found[str(table)]
    assert entry["source"] == "seller" and entry["version"] == 2
    assert entry["etag"] == str(uuid.uuid5(table, "2"))
    assert entry["rules"] == RULES
    assert sum(e["source"] == "seller" for e in found.values()) == 1


async def test_a_stored_table_without_a_current_template_stays(
    api: httpx.AsyncClient, gen_world: GenWorld, profit_on: None
) -> None:
    table = stored_table(gen_world, "acme", "nykaa", "no_template_here")
    response = await api.get(LIST_URL, headers=read_headers(gen_world))
    assert str(table) in {e["id"] for e in response.json()["data"]}


@pytest.mark.endpoint("profit_fee_tables_list", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    assert (await api.get(LIST_URL)).status_code == 401


@pytest.mark.endpoint("profit_fee_tables_list", case="invalid_token", variant="expired")
@pytest.mark.endpoint("profit_fee_tables_list", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("profit_fee_tables_list", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    response = await api.get(LIST_URL, headers=bad_bearer(gen_world, variant))
    assert response.status_code == 401


@pytest.mark.endpoint("profit_fee_tables_list", case="wrong_tenant")
async def test_wrong_tenant(api: httpx.AsyncClient, gen_world: GenWorld, profit_on: None) -> None:
    marketplace, category = current_pairs(gen_world)[0]
    acme = stored_table(gen_world, "acme", marketplace, category)
    response = await api.get(LIST_URL, headers=read_headers(gen_world, "operator@bharat.test"))
    assert response.status_code == 200
    data = response.json()["data"]
    assert str(acme) not in {e["id"] for e in data}
    assert all(e["source"] == "not_set" and e["rules"] is None for e in data)


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"PROFIT_ENABLED": "off"},
        {"PROFIT_ENABLED": "pilot"},
        {"LISTING_HEALTH_ENABLED": "on"},
    ],
    ids=["unset", "off", "pilot_empty", "health_on_alone"],
)
async def test_switch_closed_is_501(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
) -> None:
    from app.core.config import get_settings

    set_switch(monkeypatch, env)
    response = await api.get(LIST_URL, headers=read_headers(gen_world))
    get_settings.cache_clear()
    assert response.status_code == 501
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"


async def test_pilot_follows_the_tenant(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    pilot = str(gen_world.tenant("acme"))
    set_switch(monkeypatch, {"PROFIT_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": pilot})
    listed = await api.get(LIST_URL, headers=read_headers(gen_world))
    other = await api.get(LIST_URL, headers=read_headers(gen_world, "operator@bharat.test"))
    get_settings.cache_clear()
    assert listed.status_code == 200 and other.status_code == 501
