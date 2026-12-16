"""0047 (V2 Week 2): the app's delete paths still work with a keyword set and an acknowledged
alert present, through the real code: the product delete and bulk delete (soft: the rows stay),
and the daily retention pass (it prunes the job a keyword set's scan names; the scan's
`job_run_id` goes NULL and the set is untouched). The two purges are covered in
test_0004_purge.py, test_0011b_account_purge.py and test_0047_v2_market_data.py."""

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


def _week2_rows(
    conn: Any, tenant: uuid.UUID, listing: uuid.UUID, version: uuid.UUID, user: uuid.UUID
) -> list[Any]:
    """A keyword set of a draft scan of `listing`, and an acknowledged monitor alert on it."""
    product = conn.execute("SELECT product_id FROM listings WHERE id = %s", [listing]).fetchone()[0]
    keyword_set = f.listing_keyword_set(conn, tenant, listing, version)
    issue = f.listing_issue(
        conn, tenant, listing, source="monitor", error_code="LISTING_SUPPRESSED",
        error_class="compliance_error", field_path="listing",
        acknowledged_at=datetime.now(UTC), acknowledged_by_user_id=user,
    )  # fmt: skip
    return [product, keyword_set, issue]


def _count(conn: Any, table: str, column: str, value: Any) -> int:
    query = sql.SQL("SELECT count(*) FROM {} WHERE {} = %s").format(
        sql.Identifier(table), sql.Identifier(column)
    )
    row = conn.execute(query, [value]).fetchone()
    return int(row[0])


def _owner_id(gen_world: GenWorld, tenant: uuid.UUID) -> uuid.UUID:
    row = gen_world.conn.execute(
        "SELECT user_id FROM tenant_memberships WHERE tenant_id = %s AND role = 'owner' LIMIT 1",
        [tenant],
    ).fetchone()
    assert row is not None
    return uuid.UUID(str(row[0]))


async def test_product_delete_with_week2_rows(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    made = await generated(gen_world)
    tenant = gen_world.tenant("acme")
    product, keyword_set, issue = _week2_rows(
        gen_world.conn, tenant, made.listing_id, made.version_id, _owner_id(gen_world, tenant)
    )
    response = await api.delete(f"{PREFIX}/{product}", headers=gen_world.headers(OWNER))
    assert response.status_code == 204, response.text
    assert gen_world.scalar("SELECT deleted_at FROM products WHERE id = %s", [product])
    # soft: the set and the acknowledged alert stay
    assert _count(gen_world.conn, "listing_keyword_sets", "id", keyword_set) == 1
    assert gen_world.scalar(
        "SELECT acknowledged_at IS NOT NULL FROM listing_issues WHERE id = %s", [issue]
    )


async def test_bulk_delete_with_week2_rows(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    made = await generated(gen_world)
    tenant = gen_world.tenant("acme")
    product, keyword_set, issue = _week2_rows(
        gen_world.conn, tenant, made.listing_id, made.version_id, _owner_id(gen_world, tenant)
    )
    response = await api.post(
        f"{PREFIX}/bulk-delete",
        headers=gen_world.headers(OWNER, key=str(uuid.uuid4())),
        json={"product_ids": [str(product)]},
    )
    assert response.status_code == 200, response.text
    assert [r["http_status"] for r in response.json()["items"]] == [204]
    assert _count(gen_world.conn, "listing_keyword_sets", "id", keyword_set) == 1
    assert _count(gen_world.conn, "listing_issues", "id", issue) == 1


async def test_retention_prunes_the_job_a_keyword_sets_scan_names(jobs_db: JobWorld) -> None:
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
    scan = f.health_scan(
        conn, tenant, listing_id=listing, listing_version_id=version, job_run_id=job
    )
    keyword_set = f.listing_keyword_set(conn, tenant, listing, version, scan_id=scan)
    totals = await retention_daily()
    assert totals["job_runs"] >= 1
    assert _count(conn, "job_runs", "id", job) == 0
    assert _count(conn, "health_scans", "job_run_id", job) == 0
    assert _count(conn, "listing_keyword_sets", "id", keyword_set) == 1
    assert _count(conn, "listing_keyword_sets", "scan_id", scan) == 1
