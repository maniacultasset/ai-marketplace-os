"""V2 week 2 T15 [DB]: research about a product with no listing, end to end: the press over HTTP, the
real job wrapper with the real Amazon client over the in-process fake, and the answer over HTTP.

One research is one search and one price call, both GETs. A second press never adds a call: while
the job is live it is the same job, and after it the seller waits. A press on a size and one on its
style are one job. A lost worker leaves a state the seller can retry after 15 minutes."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.services.market_data import competitors
from app.workers import market_readers

from . import factories as f
from .competitors_support import (
    OPERATOR,
    amazon_account,
    amazon_listing,
    competitors_on,
    read_headers,
    refreshes,
    research_family,
    research_product,
)
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .health_support import seed_capabilities
from .review_support import run_job
from .test_competitor_refresh import PRICING, SEARCH, calls, control, raw_item, use

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["competitors_on", "gen_world"]

QUERY = ["men oversized cotton t-shirts", "men black t-shirts"]
PRICES = ("499.00", "599.00", "649.00", "749.00", "899.00")
FACTS = {
    "fit": f.fact(value="oversized"),
    "fabric_type": f.fact(value="cotton"),
    "color": f.fact(value="black"),
}


@pytest.fixture(autouse=True)
def _reset_factory() -> Iterator[None]:
    yield
    market_readers.set_market_reader_factory(None)


async def fake(ptype: str = "SHIRT", *, found: bool = True) -> Any:
    """A fake that answers the product's own query with five priced products of its type."""
    from tests.support.fake_marketplace import build_fake

    app = build_fake()
    asins = [f"B0COMP{i:04d}" for i in range(len(PRICES))]
    items = [
        raw_item(a, i + 1, ptype=ptype, title=f"Men Oversized Cotton T-Shirt {i}")
        for i, a in enumerate(asins)
    ]
    await control(
        app,
        spapi_catalog_keywords={q: items if found else [] for q in QUERY},
        spapi_pricing={a: {"amount": p} for a, p in zip(asins, PRICES, strict=True)},
    )
    use(app)
    return app


def product_of(world: GenWorld, **columns: Any) -> uuid.UUID:
    seed_capabilities(world.conn)
    amazon_account(world)
    return research_product(
        world, **{"gender": "men", "brand_name": "Acme", "attributes": FACTS, **columns}
    )


def amazon_type_of(world: GenWorld) -> str:
    found = world.scalar(
        "SELECT product_type FROM category_templates WHERE marketplace = 'amazon'"
        " AND category = 'tshirts' AND is_current"
    )
    return str(found)


async def press(api: httpx.AsyncClient, world: GenWorld, product: uuid.UUID) -> httpx.Response:
    return await api.post(
        f"/api/v1/competitors/products/{product}/refresh", headers=world.headers(OPERATOR)
    )


async def read(api: httpx.AsyncClient, world: GenWorld, product: uuid.UUID) -> dict[str, Any]:
    response = await api.get(f"/api/v1/competitors/products/{product}", headers=read_headers(world))
    assert response.status_code == 200, response.text
    return response.json()  # type: ignore[no-any-return]


def state(world: GenWorld, job: str) -> tuple[Any, ...]:
    row = world.conn.execute(
        "SELECT status, error_code FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert row is not None
    return tuple(row)


async def test_a_product_with_no_listing_gets_five_priced_products_and_its_place(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = product_of(gen_world)
    app = await fake(amazon_type_of(gen_world))
    first = await press(api, gen_world, product)
    assert first.status_code == 202, first.text
    job = first.json()["job_id"]
    # a second press while it is live: the same job
    assert (await press(api, gen_world, product)).json()["job_id"] == job
    await run_job(uuid.UUID(job))
    assert state(gen_world, job) == ("succeeded", None)

    made = await calls(app)
    assert {c["method"] for c in made} == {"GET"}
    assert sorted(c["path"] for c in made) == [SEARCH, PRICING]

    body = await read(api, gen_world, product)
    assert body["last_refresh"]["status"] == "succeeded" and body["cannot_measure"] == []
    found = body["comparables"]
    assert found["query"] == QUERY and len(found["items"]) == 5 and found["pricing"] == "ok"
    position = found["price_position"]
    assert [position[k]["amount"] for k in ("min", "median", "max")] == [
        "499.00",
        "649.00",
        "899.00",
    ]
    assert position["own"] == "within" and position["own_price"]["amount"] == "699.00"
    assert position["own_source"]["source"] == "kuinn"
    row = gen_world.conn.execute(
        "SELECT listing_id, anchor_asin, own, own_price ->> 'source' FROM comparables"
        " WHERE product_id = %s",
        [product],
    ).fetchall()
    assert row == [(None, None, None, "kuinn")]

    # a press after it, and the job delivered again: no second round of calls, no second row
    again = await press(api, gen_world, product)
    assert again.status_code == 429 and int(again.headers["Retry-After"]) > 5 * 3600
    await run_job(uuid.UUID(job))
    assert await calls(app) == made
    assert gen_world.count("comparables", "product_id = %s", [product]) == 1
    assert gen_world.count("listings", "product_id = %s", [product]) == 0


async def test_nothing_found_is_a_clear_answer_for_one_call(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = product_of(gen_world)
    app = await fake(found=False)
    job = (await press(api, gen_world, product)).json()["job_id"]
    await run_job(uuid.UUID(job))
    assert state(gen_world, job) == ("succeeded", None)
    assert [(c["method"], c["path"]) for c in await calls(app)] == [("GET", SEARCH)]
    body = await read(api, gen_world, product)
    found = body["comparables"]
    assert found["items"] == [] and found["query"] == QUERY and found["partial"] is False
    assert found["price_position"] is None and found["price_range"] is None
    assert body["cannot_measure"] == [] and "product_type" not in found["cannot_measure"]


async def test_a_press_on_a_size_researches_the_style(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    seed_capabilities(gen_world.conn)
    amazon_account(gen_world)
    style, (size, _) = research_family(gen_world, "FAMILY-1", gender="men", attributes=FACTS)
    app = await fake(amazon_type_of(gen_world))
    job = (await press(api, gen_world, size)).json()["job_id"]
    assert (await press(api, gen_world, style)).json()["job_id"] == job
    await run_job(uuid.UUID(job))
    assert state(gen_world, job) == ("succeeded", None)
    before = await calls(app)
    assert (await press(api, gen_world, style)).status_code == 429
    assert await calls(app) == before
    for product in (size, style):
        body = await read(api, gen_world, product)
        assert body["product_id"] == str(style)
        assert body["comparables"]["price_position"]["own_price"]["amount"] == "699.00"


async def test_a_style_is_placed_by_the_price_its_sizes_sell_at(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    """The style says 699, every size 949: 949 is what sells, and it is above the highest."""
    seed_capabilities(gen_world.conn)
    amazon_account(gen_world)
    style, _ = research_family(
        gen_world,
        "FAMILY-2",
        prices=("949.00", "949.00"),
        gender="men",
        attributes=FACTS,
        selling_price=Decimal("699.00"),
    )
    await fake(amazon_type_of(gen_world))
    job = (await press(api, gen_world, style)).json()["job_id"]
    await run_job(uuid.UUID(job))
    assert state(gen_world, job) == ("succeeded", None)
    position = (await read(api, gen_world, style))["comparables"]["price_position"]
    assert (position["own"], position["own_price"]["amount"]) == ("above", "949.00")
    kept = gen_world.scalar(
        "SELECT own_price ->> 'amount' FROM comparables WHERE product_id = %s", [style]
    )
    assert kept == "949.00"


async def test_the_products_own_item_on_amazon_is_never_another_seller(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    product = product_of(gen_world)
    listing = amazon_listing(gen_world, product_id=product)
    f.listing_item(
        gen_world.conn, gen_world.tenant("acme"), listing, product, external_id="B0COMP0002"
    )
    await fake(amazon_type_of(gen_world))
    job = (await press(api, gen_world, product)).json()["job_id"]
    await run_job(uuid.UUID(job))
    found = (await read(api, gen_world, product))["comparables"]
    assert [i["asin"] for i in found["items"]] == [f"B0COMP000{i}" for i in (0, 1, 3, 4)]


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ("UPDATE products SET deleted_at = now() WHERE id = %s", "NOT_FOUND"),
        ("UPDATE products SET category = 'other_clothing' WHERE id = %s", "CATEGORY_NOT_MAPPED"),
    ],
)
async def test_a_product_that_changed_after_the_press_costs_no_call(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None, change: str, code: str
) -> None:
    product = product_of(gen_world)
    app = await fake()
    job = (await press(api, gen_world, product)).json()["job_id"]
    gen_world.conn.execute(change, [product])
    await run_job(uuid.UUID(job))
    assert state(gen_world, job) == ("failed", code)
    assert await calls(app) == []


async def test_a_lost_worker_leaves_a_state_the_seller_can_retry(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    competitors_on: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker died on the last attempt: the reaper ends the job, the answer says so, a press
    inside 15 minutes says how long to wait and one after it starts a new job."""
    from app.workers.periodic import reap_once

    product = product_of(gen_world)
    job = (await press(api, gen_world, product)).json()["job_id"]
    gen_world.conn.execute(
        "UPDATE job_runs SET status = 'running', attempt = max_attempts, started_at = now() -"
        " interval '1 hour', lease_expires_at = now() - interval '1 minute' WHERE id = %s",
        [job],
    )
    await reap_once()
    assert state(gen_world, job)[0] == "dead_letter"
    body = await read(api, gen_world, product)
    assert body["comparables"] is None and body["last_refresh"]["status"] == "dead_letter"
    wait = await press(api, gen_world, product)
    assert wait.status_code == 429 and 0 < int(wait.headers["Retry-After"]) <= 901
    # 15 minutes later (an ended job's row never changes, so the wait is what moves)
    monkeypatch.setattr(competitors, "COMPETITOR_REFRESH_FAIL_COOLDOWN_S", 0)
    retry = await press(api, gen_world, product)
    assert retry.status_code == 202 and retry.json()["job_id"] != job
    assert len(refreshes(gen_world, product)) == 2
