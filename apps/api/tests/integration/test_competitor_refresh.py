"""v2-6 W3CA-26 (PLAN AC7) [DB]: the competitor refresh through the real job wrapper, as app_rw,
with the real `AmazonAdapter` and `SpApiClient` over the in-process fake marketplace
(`set_market_reader_factory`), so every read is a real HTTP GET the fake records.

A full refresh stores one set of 10 comparables with `pricing: ok`; a pricing 403 stores
`role_missing`; a catalog 403 stores `marketplace_access_pending` on attempt 1; a 429 storm on pricing ends `partial`; the switch off reads nothing; a catalog
404 stores `cannot_measure: product_type` and reads nothing more; a catalog that always 500s
ends after the policy's attempts with no row; a replay never writes a second row; the listing
keeps at most 10 sets; each tenant's job writes only its own row. No call is anything but a GET,
no row holds a fake seller id, no AI call is made and the listing row is never touched."""

from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.api.v1.schemas.competitors import ComparableSetOut
from app.repositories.jobs import EnqueueSpec
from app.repositories.uow import tenant_uow
from app.workers import market_readers
from app.workers.errors import RetryLater
from app.workers.policy import lock_for
from mkos_schemas.enums import JobKind
from psycopg.types.json import Jsonb
from tests.adapters.amazon_support import amazon_adapter
from tests.support.fake_marketplace import build_fake, catalog_attributes, catalog_images

from . import factories as f
from .conftest import LOCAL_HOSTS
from .family_support import family
from .health_support import seed_capabilities
from .jobs_support import JobWorld, jobs_db
from .review_support import run_job

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

MARKET = "A21TJRUUN4KGV"
ANCHOR = "B0ANCHOR01"
NODE = "1968255031"
CATALOG_ITEM = "/catalog/2022-04-01/items/"
SEARCH = "/catalog/2022-04-01/items"
PRICING = "/products/pricing/v0/competitivePrice"


def raw_item(
    asin: str,
    rank: int,
    *,
    brand: str = "Other",
    ptype: str = "SHIRT",
    title: str | None = None,
) -> dict[str, Any]:
    name = title or f"Linen shirt {asin}"
    return {
        "asin": asin,
        "summaries": [{"marketplaceId": MARKET, "itemName": name, "brand": brand}],
        "productTypes": [{"marketplaceId": MARKET, "productType": ptype}],
        "classifications": [
            {
                "marketplaceId": MARKET,
                "classifications": [{"displayName": "Shirts", "classificationId": NODE}],
            }
        ],
        "salesRanks": [
            {
                "marketplaceId": MARKET,
                "classificationRanks": [
                    {"classificationId": NODE, "title": "Shirts", "rank": rank}
                ],
            }
        ],
    }


def comps(n: int = 12) -> list[str]:
    return [f"B0COMP{i:04d}" for i in range(n)]


async def control(app: Any, **body: Any) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        assert (await client.post("/__control", json=body)).status_code == 200


async def calls(app: Any) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as client:
        found = (await client.get("/__calls")).json()
    return [c for c in found if c["path"].startswith(("/catalog", "/products"))]


async def scripted(*, anchor: bool = True, pricing: bool = True) -> Any:
    """A fake with the anchor item, 12 linen shirts by rank and a price for each."""
    app = build_fake()
    body: dict[str, Any] = {
        "spapi_catalog_keywords": {"linen": [raw_item(a, i + 1) for i, a in enumerate(comps())]}
    }
    if anchor:
        item = raw_item(ANCHOR, 3, brand="Acme")
        del item["asin"]
        body["spapi_catalog_item"] = {ANCHOR: item}
    if pricing:
        body["spapi_pricing"] = {a: {"amount": "499.00"} for a in [ANCHOR, *comps()]}
    await control(app, **body)
    return app


def use(app: Any) -> None:
    async def factory(tenant_id: uuid.UUID, account_id: uuid.UUID) -> Any:
        return amazon_adapter(app)

    market_readers.set_market_reader_factory(factory)


@pytest.fixture(autouse=True)
def _reset_factory() -> Iterator[None]:
    yield
    market_readers.set_market_reader_factory(None)


@pytest.fixture
def competitors_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    monkeypatch.setenv("COMPETITORS_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def world(
    jw: JobWorld,
    slug: str = "acme",
    terms: tuple[str, ...] = ("linen", "shirt"),
    title: str = "Linen shirt for men",
    **product_columns: Any,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A tenant with an Amazon account and one listing whose standalone item has `ANCHOR`."""
    seed_capabilities(jw.conn)
    tenant = jw.tenant(slug)
    account = f.marketplace_account(jw.conn, tenant)
    product = f.product(
        jw.conn, tenant, brand_name="Acme", selling_price=Decimal("450.00"), **product_columns
    )
    listing = f.listing(jw.conn, tenant, product, marketplace_account_id=account)
    f.listing_item(jw.conn, tenant, listing, product, external_id=ANCHOR)
    version = f.version(
        jw.conn,
        tenant,
        listing,
        content_json={
            "content": {"title": title},
            "keywords": {"search_terms": list(terms)},
        },
    )
    jw.conn.execute("UPDATE listings SET current_version_id = %s WHERE id = %s", [version, listing])
    return tenant, account, listing


async def enqueue(
    tenant: uuid.UUID, account: uuid.UUID, listing: uuid.UUID, *, own_lock: bool = True
) -> uuid.UUID:
    """`own_lock=False` leaves the lock to the repository (`lock_for` at enqueue)."""
    async with tenant_uow(tenant) as uow:
        made = await uow.job_runs.enqueue(
            EnqueueSpec(
                kind=JobKind.BULK_IMPORT,
                entity_type="competitor_refresh",
                entity_id=listing,
                created_by=None,
                payload={
                    "op": "competitor_refresh",
                    "listing_id": str(listing),
                    "marketplace_account_id": str(account),
                },
                lock=(
                    lock_for(JobKind.BULK_IMPORT, "competitor_refresh", tenant)
                    if own_lock
                    else None
                ),
            )
        )
    return made.job.id


def job_row(jw: JobWorld, job: uuid.UUID) -> dict[str, Any]:
    row = jw.conn.execute(
        "SELECT status, error_code, result_json, attempt FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert row is not None
    return dict(zip(("status", "error_code", "result", "attempt"), row, strict=True))


def sets(jw: JobWorld, listing: uuid.UUID) -> list[dict[str, Any]]:
    cols = (
        "id",
        "tenant_id",
        "job_run_id",
        "anchor_sku",
        "anchor_asin",
        "query",
        "own",
        "own_price",
        "items",
        "pricing",
        "cannot_measure",
        "partial",
        "fetched_at",
    )
    found = jw.conn.execute(
        f"SELECT {', '.join(cols)} FROM comparables WHERE listing_id = %s"  # noqa: S608 - fixed
        " ORDER BY fetched_at DESC, id DESC",
        [listing],
    ).fetchall()
    return [dict(zip(cols, r, strict=True)) for r in found]


def listing_state(jw: JobWorld, listing: uuid.UUID) -> Any:
    return jw.conn.execute(
        "SELECT status, updated_at, current_version_id, external_id FROM listings WHERE id = %s",
        [listing],
    ).fetchone()


def as_out(row: dict[str, Any]) -> ComparableSetOut:
    keys = ("id", "fetched_at", "anchor_asin", "query", "own", "items", "pricing", "partial")
    return ComparableSetOut.model_validate(
        {**{k: row[k] for k in keys}, "cannot_measure": list(row["cannot_measure"])}
    )


async def _attempt(job: uuid.UUID) -> None:
    with contextlib.suppress(RetryLater):
        await run_job(job)


async def test_full_refresh_stores_10_items_ok_with_gets_only(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    tenant, account, listing = world(jobs_db)
    app = await scripted()
    use(app)
    before = listing_state(jobs_db, listing)
    runs_before = jobs_db.conn.execute(
        "SELECT count(*) FROM agent_runs WHERE tenant_id = %s", [tenant]
    ).fetchone()
    job = await enqueue(tenant, account, listing)
    await run_job(job)
    found = job_row(jobs_db, job)
    assert found["status"] == "succeeded", found
    stored = sets(jobs_db, listing)
    assert len(stored) == 1
    row = stored[0]
    assert found["result"] == {
        "op": "competitor_refresh",
        "comparables_id": str(row["id"]),
        "items": 10,
        "pricing": "ok",
        "partial": False,
    }
    assert row["job_run_id"] == job and row["anchor_asin"] == ANCHOR
    assert [i["asin"] for i in row["items"]] == comps(10)
    assert row["own"]["asin"] == ANCHOR
    assert row["own"]["price"] == {"amount": "450.00", "currency": "INR"}
    assert row["items"][0]["price"] == {"amount": "499.00", "currency": "INR"}
    assert row["query"] == ["linen", "shirt"] and row["pricing"] == "ok"
    assert list(row["cannot_measure"]) == ["reviews", "ratings"]
    out = as_out(row)
    assert len(out.items) == 10
    made = await calls(app)
    assert {c["method"] for c in made} == {"GET"}
    assert sum(c["path"].startswith(CATALOG_ITEM) for c in made) == 1
    assert sum(c["path"] == SEARCH for c in made) == 1  # 10 survive: no second search
    assert sum(c["path"] == PRICING for c in made) == 1  # own + 10 in one call
    leaked = jobs_db.conn.execute(
        "SELECT count(*) FROM comparables c WHERE c::text LIKE '%%FAKE%%SELLER%%'"
    ).fetchone()
    assert leaked == (0,)
    runs_after = jobs_db.conn.execute(
        "SELECT count(*) FROM agent_runs WHERE tenant_id = %s", [tenant]
    ).fetchone()
    assert runs_after == runs_before
    assert listing_state(jobs_db, listing) == before


async def test_the_own_price_keeps_where_it_came_from(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    """T14: the live offer of the newest read with the time of that read, else the price saved on
    the product with the time it was saved."""
    tenant, account, listing = world(jobs_db)
    use(await scripted())
    await run_job(await enqueue(tenant, account, listing))
    (saved,) = sets(jobs_db, listing)
    assert saved["own_price"] == {
        "amount": "450.00",
        "currency": "INR",
        "source": "kuinn",
        "at": "2026-10-05T00:00:00+00:00",  # `factories.fact`: when the price was saved
    }
    sku = jobs_db.conn.execute(
        "SELECT seller_sku FROM listing_items WHERE listing_id = %s", [listing]
    ).fetchone()
    assert sku is not None
    offer = {
        "marketplaceId": MARKET,
        "offerType": "B2C",
        "price": {"amount": "431.00", "currencyCode": "INR"},
    }
    f.listing_snapshot(
        jobs_db.conn,
        tenant,
        account,
        seller_sku=sku[0],
        offers=Jsonb([offer]),
        fetched_at="2026-12-07T10:00:00+05:30",
    )
    await run_job(await enqueue(tenant, account, listing))
    newest = sets(jobs_db, listing)[0]
    assert newest["own"]["price"] == {"amount": "431.00", "currency": "INR"}
    assert newest["own_price"] == {
        "amount": "431.00",
        "currency": "INR",
        "source": "amazon_listing",
        "at": "2026-12-07T04:30:00+00:00",
    }
    assert "own_price" not in newest["own"] and "price_source" not in newest["own"]


async def test_pricing_403_stores_role_missing(jobs_db: JobWorld, competitors_on: None) -> None:
    tenant, account, listing = world(jobs_db)
    app = await scripted()
    await control(app, spapi_market_fail={"pricing_competitive_get": "403"})
    use(app)
    job = await enqueue(tenant, account, listing)
    await run_job(job)
    assert job_row(jobs_db, job)["status"] == "succeeded"
    (row,) = sets(jobs_db, listing)
    assert row["pricing"] == "role_missing" and row["partial"] is False
    assert "pricing_role_missing" in row["cannot_measure"]
    assert len(row["items"]) == 10 and all("price" not in i for i in row["items"])
    assert as_out(row).price_position is None


@pytest.mark.parametrize("mode", ["403", "client_error", "oversize"])
async def test_a_refused_search_with_facts_still_gives_products_and_prices(
    jobs_db: JobWorld, competitors_on: None, mode: str
) -> None:
    tenant, account, listing = world(jobs_db)
    app = await scripted()
    await control(app, spapi_market_fail={"catalog_facts_search": mode})
    use(app)
    job = await enqueue(tenant, account, listing)
    await run_job(job)
    found = job_row(jobs_db, job)
    assert (found["status"], found["attempt"]) == ("succeeded", 1), found
    (row,) = sets(jobs_db, listing)
    assert [i["asin"] for i in row["items"]] == comps(10) and row["pricing"] == "ok"
    assert row["items"][0]["price"] == {"amount": "499.00", "currency": "INR"}
    assert all(i.get("attributes", []) == [] for i in row["items"])
    assert list(row["cannot_measure"]) == ["reviews", "ratings"]


async def test_a_catalog_403_stores_access_pending_on_the_first_attempt(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    """W3 post-review fix 3: the account has not granted the catalog role. The anchor read's 403
    (after the one forced token refresh of the session) is stored as
    `marketplace_access_pending` on attempt 1: no retry, so no second forced refresh."""
    tenant, account, listing = world(jobs_db)
    app = await scripted()
    await control(app, spapi_market_fail={"catalog_item_get": "403"})
    use(app)
    job = await enqueue(tenant, account, listing)
    await run_job(job)
    found = job_row(jobs_db, job)
    assert (found["status"], found["attempt"]) == ("succeeded", 1), found
    (row,) = sets(jobs_db, listing)
    assert "marketplace_access_pending" in row["cannot_measure"]
    made = await calls(app)
    assert {c["method"] for c in made} == {"GET"}
    assert sum(c["path"] == CATALOG_ITEM + ANCHOR for c in made) == 2  # 403, refresh, 403


async def test_a_429_storm_on_pricing_ends_partial(jobs_db: JobWorld, competitors_on: None) -> None:
    tenant, account, listing = world(jobs_db)
    app = await scripted()
    await control(app, spapi_market_fail={"pricing_competitive_get": "429"})
    use(app)
    job = await enqueue(tenant, account, listing)
    await run_job(job)
    assert job_row(jobs_db, job)["status"] == "succeeded"
    (row,) = sets(jobs_db, listing)
    assert row["pricing"] == "partial" and row["partial"] is True
    assert len(row["items"]) == 10
    assert "too_few_prices" in row["cannot_measure"]


async def test_switch_off_reads_nothing(jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    monkeypatch.setenv("COMPETITORS_ENABLED", "off")
    get_settings.cache_clear()
    tenant, account, listing = world(jobs_db)
    app = await scripted()
    use(app)
    job = await enqueue(tenant, account, listing)
    await run_job(job)
    get_settings.cache_clear()
    found = job_row(jobs_db, job)
    assert found["status"] == "succeeded" and found["result"]["stopped"] == "switch_off"
    assert await calls(app) == [] and sets(jobs_db, listing) == []


async def test_a_gone_anchor_stores_product_type_and_reads_nothing_more(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    tenant, account, listing = world(jobs_db)
    app = await scripted(anchor=False)  # the fake answers 404 NotFound
    use(app)
    job = await enqueue(tenant, account, listing)
    await run_job(job)
    found = job_row(jobs_db, job)
    assert found["status"] == "succeeded" and found["attempt"] == 1, found
    (row,) = sets(jobs_db, listing)
    assert row["items"] == [] and row["own"] is None and row["anchor_asin"] == ANCHOR
    assert list(row["cannot_measure"]) == ["reviews", "ratings", "product_type"]
    made = await calls(app)
    assert [c["path"] for c in made] == [CATALOG_ITEM + ANCHOR]


async def test_a_catalog_that_always_fails_ends_with_no_row(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    tenant, account, listing = world(jobs_db)
    app = await scripted()
    await control(app, spapi_market_fail={"catalog_item_get": "500"})
    use(app)
    job = await enqueue(tenant, account, listing)
    for _ in range(3):
        await _attempt(job)
    found = job_row(jobs_db, job)
    assert (found["status"], found["error_code"]) == ("dead_letter", "RETRY_EXHAUSTED"), found
    report = jobs_db.conn.execute(
        "SELECT error_report_json::text FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert report is not None and "MARKETPLACE_UNAVAILABLE" in report[0]
    assert sets(jobs_db, listing) == []
    made = await calls(app)
    assert {c["path"] for c in made} == {CATALOG_ITEM + ANCHOR}  # never searched or priced


async def test_a_replay_never_writes_a_second_row(
    jobs_db: JobWorld, competitors_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier attempt committed its row (its outcome lost): the unique `job_run_id` makes
    the replay read that row back. Guard-must-fail: without the IntegrityError branch the job
    fails instead of succeeding."""
    from app.repositories.market import ComparableRepository
    from app.workers import market_data
    from app.workers.registry import JobContext

    tenant, account, listing = world(jobs_db)
    app = await scripted()
    use(app)
    job = await enqueue(tenant, account, listing)
    await run_job(job)
    (first,) = sets(jobs_db, listing)
    payload = {
        "op": "competitor_refresh",
        "listing_id": str(listing),
        "marketplace_account_id": str(account),
    }
    ctx = JobContext(job, tenant, JobKind.BULK_IMPORT, "req", payload, attempt=1)
    # the early check finds the stored row: no read at all
    reads = len(await calls(app))
    out = await market_data.run_competitor_refresh(ctx)
    assert (out.result or {})["comparables_id"] == str(first["id"])
    assert len(await calls(app)) == reads
    # the early check misses it (a race): the insert hits the unique key and reads it back
    real = ComparableRepository.for_job
    seen = {"n": 0}

    async def miss_once(self: Any, job_run_id: uuid.UUID) -> Any:
        seen["n"] += 1
        return None if seen["n"] == 1 else await real(self, job_run_id)

    monkeypatch.setattr(ComparableRepository, "for_job", miss_once)
    out = await market_data.run_competitor_refresh(ctx)
    assert out.status == "succeeded" and (out.result or {})["comparables_id"] == str(first["id"])
    assert len(sets(jobs_db, listing)) == 1


async def test_the_listing_keeps_at_most_10_sets(jobs_db: JobWorld, competitors_on: None) -> None:
    tenant, account, listing = world(jobs_db)
    for _ in range(10):
        f.comparable(jobs_db.conn, tenant, listing, account)
    use(await scripted())
    job = await enqueue(tenant, account, listing)
    await run_job(job)
    stored = sets(jobs_db, listing)
    assert len(stored) == 10 and stored[0]["job_run_id"] == job


async def test_each_tenants_job_writes_only_its_own_row(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    acme = world(jobs_db, "acme")
    bharat = world(jobs_db, "bharat")
    use(await scripted())
    for tenant, account, listing in (acme, bharat):
        await run_job(await enqueue(tenant, account, listing))
    for tenant, _, listing in (acme, bharat):
        (row,) = sets(jobs_db, listing)
        assert row["tenant_id"] == tenant


async def test_another_tenants_listing_is_refused_with_no_read(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    acme = world(jobs_db, "acme")
    _, _, other_listing = world(jobs_db, "bharat")
    app = await scripted()
    use(app)
    tenant, account, _ = acme
    job = await enqueue(tenant, account, other_listing)
    await run_job(job)
    found = job_row(jobs_db, job)
    assert found["status"] == "failed" and found["error_code"] == "NOT_FOUND", found
    assert await calls(app) == [] and sets(jobs_db, other_listing) == []


async def test_every_tenants_refresh_is_queued_under_the_one_market_read_lock(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    """The lock comes from the repository's own `lock_for` at enqueue, not the caller."""
    acme = world(jobs_db, "acme")
    bharat = world(jobs_db, "bharat")
    locks = []
    for tenant, account, listing in (acme, bharat):
        job = await enqueue(tenant, account, listing, own_lock=False)
        found = jobs_db.conn.execute(
            "SELECT q.lock FROM procrastinate_jobs q JOIN job_runs j"
            " ON q.id = j.queue_job_id::bigint WHERE j.id = %s",
            [job],
        ).fetchone()
        assert found is not None
        locks.append(found[0])
    assert locks == ["market_read", "market_read"]


async def test_a_child_anchor_takes_its_own_products_price(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    seed_capabilities(jobs_db.conn)
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(jobs_db.conn, tenant)
    style, children = family(jobs_db.conn, tenant, "FAM1", sizes=("s",), colours=("navy",))
    (child,) = children.values()
    jobs_db.conn.execute(
        "UPDATE products SET selling_price = 399.00,"
        " provenance = provenance || jsonb_build_object('selling_price', %s::jsonb)"
        " WHERE id = %s",
        [json.dumps(f.fact(value="399.00")), child],
    )
    listing = f.listing(jobs_db.conn, tenant, style, marketplace_account_id=account)
    f.listing_item(jobs_db.conn, tenant, listing, style, item_role="parent")
    f.listing_item(jobs_db.conn, tenant, listing, child, item_role="child", external_id=ANCHOR)
    version = f.version(
        jobs_db.conn,
        tenant,
        listing,
        content_json={"content": {"title": "Linen shirt"}, "keywords": {"search_terms": ["linen"]}},
    )
    jobs_db.conn.execute(
        "UPDATE listings SET current_version_id = %s WHERE id = %s", [version, listing]
    )
    use(await scripted())
    job = await enqueue(tenant, account, listing)
    await run_job(job)
    assert job_row(jobs_db, job)["status"] == "succeeded"
    (row,) = sets(jobs_db, listing)
    assert row["own"]["asin"] == ANCHOR
    assert row["own"]["price"] == {"amount": "399.00", "currency": "INR"}
    assert len(row["items"]) == 10 and list(row["cannot_measure"]) == ["reviews", "ratings"]


@pytest.mark.parametrize(
    ("keywords", "own", "query"),
    [
        ("on", ("women linen shirt",), ["women linen shirt"]),
        ("on", (), ["jeans"]),
        ("off", (), ["Linen", "shirt", "for"]),
        ("pilot", (), ["Linen", "shirt", "for"]),
    ],
)
async def test_a_stored_keyword_set_drives_the_search_only_without_own_terms_and_while_on(
    jobs_db: JobWorld,
    competitors_on: None,
    monkeypatch: pytest.MonkeyPatch,
    keywords: str,
    own: tuple[str, ...],
    query: list[str],
) -> None:
    """The listing's own search terms come first, so turning keywords on changes no search they
    can make. Without any, the set is used, and turning keywords off rolls that back although the
    set stays stored: the first words of the title are searched. `pilot` is on for the other brand only, so for this one it is off.
    """
    from app.core.config import get_settings

    monkeypatch.setenv("KEYWORDS_ENABLED", keywords)
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", str(jobs_db.tenant("bharat")))
    get_settings.cache_clear()
    tenant, account, listing = world(jobs_db, terms=own)
    version = listing_state(jobs_db, listing)[2]
    primary = {"kind": "primary", "terms": [{"term": "jeans", "relevance": "high"}]}
    f.listing_keyword_set(jobs_db.conn, tenant, listing, version, clusters=Jsonb([primary]))
    use(await scripted())
    job = await enqueue(tenant, account, listing)
    await run_job(job)
    assert job_row(jobs_db, job)["status"] == "succeeded"
    (row,) = sets(jobs_db, listing)
    assert list(row["query"]) == query


async def test_a_listing_without_search_terms_is_searched_by_the_product_facts(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    """V2 week 2 T11: the title says none of the facts, so the query can only come from them."""
    app = await scripted()
    use(app)
    tenant, account, listing = world(
        jobs_db,
        terms=(),
        title="Everyday tee",
        category="tshirts",
        gender="men",
        attributes={
            "fit": f.fact(value="Oversized"),
            "fabric_type": f.fact(value="Cotton"),
            "color": f.fact(value="Black"),
        },
    )
    await run_job(await enqueue(tenant, account, listing))
    (row,) = sets(jobs_db, listing)
    assert row["query"] == ["men oversized cotton t-shirts", "men black t-shirts"]


async def test_the_products_facts_choose_the_similar_products(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    """V2 week 2 T12: the product's facts, read from its row, put the most similar product first,
    leave out the other gender and keep one of two sizes. At most the 4 reads of any refresh."""
    found = {
        "B0WOMEN001": (1, "Women's Oversized Cotton Shirt"),
        "B0PLAIN001": (2, "Men's Shirt"),
        "B0SIZE0001": (30, "Men's Oversized Cotton Shirt (M)"),
        "B0SIZE0002": (31, "Men's Oversized Cotton Shirt (L)"),
    }
    app = await scripted()
    await control(
        app,
        spapi_catalog_keywords={"linen": [raw_item(a, r, title=t) for a, (r, t) in found.items()]},
        spapi_pricing={a: {"amount": "499.00"} for a in found},
    )
    use(app)
    tenant, account, listing = world(
        jobs_db,
        category="tshirts",
        gender="men",
        attributes={
            "fit": f.fact(value="Oversized"),
            "fabric_type": f.fact(value="100% Cotton"),
        },
    )
    await run_job(await enqueue(tenant, account, listing))
    (row,) = sets(jobs_db, listing)
    assert [i["asin"] for i in row["items"]] == ["B0SIZE0001", "B0PLAIN001"]
    assert all(i["price"] == {"amount": "499.00", "currency": "INR"} for i in row["items"])
    seen = await calls(app)
    assert [c["method"] for c in seen] == ["GET"] * 4
    as_out(row)


async def test_the_attributes_choose_the_similar_products_and_are_stored(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    """V2 week 2 T20, T27: no title says a fact. The attributes and the images of the one search
    put the cotton and oversized shirt first, leave the women's one out, and are stored."""
    says: dict[str, dict[str, Any]] = {
        "B0WOMEN001": {"department": "Women", "fabric_type": "Cotton", "fit_type": "Oversized"},
        "B0SLIM0001": {"department": "Men", "fabric_type": "Polyester", "fit_type": "Slim"},
        "B0OURS0001": {"department": "Men", "fabric_type": "100% Cotton", "fit_type": "Oversized"},
    }
    rows = [
        raw_item(asin, rank, title=f"Everyday Shirt No {rank}")
        | {"attributes": catalog_attributes(**facts), "images": catalog_images(5 + rank)}
        for rank, (asin, facts) in enumerate(says.items(), 1)
    ]
    app = await scripted()
    await control(
        app,
        spapi_catalog_keywords={"linen": rows},
        spapi_pricing={a: {"amount": "499.00"} for a in says},
    )
    use(app)
    tenant, account, listing = world(
        jobs_db,
        category="tshirts",
        gender="men",
        attributes={"fit": f.fact(value="Oversized"), "fabric_type": f.fact(value="100% Cotton")},
    )
    await run_job(await enqueue(tenant, account, listing))
    (row,) = sets(jobs_db, listing)
    assert [i["asin"] for i in row["items"]] == ["B0OURS0001", "B0SLIM0001"]
    assert {a["name"]: a["value"] for a in row["items"][0]["attributes"]} == {
        "gender": "men",
        "fit": "Oversized",
        "fabric": "100% Cotton",
        "image_count": "8",
    }
    assert "http" not in str(row["items"])  # no picture of another seller
    seen = await calls(app)
    assert [c["method"] for c in seen] == ["GET"] * 4  # as many as before
    as_out(row)


async def test_a_product_keeps_the_price_any_of_its_sizes_has(
    jobs_db: JobWorld, competitors_on: None
) -> None:
    """V2 week 2 T12: the best placed size of each shirt has no price. The size that has one takes
    the row, with its own ASIN, title and price, from the one price read there is."""
    rows = [
        raw_item(f"B0SHIRT{k}0{s}", 10 * k + s + 1, title=f"Linen Shirt {name} ({size})")
        for k, name in enumerate(("Blue", "Red", "Green"))
        for s, size in enumerate(("S", "M", "L", "XL"))
    ]
    app = await scripted(pricing=False)
    await control(
        app,
        spapi_catalog_keywords={"linen": rows},
        spapi_pricing={
            "B0SHIRT002": {"amount": "799"},
            "B0SHIRT101": {"amount": "999"},
            "B0SHIRT203": {"amount": "1299"},
        },
    )
    use(app)
    tenant, account, listing = world(jobs_db)
    await run_job(await enqueue(tenant, account, listing))
    (row,) = sets(jobs_db, listing)
    assert [(i["asin"], i["title"], i["price"]["amount"]) for i in row["items"]] == [
        ("B0SHIRT002", "Linen Shirt Blue (L)", "799"),
        ("B0SHIRT101", "Linen Shirt Red (M)", "999"),
        ("B0SHIRT203", "Linen Shirt Green (XL)", "1299"),
    ]
    assert "too_few_prices" not in row["cannot_measure"]
    assert len([c for c in await calls(app) if c["path"] == PRICING]) == 1
    as_out(row)
