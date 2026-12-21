"""W4-P3 PROFIT-11 (v2-6 T34, tier A) [DB]: `POST /profit/calculate` over HTTP, with its case matrix.

Tier A answers `fee_source` `none` with `fees_not_set` and every fee and fee-dependent amount
null (never 0), for a listing and for a marketplace and category, even when a fee table is stored
for the pair. A pair outside the current templates is 422; both forms or neither is 422; a missing
or another tenant's listing is 404 with the same bytes. Every member role may call it; it writes
nothing; it is 501 unless `PROFIT_ENABLED` is on for the caller's tenant (alone, Q46)."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .products_support import bad_bearer, statements
from .profit_support import (
    CALC_URL,
    INPUTS,
    MONEY,
    ROLES,
    current_pairs,
    fee_table_count,
    profit_on,
    read_headers,
    set_switch,
    stored_table,
)

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world", "profit_on"]


def _listing(world: GenWorld, slug: str = "acme", **columns: Any) -> uuid.UUID:
    return f.listing(world.conn, world.tenant(slug), **columns)


def _assert_unknown(body: dict[str, Any]) -> None:
    assert body["fee_source"] == "none"
    assert body["warnings"][0] == "fees_not_set"
    for name in MONEY:
        assert body[name] is None, name  # unknown is null, never 0


@pytest.mark.endpoint("profit_calculate", case="success")
@pytest.mark.parametrize("email", ROLES)
async def test_success_a_listing_reads_fees_not_set(
    api: httpx.AsyncClient, gen_world: GenWorld, profit_on: None, email: str
) -> None:
    listing_id = _listing(gen_world)
    before = fee_table_count(gen_world)
    response = await api.post(
        CALC_URL,
        json={**INPUTS, "listing_id": str(listing_id)},
        headers=read_headers(gen_world, email),
    )
    assert response.status_code == 200, response.text
    body = response.json()
    _assert_unknown(body)
    assert body["warnings"] == ["fees_not_set"] and body["reasons"] == []
    assert fee_table_count(gen_world) == before


async def test_a_known_pair_reads_fees_not_set_even_with_a_stored_table(
    api: httpx.AsyncClient, gen_world: GenWorld, profit_on: None
) -> None:
    marketplace, category = current_pairs(gen_world)[0]
    stored_table(gen_world, "acme", marketplace, category, version=3)
    response = await api.post(
        CALC_URL,
        json={**INPUTS, "marketplace": marketplace, "category": category},
        headers=read_headers(gen_world),
    )
    assert response.status_code == 200, response.text
    _assert_unknown(response.json())  # tier A: no fee source, whatever is stored


async def test_price_above_mrp_warns(
    api: httpx.AsyncClient, gen_world: GenWorld, profit_on: None
) -> None:
    listing_id = _listing(gen_world)
    response = await api.post(
        CALC_URL,
        json={**INPUTS, "listing_id": str(listing_id), "mrp_paise": INPUTS["price_paise"] - 1},
        headers=read_headers(gen_world),
    )
    body = response.json()
    _assert_unknown(body)
    assert body["warnings"] == ["fees_not_set", "price_above_mrp"]


async def test_the_check_writes_nothing(gen_world: GenWorld, profit_on: None) -> None:
    from datetime import UTC, datetime

    from app.repositories.uow import tenant_uow
    from app.services.market_data.profit_check import profit_view

    listing_id = _listing(gen_world)
    marketplace, category = current_pairs(gen_world)[0]
    principal = gen_world.principal("operator@acme.test")
    for inputs in (
        {**INPUTS, "listing_id": listing_id},
        {**INPUTS, "marketplace": marketplace, "category": category},
    ):
        async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
            with statements() as seen:
                _assert_unknown(await profit_view(uow, inputs, datetime.now(UTC)))
        writes = [s for s in seen if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))]
        assert writes == []


@pytest.mark.endpoint("profit_calculate", case="validation")
@pytest.mark.parametrize(
    "change",
    [
        {"price_paise": 499.5},  # a float is refused (Q1)
        {"price_paise": "49950"},
        {"price_paise": 0},
        {"cost_paise": -1},
        {"gst_bps": 10_001},
        {"marketplace": "amazon", "category": "kurta"},  # both forms
        {"listing_id": None},  # neither form
        {"marketplace": "amazon"},  # marketplace without category
        {"listing_id": "not-a-uuid"},
    ],
)
async def test_validation(
    api: httpx.AsyncClient, gen_world: GenWorld, profit_on: None, change: dict[str, Any]
) -> None:
    body = {**INPUTS, "listing_id": str(_listing(gen_world)), **change}
    body = {k: v for k, v in body.items() if v is not None}
    response = await api.post(CALC_URL, json=body, headers=read_headers(gen_world))
    assert response.status_code == 422, response.text
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"


@pytest.mark.parametrize(
    ("marketplace", "category"),
    [("amazon", "no_such_category"), ("nykaa", "tshirts")],
)
async def test_an_unknown_pair_is_422(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    profit_on: None,
    marketplace: str,
    category: str,
) -> None:
    assert (marketplace, category) not in current_pairs(gen_world)
    response = await api.post(
        CALC_URL,
        json={**INPUTS, "marketplace": marketplace, "category": category},
        headers=read_headers(gen_world),
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"


@pytest.mark.endpoint("profit_calculate", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await api.post(CALC_URL, json={**INPUTS, "listing_id": str(uuid.uuid4())})
    assert response.status_code == 401


@pytest.mark.endpoint("profit_calculate", case="invalid_token", variant="expired")
@pytest.mark.endpoint("profit_calculate", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("profit_calculate", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    response = await api.post(
        CALC_URL,
        json={**INPUTS, "listing_id": str(uuid.uuid4())},
        headers=bad_bearer(gen_world, variant),
    )
    assert response.status_code == 401


@pytest.mark.endpoint("profit_calculate", case="not_found")
async def test_not_found(api: httpx.AsyncClient, gen_world: GenWorld, profit_on: None) -> None:
    response = await api.post(
        CALC_URL,
        json={**INPUTS, "listing_id": str(uuid.uuid4())},
        headers=read_headers(gen_world),
    )
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


@pytest.mark.endpoint("profit_calculate", case="wrong_tenant")
async def test_wrong_tenant(api: httpx.AsyncClient, gen_world: GenWorld, profit_on: None) -> None:
    listing_id = _listing(gen_world, "acme")
    other = read_headers(gen_world, "operator@bharat.test")
    foreign = await api.post(
        CALC_URL, json={**INPUTS, "listing_id": str(listing_id)}, headers=other
    )
    missing = await api.post(
        CALC_URL, json={**INPUTS, "listing_id": str(uuid.uuid4())}, headers=other
    )
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]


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
    listing_id = _listing(gen_world)
    response = await api.post(
        CALC_URL, json={**INPUTS, "listing_id": str(listing_id)}, headers=read_headers(gen_world)
    )
    get_settings.cache_clear()
    assert response.status_code == 501
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
