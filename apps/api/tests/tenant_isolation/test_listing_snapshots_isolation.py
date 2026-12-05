"""v2-1 T20 (AC7): the snapshot repository methods the status sync uses, across tenants, as
`app_rw` through `tenant_uow`. Tenant B never reads A's latest row, writes rows carrying B's
tenant only, and cannot write a row on A's account (the composite foreign key). The raw-SQL RLS
cases for the table are v2-0's (`test_v2_listing_health_isolation.py`)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError
from tests.integration import factories as f
from tests.integration.ops_support import TenantSeed, seed_tenant

from .conftest import Conn


@pytest.fixture
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed]:
    return seed_tenant(admin_conn), seed_tenant(admin_conn)


def _row(account: Any, sku: str) -> dict[str, Any]:
    return {
        "marketplace_account_id": account,
        "marketplace": "amazon",
        "seller_sku": sku,
        "origin": "status_sync",
        "statuses": ["BUYABLE", "DISCOVERABLE"],
        "suppressed": False,
        "suppressed_signal": None,
        "attributes": {},
        "issues": [],
        "offers": [],
        "content": {"title": "K"},
        "content_digest": bytes(32),
        "changes": None,
        "fetched_at": datetime(2026, 12, 7, tzinfo=UTC),
    }


async def test_iso_latest_for_skus_never_reads_another_tenant(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed], admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow

    a, b = two
    f.listing_snapshot(admin_conn, a.tenant_id, a.account_id, seller_sku="ISO-SKU")
    async with tenant_uow(a.tenant_id) as uow:
        own = await uow.listing_snapshots.latest_for_skus(
            a.account_id, ["ISO-SKU"], price_of=lambda o: None
        )
        assert set(own) == {"ISO-SKU"}
    async with tenant_uow(b.tenant_id) as uow:
        assert (
            await uow.listing_snapshots.latest_for_skus(
                a.account_id, ["ISO-SKU"], price_of=lambda o: None
            )
            == {}
        )


async def test_iso_add_many_writes_the_units_tenant_only(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed], admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow

    _a, b = two
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.listing_snapshots.add_many([_row(b.account_id, "ISO-B-1")]) == 1
    rows = admin_conn.execute(
        "SELECT tenant_id FROM listing_snapshots WHERE seller_sku = 'ISO-B-1'"
    ).fetchall()
    assert rows == [(b.tenant_id,)]


async def test_iso_add_many_on_another_tenants_account_is_refused(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed], admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow

    a, b = two
    with pytest.raises(IntegrityError):
        async with tenant_uow(b.tenant_id) as uow:
            await uow.listing_snapshots.add_many([_row(a.account_id, "ISO-B-2")])
    found = admin_conn.execute(
        "SELECT count(*) FROM listing_snapshots WHERE seller_sku = 'ISO-B-2'"
    ).fetchone()
    assert found == (0,)
