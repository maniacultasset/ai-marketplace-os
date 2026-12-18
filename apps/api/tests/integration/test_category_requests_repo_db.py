"""v2-7 P4 (0048; CODE-PLAN T22) [DB]: the category-request repository against a committed world.
A second upsert for one product replaces the words in place (one row, `created_by` and
`created_at` kept, `updated_at` moved); requests without a product never merge; the daily count
names the tenant, skips product rows and yesterday's; another tenant's rows are invisible; the
daily lock runs as app_rw inside a tenant unit of work, and the seconds left run to the next UTC
midnight by the database clock."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.repositories.uow import tenant_uow

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


async def test_a_second_request_for_a_product_replaces_the_words(jobs_db: JobWorld) -> None:
    tenant, owner = jobs_db.tenant("acme"), jobs_db.owner("acme")
    product = f.product(jobs_db.conn, tenant)
    teammate = f.member(jobs_db.conn, tenant, "reviewer")
    async with tenant_uow(tenant) as uow:
        first = await uow.category_requests.upsert(
            product_id=product, words="Pet beds", words_key="pet beds", created_by=owner
        )
    jobs_db.conn.execute(
        "UPDATE category_requests SET created_at = created_at - interval '1 hour', "
        "updated_at = updated_at - interval '1 hour' WHERE id = %s",
        (first.id,),
    )
    async with tenant_uow(tenant) as uow:
        second = await uow.category_requests.upsert(
            product_id=product, words="Dog beds", words_key="dog beds", created_by=teammate
        )
        assert second.id == first.id
        assert (second.words, second.words_key) == ("Dog beds", "dog beds")
        assert second.created_by == owner  # the first member stays
        assert second.updated_at > second.created_at + timedelta(minutes=30)
        found = await uow.category_requests.for_product(product)
        assert found is not None and found.id == first.id
    rows = jobs_db.conn.execute(
        "SELECT count(*) FROM category_requests WHERE tenant_id = %s", (tenant,)
    ).fetchone()
    assert rows == (1,)


async def test_requests_without_a_product_never_merge_and_are_counted_today(
    jobs_db: JobWorld,
) -> None:
    tenant, owner = jobs_db.tenant("acme"), jobs_db.owner("acme")
    other, other_owner = jobs_db.tenant("bharat"), jobs_db.owner("bharat")
    async with tenant_uow(tenant) as uow:
        for _ in range(2):
            await uow.category_requests.upsert(
                product_id=None, words="Pet beds", words_key="pet beds", created_by=owner
            )
        await uow.category_requests.upsert(
            product_id=f.product(jobs_db.conn, tenant), words="x", words_key="x", created_by=owner
        )
    # yesterday's (UTC) and another tenant's are not counted
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    f.category_request(jobs_db.conn, tenant, owner, created_at=midnight - timedelta(seconds=1))
    f.category_request(jobs_db.conn, other, other_owner)
    async with tenant_uow(tenant) as uow:
        assert await uow.category_requests.count_today_without_product() == 2
    async with tenant_uow(other) as uow:
        assert await uow.category_requests.count_today_without_product() == 1


async def test_another_tenants_requests_are_invisible(jobs_db: JobWorld) -> None:
    tenant, owner = jobs_db.tenant("acme"), jobs_db.owner("acme")
    other = jobs_db.tenant("bharat")
    product = f.product(jobs_db.conn, tenant)
    row = f.category_request(jobs_db.conn, tenant, owner, product)
    async with tenant_uow(other) as uow:
        assert await uow.category_requests.get(row) is None
        assert await uow.category_requests.for_product(product) is None
    async with tenant_uow(tenant) as uow:
        found = await uow.category_requests.get(row)
        assert found is not None and found.product_id == product
        assert await uow.category_requests.get(uuid.uuid4()) is None


async def test_the_daily_lock_and_the_seconds_to_midnight(jobs_db: JobWorld) -> None:
    """Review findings 1 and 2: app_rw may take the lock (twice in one transaction, it is
    re-entrant), and the seconds left match the database's own UTC day."""
    tenant = jobs_db.tenant("acme")
    async with tenant_uow(tenant) as uow:
        await uow.category_requests.lock_tenant_day()
        await uow.category_requests.lock_tenant_day()
        left = await uow.category_requests.seconds_until_utc_midnight()
    now = datetime.now(UTC)
    expected = (now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)) - now
    assert 1 <= left <= 86_400
    assert abs(left - expected.total_seconds()) <= 5
