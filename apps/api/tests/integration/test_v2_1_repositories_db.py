"""v2-1 T18 (AC7; B4): the new repository methods as app_rw against a committed world. The
newest snapshot per SKU, the listing ids by SKU scoped to one account, the live job of an
entity, and the snapshot batch insert writing a first row's `changes` as SQL NULL."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.repositories.uow import tenant_uow
from mkos_schemas.enums import JobKind
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, insert_job, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


def _price(offers: Any) -> Decimal | None:
    return Decimal(str(offers[0]["amount"])) if offers else None


async def test_latest_for_skus_returns_the_newest_row_per_sku(jobs_db: JobWorld) -> None:
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(
        jobs_db.conn, tenant, connected_by_user_id=jobs_db.owner("acme")
    )
    for hour, title in ((1, "old"), (3, "newest"), (2, "middle")):
        f.listing_snapshot(
            jobs_db.conn,
            tenant,
            account,
            seller_sku="SKU-A",
            content={"title": title},
            issues=Jsonb([{"code": f"c{hour}"}]),
            offers=Jsonb([{"amount": hour}]),
            fetched_at=datetime(2026, 12, 7, hour, tzinfo=UTC),
        )
    f.listing_snapshot(jobs_db.conn, tenant, account, seller_sku="SKU-B")
    async with tenant_uow(tenant) as uow:
        got = await uow.listing_snapshots.latest_for_skus(
            account, ["SKU-A", "SKU-B", "SKU-NONE"], price_of=_price
        )
    assert set(got) == {"SKU-A", "SKU-B"}
    assert got["SKU-A"].content == {"title": "newest"}
    assert got["SKU-A"].issue_codes == frozenset({"c3"})
    assert got["SKU-A"].price == Decimal("3")
    # another tenant reads nothing of it
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert (
            await uow.listing_snapshots.latest_for_skus(account, ["SKU-A"], price_of=_price) == {}
        )


async def test_add_many_writes_null_changes_and_the_tenant(jobs_db: JobWorld) -> None:
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(
        jobs_db.conn, tenant, connected_by_user_id=jobs_db.owner("acme")
    )
    base: dict[str, Any] = {
        "marketplace_account_id": account,
        "marketplace": "amazon",
        "origin": "status_sync",
        "statuses": ["BUYABLE"],
        "suppressed": True,
        "suppressed_signal": "buyable_not_discoverable",
        "attributes": {"item_name": [{"value": "कुर्ता"}]},
        "issues": [],
        "offers": [],
        "content": {"title": "कुर्ता"},
        "content_digest": bytes(32),
        "fetched_at": datetime(2026, 12, 7, tzinfo=UTC),
    }
    async with tenant_uow(tenant) as uow:
        count = await uow.listing_snapshots.add_many(
            [
                {**base, "seller_sku": "SKU-FIRST", "changes": None},
                {**base, "seller_sku": "SKU-NEXT", "changes": {"content_paths": ["title"]}},
            ]
        )
    assert count == 2
    rows = jobs_db.conn.execute(
        "SELECT seller_sku, tenant_id, changes IS NULL, jsonb_typeof(changes) "
        "FROM listing_snapshots WHERE marketplace_account_id = %s ORDER BY seller_sku",
        (account,),
    ).fetchall()
    assert rows == [("SKU-FIRST", tenant, True, None), ("SKU-NEXT", tenant, False, "object")]


async def test_listing_ids_by_sku_ignores_another_account(jobs_db: JobWorld) -> None:
    conn, tenant = jobs_db.conn, jobs_db.tenant("acme")
    owner = jobs_db.owner("acme")
    mine = f.marketplace_account(conn, tenant, connected_by_user_id=owner)
    # one live account per tenant and marketplace (`uq_marketplace_accounts_tenant_id_marketplace`)
    other = f.marketplace_account(
        conn,
        tenant,
        connected_by_user_id=owner,
        status="revoked",
        token_enc=None,
        kms_key_version=None,
        revoked_at="now",
    )
    product = f.product(conn, tenant)
    on_mine = f.listing(conn, tenant, product, marketplace_account_id=mine)
    f.listing_item(conn, tenant, on_mine, product)
    other_product = f.product(conn, tenant)
    on_other = f.listing(conn, tenant, other_product, marketplace_account_id=other)
    f.listing_item(conn, tenant, on_other, other_product)
    sku = conn.execute("SELECT sku FROM products WHERE id = %s", (product,)).fetchone()
    other_sku = conn.execute("SELECT sku FROM products WHERE id = %s", (other_product,)).fetchone()
    assert sku and other_sku
    async with tenant_uow(tenant) as uow:
        got = await uow.listing_items.listing_ids_by_sku(mine, [sku[0], other_sku[0]])
    assert got == {sku[0]: on_mine}


async def test_live_for_entity_ignores_a_finished_job(jobs_db: JobWorld) -> None:
    conn, tenant = jobs_db.conn, jobs_db.tenant("acme")
    entity = uuid.uuid4()
    insert_job(
        conn,
        tenant,
        entity_id=entity,
        status="succeeded",
        finished_at=datetime(2026, 12, 7, tzinfo=UTC),
    )
    async with tenant_uow(tenant) as uow:
        assert await uow.job_runs.live_for_entity(JobKind.BULK_IMPORT, "import", entity) is None
    live = insert_job(conn, tenant, entity_id=entity)
    async with tenant_uow(tenant) as uow:
        await uow.job_runs.lock_entity(f"test:{entity}")
        got = await uow.job_runs.live_for_entity(JobKind.BULK_IMPORT, "import", entity)
        assert got is not None and got.id == live
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.job_runs.live_for_entity(JobKind.BULK_IMPORT, "import", entity) is None
