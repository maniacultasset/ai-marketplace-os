"""V2 week 2 T15 [DB]: `GET /competitors/products/{id}` over HTTP, with its case matrix. The newest
stored research of the product itself (never one of its listing), with the product's price as it is
saved now placed among the prices, and every fact with its source and time."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from psycopg.types.json import Jsonb
from tests.support.research_example import five

from . import factories as f
from .competitors_support import (
    OPERATOR,
    amazon_account,
    amazon_listing,
    competitors_on,
    finished,
    read_headers,
    research_family,
    research_product,
    set_price,
)
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .products_support import bad_bearer

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["competitors_on", "gen_world"]
PRICES = ("499.00", "599.00", "649.00", "749.00", "899.00")


def url(product_id: uuid.UUID | str) -> str:
    return f"/api/v1/competitors/products/{product_id}"


def stored(world: GenWorld, product: uuid.UUID, slug: str = "acme", **columns: object) -> uuid.UUID:
    items = [f.comparable_item(f"B0COMP{i:04d}", price=p) for i, p in enumerate(PRICES)]
    values = {
        "items": Jsonb(items),
        "cannot_measure": ["reviews", "ratings", "price"],
        **columns,
    }
    return f.product_comparable(
        world.conn, world.tenant(slug), product, amazon_account(world, slug), **values
    )


@pytest.mark.endpoint("competitors_product_get", case="success")
@pytest.mark.parametrize("email", ["owner@acme.test", OPERATOR, "reviewer@acme.test"])
async def test_success(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None, email: str
) -> None:
    product = research_product(gen_world)
    set_id = stored(gen_world, product)
    response = await api.get(url(product), headers=read_headers(gen_world, email))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["product_id"] == str(product)
    assert body["cannot_measure"] == [] and body["last_refresh"] is None
    found = body["comparables"]
    assert found["id"] == str(set_id) and len(found["items"]) == 5
    assert found["price_position"] == {
        "min": {"amount": "499.00", "currency": "INR"},
        "median": {"amount": "649.00", "currency": "INR"},
        "max": {"amount": "899.00", "currency": "INR"},
        "own": "within",
        "own_price": {"amount": "699.00", "currency": "INR"},
        "own_source": {"source": "kuinn", "at": f.fact()["updated_at"]},
    }
    assert found["cannot_measure"] == ["reviews", "ratings"]
    for item in found["items"]:
        assert item["facts_source"] == {"source": "amazon_catalog", "at": found["fetched_at"]}
        assert item["price_source"] == {"source": "amazon_price", "at": found["fetched_at"]}
    assert "seller_id" not in response.text and "anchor_sku" not in response.text


async def test_no_set_then_the_newest_and_never_the_listings(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = research_product(gen_world)
    account = amazon_account(gen_world)
    listing = amazon_listing(gen_world, product_id=product, marketplace_account_id=account)
    f.comparable(gen_world.conn, gen_world.tenant("acme"), listing, account)
    response = await api.get(url(product), headers=read_headers(gen_world))
    assert response.json() == {
        "product_id": str(product),
        "comparables": None,
        "cannot_measure": [],
        "last_refresh": None,
    }
    now = datetime.now(UTC)
    stored(gen_world, product, fetched_at=now - timedelta(hours=2))
    newest = stored(gen_world, product, fetched_at=now)
    response = await api.get(url(product), headers=read_headers(gen_world))
    assert response.json()["comparables"]["id"] == str(newest)


async def test_a_size_shows_its_styles_research_and_the_one_price_of_the_sizes(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    style, (size, other) = research_family(gen_world, "FAMILY-1")
    stored(gen_world, style)
    response = await api.get(url(size), headers=read_headers(gen_world))
    assert response.status_code == 200, response.text
    assert response.json()["product_id"] == str(style)
    position = response.json()["comparables"]["price_position"]
    assert position["own_price"]["amount"] == "699.00"
    set_price(gen_world, other, "749.00")
    found = (await api.get(url(size), headers=read_headers(gen_world))).json()["comparables"]
    assert found["price_position"] is None and found["price_range"]["median"]["amount"] == "649.00"
    assert "price" in found["cannot_measure"]


async def test_a_priced_style_with_one_size_at_another_price_shows_only_the_range(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    style, (size, other) = research_family(gen_world, "FAMILY-2", selling_price=Decimal("699.00"))
    gen_world.conn.execute(
        "UPDATE products SET selling_price = NULL WHERE id = ANY(%s)", [[size, other]]
    )
    stored(gen_world, style)
    found = (await api.get(url(style), headers=read_headers(gen_world))).json()["comparables"]
    assert found["price_position"]["own_price"]["amount"] == "699.00"  # both take the style's
    set_price(gen_world, other, "949.00")
    found = (await api.get(url(style), headers=read_headers(gen_world))).json()["comparables"]
    assert found["price_position"] is None and found["price_range"]["median"]["amount"] == "649.00"
    assert "price" in found["cannot_measure"]


async def test_no_amazon_type_is_told_before_a_press(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = research_product(gen_world, category="other_clothing")
    response = await api.get(url(product), headers=read_headers(gen_world))
    assert response.status_code == 200 and response.json()["cannot_measure"] == ["product_type"]


async def test_a_failed_refresh_is_shown_beside_the_earlier_research(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = research_product(gen_world)
    stored(gen_world, product)
    job = finished(gen_world, product, "dead_letter", timedelta(minutes=5), owner="product_id")
    body = (await api.get(url(product), headers=read_headers(gen_world))).json()
    assert body["last_refresh"]["job_id"] == str(job)
    assert body["last_refresh"]["status"] == "dead_letter" and body["comparables"] is not None


@pytest.mark.endpoint("competitors_product_get", case="validation")
async def test_validation(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    assert (await api.get(url("not-a-uuid"), headers=read_headers(gen_world))).status_code == 422


@pytest.mark.endpoint("competitors_product_get", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    assert (await api.get(url(uuid.uuid4()))).status_code == 401


@pytest.mark.endpoint("competitors_product_get", case="invalid_token", variant="expired")
@pytest.mark.endpoint("competitors_product_get", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("competitors_product_get", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    response = await api.get(url(uuid.uuid4()), headers=bad_bearer(gen_world, variant))
    assert response.status_code == 401


@pytest.mark.endpoint("competitors_product_get", case="not_found")
async def test_not_found_and_deleted(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    deleted = research_product(gen_world)
    stored(gen_world, deleted)
    gen_world.conn.execute("UPDATE products SET deleted_at = now() WHERE id = %s", [deleted])
    for product in (uuid.uuid4(), deleted):
        response = await api.get(url(product), headers=read_headers(gen_world))
        assert response.status_code == 404
        assert response.json()["error"]["type"] == "NOT_FOUND"


@pytest.mark.endpoint("competitors_product_get", case="wrong_tenant")
async def test_wrong_tenant(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = research_product(gen_world)
    stored(gen_world, product)
    other = read_headers(gen_world, "operator@bharat.test")
    foreign = await api.get(url(product), headers=other)
    missing = await api.get(url(uuid.uuid4()), headers=other)
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]


# ---- the insights (V2 week 2 T22, T24, T30, T31, T32), worked out at the read ----


def told(**values: object) -> Jsonb:
    return Jsonb({key: f.fact(value=value) for key, value in values.items()})


async def test_the_insights_follow_the_product_and_its_text_as_they_are_now(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    conn, tenant = gen_world.conn, gen_world.tenant("acme")
    known = told(fit="Oversized", fabric_type="Cotton", gsm=240, color="Black")
    product = research_product(gen_world, gender="men", attributes=known)
    f.image(conn, tenant, product, slot="main")
    f.image(conn, tenant, product, slot="packaging_label")
    stored(gen_world, product, items=Jsonb(five()))

    async def insights() -> dict[str, Any]:
        response = await api.get(url(product), headers=read_headers(gen_world))
        assert response.status_code == 200, response.text
        found: dict[str, Any] = response.json()["comparables"]["insights"]
        return found

    first = await insights()
    assert first["text_note"] and "not_in_text" not in {g["result"] for g in first["gaps"]}
    states = {row["name"]: row["state"] for row in first["facts"]}
    assert (states["fit"], states["fabric"]) == ("no_text", "no_text")
    assert "Yours has 1 in Kuinn." in first["brief"]["photo_advice"]["text"]
    assert first["advice"][0]["kind"] == "price"
    assert first["brief"]["special"][0]["value"] == "240 GSM"
    saved = f.fact()["updated_at"]
    assert first["brief"]["special"][0]["source"] == {"source": "kuinn", "at": saved}

    listing = amazon_listing(gen_world, product_id=product, category="tshirts")
    text = {"title": "Oversized tee for men", "bullets": ["Soft"], "description": "Plain tee."}
    version = f.version(conn, tenant, listing, content_json={"content": text})
    conn.execute("UPDATE listings SET current_version_id = %s WHERE id = %s", (version, listing))
    second = await insights()
    assert second["text_note"] is None
    states = {row["name"]: row["state"] for row in second["facts"]}
    assert (states["fit"], states["fabric"]) == ("in_text", "not_in_text")


async def test_a_style_counts_the_photos_of_its_poorest_colour_and_reads_its_sizes(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    conn, tenant = gen_world.conn, gen_world.tenant("acme")
    style, sizes = research_family(gen_world, "FAMILY-2")
    for size in sizes:
        conn.execute("UPDATE products SET attributes = %s WHERE id = %s", (told(gsm=240), size))
    f.image(conn, tenant, style, slot="main")
    stored(gen_world, style, items=Jsonb(five()))
    response = await api.get(url(style), headers=read_headers(gen_world))
    assert response.status_code == 200, response.text
    found = response.json()["comparables"]["insights"]
    assert "240 GSM" in {s["value"] for s in found["brief"]["special"]}
    # one main photo of the style, and its one colour has none of its own
    assert "Yours has 1 in Kuinn." in found["brief"]["photo_advice"]["text"]
