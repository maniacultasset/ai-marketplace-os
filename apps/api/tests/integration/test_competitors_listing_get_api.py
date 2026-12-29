"""W3CA-29 (v2-6 T32) [DB]: `GET /competitors/listings/{id}` over HTTP, with its case matrix.

The newest stored set of the listing (seeded straight into `comparables`; the refresh's own
writes are `test_competitor_refresh.py`), its price position recomputed from `own` and `items`;
`comparables: null` before the first refresh; a Flipkart listing reads `marketplace_unsupported`.
Every member role reads it. 501 unless `COMPETITORS_ENABLED` and `LISTING_HEALTH_ENABLED` are both
on for the caller's tenant."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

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
    live,
    read_headers,
)
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .products_support import bad_bearer

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["competitors_on", "gen_world"]


def url(listing_id: uuid.UUID | str) -> str:
    return f"/api/v1/competitors/listings/{listing_id}"


def stored(world: GenWorld, slug: str = "acme", **columns: object) -> tuple[uuid.UUID, uuid.UUID]:
    account = amazon_account(world, slug)
    listing_id = amazon_listing(world, slug, marketplace_account_id=account)
    set_id = f.comparable(world.conn, world.tenant(slug), listing_id, account, **columns)
    return listing_id, set_id


@pytest.mark.endpoint("competitors_listing_get", case="success")
@pytest.mark.parametrize("email", ["owner@acme.test", OPERATOR, "reviewer@acme.test"])
async def test_success(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None, email: str
) -> None:
    listing_id, set_id = stored(
        gen_world,
        own=Jsonb(f.comparable_item("B0OWNASIN1", price="450.00")),
        items=Jsonb(
            [
                f.comparable_item("B0COMP0001", price="399.00"),
                f.comparable_item("B0COMP0002", price="499.00"),
            ]
        ),
    )
    response = await api.get(url(listing_id), headers=read_headers(gen_world, email))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["listing_id"] == str(listing_id)
    found = body["comparables"]
    assert found["id"] == str(set_id)
    assert [i["asin"] for i in found["items"]] == ["B0COMP0001", "B0COMP0002"]
    assert found["price_position"] == {
        "min": {"amount": "399.00", "currency": "INR"},
        "median": {"amount": "399.00", "currency": "INR"},
        "max": {"amount": "499.00", "currency": "INR"},
        "own": "within",
        "own_price": {"amount": "450.00", "currency": "INR"},
        "own_source": None,  # a set from before the source was kept: never a guess
    }
    assert found["price_range"] == {k: found["price_position"][k] for k in ("min", "median", "max")}
    read = found["fetched_at"]
    for item in found["items"]:
        assert item["facts_source"] == {"source": "amazon_catalog", "at": read}
        assert item["price_source"] == {"source": "amazon_price", "at": read}
    assert found["own"]["facts_source"] == {"source": "amazon_catalog", "at": read}
    assert found["own"]["price_source"] is None
    assert "reviews" in found["cannot_measure"] and "ratings" in found["cannot_measure"]
    # no seller id, offer id or SKU ever leaves the reader
    text = response.text
    assert "seller_id" not in text and "anchor_sku" not in text


async def test_the_kept_source_of_the_own_price_is_shown(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id, _ = stored(
        gen_world,
        own=Jsonb(f.comparable_item("B0OWNASIN1", price="450.00")),
        own_price=Jsonb(
            {
                "amount": "450.00",
                "currency": "INR",
                "source": "amazon_listing",
                "at": "2026-12-18T10:00:00+00:00",
            }
        ),
        items=Jsonb([f.comparable_item(f"B0COMP000{i}", price="399.00") for i in range(2)]),
    )
    response = await api.get(url(listing_id), headers=read_headers(gen_world))
    assert response.status_code == 200, response.text
    found = response.json()["comparables"]
    offer = {"source": "amazon_listing", "at": "2026-12-18T10:00:00Z"}
    assert found["own"]["price_source"] == offer
    assert found["price_position"]["own_source"] == offer


async def test_the_products_price_is_placed_while_the_item_has_no_asin(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    tenant = gen_world.tenant("acme")
    account = amazon_account(gen_world)
    product = f.product(gen_world.conn, tenant, sku="SKU-OWN", selling_price=Decimal("699.00"))
    listing_id = amazon_listing(gen_world, product_id=product, marketplace_account_id=account)
    f.listing_item(gen_world.conn, tenant, listing_id, product)
    f.comparable(
        gen_world.conn,
        tenant,
        listing_id,
        account,
        anchor_sku="SKU-OWN",
        anchor_asin=None,
        own=None,
        items=Jsonb(
            [
                f.comparable_item(f"B0COMP{i:04d}", price=price)
                for i, price in enumerate(("499.00", "599.00", "649.00", "749.00", "899.00"))
            ]
        ),
        cannot_measure=["reviews", "ratings", "price"],
    )
    response = await api.get(url(listing_id), headers=read_headers(gen_world))
    assert response.status_code == 200, response.text
    found = response.json()["comparables"]
    assert found["price_position"] == {
        "min": {"amount": "499.00", "currency": "INR"},
        "median": {"amount": "649.00", "currency": "INR"},
        "max": {"amount": "899.00", "currency": "INR"},
        "own": "within",
        "own_price": {"amount": "699.00", "currency": "INR"},
        "own_source": {"source": "kuinn", "at": f.fact()["updated_at"]},
    }
    assert found["cannot_measure"] == ["reviews", "ratings"]
    assert found["own"] is None and found["anchor_asin"] is None


async def test_no_set_then_the_newest(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    account = amazon_account(gen_world)
    listing_id = amazon_listing(gen_world, marketplace_account_id=account)
    response = await api.get(url(listing_id), headers=read_headers(gen_world))
    assert response.status_code == 200
    assert response.json() == {
        "listing_id": str(listing_id),
        "comparables": None,
        "cannot_measure": [],
        "last_refresh": None,
    }
    tenant = gen_world.tenant("acme")
    now = datetime.now(UTC)
    f.comparable(gen_world.conn, tenant, listing_id, account, fetched_at=now - timedelta(hours=2))
    newest = f.comparable(gen_world.conn, tenant, listing_id, account, fetched_at=now)
    response = await api.get(url(listing_id), headers=read_headers(gen_world))
    assert response.json()["comparables"]["id"] == str(newest)


async def test_role_missing_has_no_position(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id, _ = stored(
        gen_world,
        pricing="role_missing",
        cannot_measure=["reviews", "ratings", "pricing_role_missing"],
    )
    response = await api.get(url(listing_id), headers=read_headers(gen_world))
    found = response.json()["comparables"]
    assert found["pricing"] == "role_missing" and found["price_position"] is None


async def test_a_flipkart_listing_reads_unsupported(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id = amazon_listing(gen_world, marketplace="flipkart")
    response = await api.get(url(listing_id), headers=read_headers(gen_world))
    assert response.status_code == 200
    assert response.json() == {
        "listing_id": str(listing_id),
        "comparables": None,
        "cannot_measure": ["marketplace_unsupported"],
        "last_refresh": None,
    }


@pytest.mark.endpoint("competitors_listing_get", case="validation")
async def test_validation(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    assert (await api.get(url("not-a-uuid"), headers=read_headers(gen_world))).status_code == 422


@pytest.mark.endpoint("competitors_listing_get", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    assert (await api.get(url(uuid.uuid4()))).status_code == 401


@pytest.mark.endpoint("competitors_listing_get", case="invalid_token", variant="expired")
@pytest.mark.endpoint("competitors_listing_get", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("competitors_listing_get", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    response = await api.get(url(uuid.uuid4()), headers=bad_bearer(gen_world, variant))
    assert response.status_code == 401


@pytest.mark.endpoint("competitors_listing_get", case="not_found")
async def test_not_found(api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None) -> None:
    response = await api.get(url(uuid.uuid4()), headers=read_headers(gen_world))
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


@pytest.mark.endpoint("competitors_listing_get", case="wrong_tenant")
async def test_wrong_tenant(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id, _ = stored(gen_world)
    other = read_headers(gen_world, "operator@bharat.test")
    foreign = await api.get(url(listing_id), headers=other)
    missing = await api.get(url(uuid.uuid4()), headers=other)
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]


@pytest.mark.parametrize(
    "env", [{}, {"LISTING_HEALTH_ENABLED": "on"}, {"COMPETITORS_ENABLED": "on"}]
)
async def test_switch_off_is_501(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
) -> None:
    from app.core.config import get_settings

    for name in ("LISTING_HEALTH_ENABLED", "COMPETITORS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    listing_id, _ = stored(gen_world)
    response = await api.get(url(listing_id), headers=read_headers(gen_world))
    get_settings.cache_clear()
    assert response.status_code == 501
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"


# ---- the last refresh ----


@pytest.mark.parametrize(
    ("status", "stopped"),
    [
        ("succeeded", None),
        ("succeeded", "no_item"),
        ("succeeded", "switch_off"),
        ("failed", None),
        ("cancelled", None),
    ],
)
async def test_the_last_refresh_says_how_it_ended(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    competitors_on: None,
    status: str,
    stopped: str | None,
) -> None:
    listing_id, set_id = stored(gen_world)
    finished(gen_world, listing_id, "succeeded", timedelta(hours=9))
    job = finished(gen_world, listing_id, status, timedelta(minutes=5), stopped=stopped)
    out = (await api.get(url(listing_id), headers=read_headers(gen_world))).json()
    assert out["comparables"]["id"] == str(set_id)  # the earlier set stays
    last = out["last_refresh"]
    assert (last["job_id"], last["status"], last["stopped"]) == (str(job), status, stopped)
    assert last["finished_at"] is not None


async def test_the_last_refresh_is_null_before_one_and_this_listings_only(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id, _ = stored(gen_world)
    live(gen_world)  # another listing's
    out = (await api.get(url(listing_id), headers=read_headers(gen_world))).json()
    assert out["last_refresh"] is None
    job = live(gen_world, listing_id=listing_id)
    out = (await api.get(url(listing_id), headers=read_headers(gen_world))).json()
    assert (out["last_refresh"]["job_id"], out["last_refresh"]["status"]) == (str(job), "queued")
    assert out["last_refresh"]["finished_at"] is None


async def test_a_listing_has_the_insights_of_its_own_text(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id, _ = stored(gen_world, items=Jsonb(five()))
    conn, tenant = gen_world.conn, gen_world.tenant("acme")
    conn.execute(
        "UPDATE products SET attributes = %s WHERE id = (SELECT product_id FROM listings"
        " WHERE id = %s)",
        (Jsonb({"fabric_type": f.fact(value="Cotton")}), listing_id),
    )
    text = {"title": "Oversized tee", "bullets": ["Soft"], "description": "A tee of cotton."}
    version = f.version(conn, tenant, listing_id, content_json={"content": text})
    conn.execute("UPDATE listings SET current_version_id = %s WHERE id = %s", (version, listing_id))
    response = await api.get(url(listing_id), headers=read_headers(gen_world))
    assert response.status_code == 200, response.text
    found = response.json()["comparables"]["insights"]
    assert found["text_note"] is None and found["usual_images"]["count"] == 6
    states = {row["name"]: row["state"] for row in found["facts"]}
    assert (states["fabric"], states["fit"]) == ("in_text", "not_told")
    assert {line["kind"] for line in found["advice"]} >= {"price", "facts", "photos", "stand_out"}
