"""v2-2 T13 (AC2, AC5): the bulk draft reads against the real schema, as app_rw.

The products of an import's imported rows (live ones only, a variant with its style), a
selection's facts (a foreign id absent), the listing facts of `(product, marketplace)` pairs and
their row lock, the batch's sent set and state counts, the unstarted reserving jobs (tenant and
platform), the live driver, and the batch insert's import guard."""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import httpx
import psycopg
import pytest
from app.core.errors import NotFoundError
from app.repositories.budget import global_unstarted
from app.repositories.uow import tenant_uow

from . import factories as f
from .conftest import LOCAL_HOSTS
from .family_support import family
from .imports_support import csv_bytes, import_fixture, imports_db, row, run_job
from .jobs_support import JobWorld, insert_job

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["imports_db"]


async def imported(jw: JobWorld, api: httpx.AsyncClient, good: int, bad: int) -> uuid.UUID:
    rows = [row(n) for n in range(1, good + 1)]
    rows += [row(100 + n, category="not_a_category") for n in range(bad)]
    import_id, job_id = await import_fixture(jw, api, csv_bytes(rows))
    await run_job(job_id)
    return import_id


def product_ids(jw: JobWorld, import_id: uuid.UUID) -> list[uuid.UUID]:
    return [
        r[0]
        for r in jw.conn.execute(
            "SELECT product_id FROM import_rows WHERE import_id = %s AND status = 'imported' "
            "ORDER BY row_number",
            [import_id],
        ).fetchall()
    ]


def batch(jw: JobWorld, tenant: uuid.UUID, count: int = 2) -> uuid.UUID:
    user = jw.world.user("operator@acme.test") if tenant == jw.tenant("acme") else None
    columns: dict[str, Any] = {"kind": "generate", "item_count": count}
    if user is not None:
        columns["created_by_user_id"] = user
    return f.batch(jw.conn, tenant, **columns)


def generation(jw: JobWorld, tenant: uuid.UUID, listing_id: uuid.UUID, **columns: Any) -> uuid.UUID:
    return insert_job(
        jw.conn,
        tenant,
        kind="listing_generate",
        entity_type="listing",
        entity_id=listing_id,
        listing_id=listing_id,
        **columns,
    )


async def test_import_facts_are_the_live_imported_products(
    imports_db: JobWorld, api: httpx.AsyncClient
) -> None:
    tenant = imports_db.tenant("acme")
    import_id = await imported(imports_db, api, good=4, bad=1)
    ids = product_ids(imports_db, import_id)
    assert len(ids) == 4
    imports_db.conn.execute("UPDATE products SET deleted_at = now() WHERE id = %s", [ids[3]])
    async with tenant_uow(tenant) as uow:
        found = await uow.products.draft_facts_for_import(import_id)
    assert sorted(p.id for p in found) == sorted(ids[:3])
    assert all(p.parent_product_id is None and p.archived_at is None for p in found)


async def test_selection_facts_drop_a_foreign_id(
    imports_db: JobWorld, api: httpx.AsyncClient
) -> None:
    acme = await imported(imports_db, api, good=1, bad=0)
    own = product_ids(imports_db, acme)
    foreign = f.product(imports_db.conn, imports_db.tenant("bharat"))
    async with tenant_uow(imports_db.tenant("acme")) as uow:
        found = await uow.products.draft_facts_for_ids([*own, foreign])
    assert [p.id for p in found] == own


async def test_a_variant_brings_its_style(imports_db: JobWorld) -> None:
    tenant = imports_db.tenant("acme")
    style, children = family(
        imports_db.conn, tenant, f"TEE-{uuid.uuid4().hex[:6]}", sizes=("s",), colours=("maroon",)
    )
    child = next(iter(children.values()))
    async with tenant_uow(tenant) as uow:
        found = await uow.products.draft_facts_for_ids([child])
    assert {p.id: p.parent_product_id for p in found} == {child: style, style: None}


async def test_listing_facts_and_the_pair_lock(imports_db: JobWorld) -> None:
    tenant = imports_db.tenant("acme")
    product = f.product(imports_db.conn, tenant)
    listing = f.listing(
        imports_db.conn, tenant, product, status="failed", status_reason="generation_failed"
    )
    pair = (product, "amazon")
    async with tenant_uow(tenant) as uow:
        facts = await uow.listings.statuses_for_pairs([pair, (uuid.uuid4(), "amazon")])
    assert list(facts) == [pair]
    assert (facts[pair].listing_id, facts[pair].status, facts[pair].paused) == (
        listing, "failed", False,
    )  # fmt: skip

    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)

    async def other_update() -> None:
        def run() -> None:
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute("SELECT set_config('app.tenant_id', %s, false)", [str(tenant)])
                conn.execute("SET lock_timeout = '1s'")
                conn.execute("UPDATE listings SET category = category WHERE id = %s", [listing])

        await asyncio.to_thread(run)

    async with tenant_uow(tenant) as uow:
        locked = await uow.listings.lock_pairs([pair])
        assert pair in locked
        with pytest.raises(psycopg.errors.LockNotAvailable):
            await other_update()
    await other_update()  # the lock ended with the transaction


async def test_sent_set_and_state_counts(imports_db: JobWorld) -> None:
    tenant = imports_db.tenant("acme")
    mine, other = batch(imports_db, tenant), batch(imports_db, tenant)
    listings = [f.listing(imports_db.conn, tenant) for _ in range(3)]
    generation(imports_db, tenant, listings[0], batch_id=mine)  # waiting: no queue entry
    generation(imports_db, tenant, listings[1], batch_id=mine, queue_job_id="1")
    generation(imports_db, tenant, listings[2], batch_id=other)
    async with tenant_uow(tenant) as uow:
        sent = await uow.job_runs.sent_in_batch(mine)
        counts = await uow.job_runs.batch_state_counts(mine)
    assert sent == {listings[0], listings[1]}
    assert counts == {"waiting": 1, "queued": 1}


async def test_unstarted_reserving_counts(imports_db: JobWorld) -> None:
    acme, bharat = imports_db.tenant("acme"), imports_db.tenant("bharat")
    generation(imports_db, acme, f.listing(imports_db.conn, acme))
    generation(imports_db, acme, f.listing(imports_db.conn, acme), queue_job_id="2")
    generation(
        imports_db, acme, f.listing(imports_db.conn, acme), status="running",
        started_at="2026-12-05T00:00:00Z", attempt=1, lease_expires_at="2099-01-01T00:00:00Z",
    )  # fmt: skip
    insert_job(
        imports_db.conn, acme, kind="image_compliance", entity_type="photo_match",
        entity_id=uuid.uuid4(),
    )  # fmt: skip
    generation(imports_db, bharat, f.listing(imports_db.conn, bharat))
    async with tenant_uow(acme) as uow:
        counts = await uow.job_runs.count_unstarted_reserving()
    assert counts == {("listing_generate", "listing"): 2, ("image_compliance", "photo_match"): 1}
    from app.db.session import platform_scope

    async with platform_scope() as platform:
        both = await global_unstarted(platform)
    assert both[("listing_generate", "listing")] >= 3


async def test_live_draft_run_ignores_imports(imports_db: JobWorld) -> None:
    tenant = imports_db.tenant("acme")
    insert_job(imports_db.conn, tenant)  # a live `import` job
    async with tenant_uow(tenant) as uow:
        assert await uow.job_runs.live_draft_run() is None
    driver = insert_job(imports_db.conn, tenant, entity_type="import_draft")
    async with tenant_uow(tenant) as uow:
        found = await uow.job_runs.live_draft_run()
    assert found is not None and found.id == driver


async def test_batch_insert_refuses_a_missing_import(imports_db: JobWorld) -> None:
    tenant = imports_db.tenant("acme")
    user = imports_db.world.user("operator@acme.test")
    before = imports_db.conn.execute(
        "SELECT count(*) FROM batches WHERE tenant_id = %s", [tenant]
    ).fetchone()
    with pytest.raises(NotFoundError):
        async with tenant_uow(tenant, user_id=user) as uow:
            await uow.batches.insert("generate", 2, user, import_id=uuid.uuid4())
    after = imports_db.conn.execute(
        "SELECT count(*) FROM batches WHERE tenant_id = %s", [tenant]
    ).fetchone()
    assert before == after
