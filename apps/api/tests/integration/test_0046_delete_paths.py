"""0046 (V2 v1.1): the app's delete paths still work with `fix_events` and `batch_items` rows
present, through the real code: the product delete and bulk delete (soft: the rows stay), and
the daily retention pass (it prunes the jobs those rows name by soft reference only). The two
purges are covered in test_0046_v2_week1_v11.py, test_0004_purge.py and
test_0011b_account_purge.py."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from psycopg import sql

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .jobs_support import JobWorld, insert_job, jobs_db
from .review_support import OWNER, generated

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world", "jobs_db"]
PREFIX = "/api/v1/products"


def _v11_rows(conn: Any, tenant: uuid.UUID, listing: uuid.UUID, version: uuid.UUID) -> list[Any]:
    """A fix of `listing` (its `state` event from the log trigger) with a feedback event, and a
    bulk-draft item of the listing's product naming the listing."""
    product = conn.execute("SELECT product_id FROM listings WHERE id = %s", [listing]).fetchone()[0]
    scan = f.health_scan(conn, tenant, listing_id=listing, listing_version_id=version)
    fix = f.optimization_version(conn, tenant, listing, version, scan)
    event = f.fix_event(conn, tenant, fix, listing)
    batch = f.batch(conn, tenant, kind="generate")
    item = f.batch_item(conn, tenant, batch, product, listing_id=listing)
    return [product, fix, event, item]


def _count(conn: Any, table: str, column: str, value: Any) -> int:
    query = sql.SQL("SELECT count(*) FROM {} WHERE {} = %s").format(
        sql.Identifier(table), sql.Identifier(column)
    )
    row = conn.execute(query, [value]).fetchone()
    return int(row[0])


async def test_product_delete_with_fix_events_and_batch_items(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    made = await generated(gen_world)
    tenant = gen_world.tenant("acme")
    product, fix, event, item = _v11_rows(gen_world.conn, tenant, made.listing_id, made.version_id)
    response = await api.delete(f"{PREFIX}/{product}", headers=gen_world.headers(OWNER))
    assert response.status_code == 204, response.text
    assert gen_world.scalar("SELECT deleted_at FROM products WHERE id = %s", [product])
    # soft: the history stays
    assert _count(gen_world.conn, "fix_events", "fix_id", fix) == 2
    assert _count(gen_world.conn, "fix_events", "id", event) == 1
    assert gen_world.scalar("SELECT listing_id FROM batch_items WHERE id = %s", [item]) == (
        made.listing_id
    )


async def test_bulk_delete_with_fix_events_and_batch_items(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    made = await generated(gen_world)
    tenant = gen_world.tenant("acme")
    product, fix, _event, item = _v11_rows(gen_world.conn, tenant, made.listing_id, made.version_id)
    response = await api.post(
        f"{PREFIX}/bulk-delete",
        headers=gen_world.headers(OWNER, key=str(uuid.uuid4())),
        json={"product_ids": [str(product)]},
    )
    assert response.status_code == 200, response.text
    assert [r["http_status"] for r in response.json()["items"]] == [204]
    assert _count(gen_world.conn, "fix_events", "fix_id", fix) == 2
    assert _count(gen_world.conn, "batch_items", "id", item) == 1


async def test_retention_prunes_jobs_the_new_rows_name(jobs_db: JobWorld) -> None:
    """`fix_events.job_run_id` and `batch_items.job_run_id` are soft references: the retention
    pass deletes an old job they name, and both rows keep the id."""
    from app.workers.periodic import retention_daily

    conn = jobs_db.conn
    tenant = jobs_db.tenant("acme")
    ago = datetime.now(UTC) - timedelta(days=100)
    job = insert_job(
        conn,
        tenant,
        status="succeeded",
        attempt=1,
        queued_at=ago,
        started_at=ago,
        finished_at=ago,
    )
    listing = f.listing(conn, tenant)
    version = f.version(conn, tenant, listing)
    scan = f.health_scan(conn, tenant, listing_id=listing, listing_version_id=version)
    fix = f.optimization_version(conn, tenant, listing, version, scan)
    event = f.fix_event(conn, tenant, fix, listing, job_run_id=job)
    batch = f.batch(conn, tenant, kind="generate")
    item = f.batch_item(conn, tenant, batch, f.product(conn, tenant), job_run_id=job)
    totals = await retention_daily()
    assert totals["job_runs"] >= 1
    assert _count(conn, "job_runs", "id", job) == 0
    assert _count(conn, "fix_events", "job_run_id", job) == 1
    assert _count(conn, "batch_items", "job_run_id", job) == 1
    assert _count(conn, "fix_events", "id", event) == 1
    assert _count(conn, "batch_items", "id", item) == 1
