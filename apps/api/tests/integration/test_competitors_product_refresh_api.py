"""V2 week 2 T15 [DB]: `POST /competitors/products/{id}/refresh` over HTTP, with its case matrix.

A product needs no listing. The job is the listing's (`bulk_import` about a `competitor_refresh`,
under the platform-wide `market_read` lock) with the product as its entity; a size is its style.
The waits, the cap and the live job are the listing's own (`_admit`), so one of each is proved here
and the rest in `test_competitors_listing_refresh_api.py`. Before any job: no category and no
Amazon type are 422 at `category`, and no Amazon account to read is 409 with its next step."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest

from . import factories as f
from .competitors_support import (
    OPERATOR,
    amazon_account,
    amazon_listing,
    competitors_on,
    finished,
    live,
    refreshes,
    research_family,
    research_product,
)
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .products_support import bad_bearer

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["competitors_on", "gen_world"]


def url(product_id: uuid.UUID | str) -> str:
    return f"/api/v1/competitors/products/{product_id}/refresh"


async def post(
    api: httpx.AsyncClient,
    world: GenWorld,
    product_id: uuid.UUID | str,
    *,
    email: str = OPERATOR,
    key: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await api.post(url(product_id), headers=headers or world.headers(email, key))


def ready(world: GenWorld, slug: str = "acme", **columns: Any) -> uuid.UUID:
    amazon_account(world, slug)
    return research_product(world, slug, **columns)


# ---- the case matrix ----


@pytest.mark.endpoint("competitors_product_refresh", case="success")
@pytest.mark.parametrize("email", ["owner@acme.test", OPERATOR])
async def test_success(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None, email: str
) -> None:
    account = amazon_account(gen_world)
    product = ready(gen_world)
    response = await post(api, gen_world, product, email=email)
    assert response.status_code == 202, response.text
    out = response.json()
    assert out["status"] == "queued" and out["poll_url"] == f"/api/v1/jobs/{out['job_id']}"
    [job] = refreshes(gen_world, product)
    assert str(job["id"]) == out["job_id"] and job["listing_id"] is None
    assert {k: v for k, v in job["payload"].items() if k != "v"} == {
        "op": "competitor_refresh",
        "product_id": str(product),
        "marketplace_account_id": str(account),
    }
    assert job["created_by"] == gen_world.user(email)
    lock = gen_world.scalar(
        "SELECT q.lock FROM job_runs j JOIN procrastinate_jobs q"
        " ON q.id = j.queue_job_id::bigint WHERE j.id = %s",
        [out["job_id"]],
    )
    assert lock == "market_read"
    audit = gen_world.count(
        "audit_log",
        "action = 'competitor_refresh.requested' AND entity_type = 'product' AND entity_id = %s",
        [product],
    )
    assert audit == 1


@pytest.mark.endpoint("competitors_product_refresh", case="validation")
async def test_validation(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    assert (await post(api, gen_world, "not-a-uuid")).status_code == 422
    missing_key = gen_world.headers(OPERATOR)
    missing_key.pop("Idempotency-Key")
    assert (await api.post(url(uuid.uuid4()), headers=missing_key)).status_code == 422


async def test_a_category_with_no_amazon_type_is_422_at_the_category(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = ready(gen_world, category="other_clothing")
    response = await post(api, gen_world, product)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["type"] == "CATEGORY_NOT_MAPPED"
    assert "category" in str(error["details"]) and "more exact category" in response.text
    assert refreshes(gen_world, product) == []


@pytest.mark.endpoint("competitors_product_refresh", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await api.post(url(uuid.uuid4()), headers={"Idempotency-Key": str(uuid.uuid4())})
    assert response.status_code == 401


@pytest.mark.endpoint("competitors_product_refresh", case="invalid_token", variant="expired")
@pytest.mark.endpoint("competitors_product_refresh", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("competitors_product_refresh", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    headers = {**bad_bearer(gen_world, variant), "Idempotency-Key": str(uuid.uuid4())}
    assert (await post(api, gen_world, uuid.uuid4(), headers=headers)).status_code == 401


@pytest.mark.endpoint("competitors_product_refresh", case="wrong_role")
async def test_wrong_role(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = ready(gen_world)
    response = await post(api, gen_world, product, email="reviewer@acme.test")
    assert response.status_code == 403
    assert response.json()["error"]["type"] == "PERMISSION_DENIED"
    assert refreshes(gen_world, product) == []


@pytest.mark.endpoint("competitors_product_refresh", case="not_found")
async def test_not_found_and_deleted(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    deleted = ready(gen_world)
    gen_world.conn.execute("UPDATE products SET deleted_at = now() WHERE id = %s", [deleted])
    for product in (uuid.uuid4(), deleted):
        response = await post(api, gen_world, product)
        assert response.status_code == 404
        assert response.json()["error"]["type"] == "NOT_FOUND"
    assert refreshes(gen_world, deleted) == []


@pytest.mark.endpoint("competitors_product_refresh", case="wrong_tenant")
async def test_wrong_tenant(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = ready(gen_world)
    amazon_account(gen_world, "bharat")
    foreign = await post(api, gen_world, product, email="operator@bharat.test")
    missing = await post(api, gen_world, uuid.uuid4(), email="operator@bharat.test")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]
    assert refreshes(gen_world, product) == []


@pytest.mark.endpoint("competitors_product_refresh", case="conflict")
async def test_conflicts(api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None) -> None:
    product = ready(gen_world)
    key = str(uuid.uuid4())
    first = await post(api, gen_world, product, key=key)
    assert first.status_code == 202
    again = await post(api, gen_world, product, key=key)
    assert again.status_code == 202 and again.json() == first.json()
    other = await post(api, gen_world, ready(gen_world), key=key)
    assert other.status_code == 409
    assert other.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"


@pytest.mark.parametrize(
    ("status", "cause", "words"),
    [
        ("revoked", "not_connected", "Connect Amazon first"),
        ("needs_reconnect", "reconnect", "Connect Amazon again"),
    ],
)
async def test_no_amazon_account_to_read_is_409_with_the_next_step(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    competitors_on: None,
    status: str,
    cause: str,
    words: str,
) -> None:
    product = research_product(gen_world)
    if status == "revoked":
        gone = {"token_enc": None, "kms_key_version": None, "revoked_at": "now"}
        f.marketplace_account(gen_world.conn, gen_world.tenant("acme"), status="revoked", **gone)
    else:
        amazon_account(gen_world, status=status)
    response = await post(api, gen_world, product)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["type"] == "AUTH_EXPIRED" and words in error["message"]
    assert error["details"][0]["loc"] == ["marketplace_account", cause]
    assert refreshes(gen_world, product) == []


async def test_switch_off_is_501_with_no_job(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    monkeypatch.setenv("COMPETITORS_ENABLED", "off")
    get_settings.cache_clear()
    product = ready(gen_world)
    response = await post(api, gen_world, product)
    get_settings.cache_clear()
    assert response.status_code == 501
    assert refreshes(gen_world, product) == []


# ---- one job, the waits and the cap ----


async def test_two_requests_at_once_make_one_job(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = ready(gen_world)
    a, b = await asyncio.gather(post(api, gen_world, product), post(api, gen_world, product))
    assert a.status_code == b.status_code == 202
    assert a.json()["job_id"] == b.json()["job_id"]
    assert len(refreshes(gen_world, product)) == 1


async def test_a_size_and_its_style_make_one_job(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    """Guard-must-fail: lock and queue the size itself and the second press is a second job."""
    amazon_account(gen_world)
    style, (size, _) = research_family(gen_world, "FAMILY-1")
    first = await post(api, gen_world, size)
    second = await post(api, gen_world, style)
    assert first.status_code == second.status_code == 202, first.text + second.text
    assert first.json()["job_id"] == second.json()["job_id"]
    assert len(refreshes(gen_world, style)) == 1 and refreshes(gen_world, size) == []


@pytest.mark.parametrize(
    ("status", "minutes", "want"),
    [
        ("succeeded", 60, 429),
        ("succeeded", 361, 202),
        ("failed", 10, 429),
        ("failed", 16, 202),
        ("dead_letter", 10, 429),
        ("dead_letter", 16, 202),
    ],
)
async def test_the_waits_are_those_of_a_listing(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    competitors_on: None,
    status: str,
    minutes: int,
    want: int,
) -> None:
    product = ready(gen_world)
    finished(gen_world, product, status, timedelta(minutes=minutes), owner="product_id")
    response = await post(api, gen_world, product)
    assert response.status_code == want, response.text
    if want == 429:
        assert response.json()["error"]["type"] == "RATE_LIMITED"
        assert int(response.headers["Retry-After"]) >= 1


async def test_products_and_listings_share_the_cap(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    for _ in range(3):
        live(gen_world)
    product = ready(gen_world)
    assert (await post(api, gen_world, product)).status_code == 429
    assert refreshes(gen_world, product) == []


async def test_the_products_listing_has_its_own_wait(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = ready(gen_world)
    listing = amazon_listing(gen_world, product_id=product)
    finished(gen_world, listing, "succeeded", timedelta(hours=1))
    assert (await post(api, gen_world, product)).status_code == 202
