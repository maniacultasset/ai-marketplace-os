"""v2-6 W3CA-14 (0050, 0054) [DB]: comparable sets across tenants, as `app_rw` on `mos_iso`. Tenant B
never reads A's set (repository and raw SQL), cannot insert a row with A's `tenant_id`, cannot
name A's listing, product, account or job (the composite FKs), cannot delete A's set (raw SQL or the
repository's prune), and B's own adds prune only B's sets. The same holds for a set that belongs to
a product with no listing (0054). app_rw holds no UPDATE at all. The
generic raw-SQL sweep covers the table through `TENANT_COLUMN` in `test_rls_raw_sql.py`."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import psycopg
import pytest
from tests.integration import factories as f
from tests.integration.ops_support import TenantSeed, job_run, seed_tenant

from .conftest import Conn

pytestmark = pytest.mark.tenant_isolation

INSERT = (
    "INSERT INTO comparables (tenant_id, listing_id, marketplace_account_id, job_run_id, "
    "anchor_sku, pricing, fetched_at) VALUES (%s, %s, %s, %s, 'SKU', 'ok', now())"
)


PRODUCT_INSERT = (
    "INSERT INTO comparables (tenant_id, product_id, marketplace_account_id, anchor_sku, pricing, "
    "fetched_at) VALUES (%s, %s, %s, 'SKU', 'ok', now())"
)


@pytest.fixture
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed, Any]:
    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    row = f.comparable(admin_conn, a.tenant_id, a.listing_id, a.account_id)
    return a, b, row


def _as_tenant(conn: Conn, seed: TenantSeed) -> None:
    conn.execute("SELECT set_config('app.tenant_id', %s, false)", (str(seed.tenant_id),))


def _count(conn: Conn, tenant_id: Any) -> Any:
    row = conn.execute(
        "SELECT count(*) FROM comparables WHERE tenant_id = %s", (tenant_id,)
    ).fetchone()
    assert row is not None
    return row[0]


async def test_iso_reads_never_cross_tenants(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, Any]
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, row = two
    async with tenant_uow(a.tenant_id) as uow:
        assert (await uow.comparables.get(row)) is not None
        assert (await uow.comparables.latest(a.listing_id)) is not None
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.comparables.get(row) is None
        assert await uow.comparables.latest(a.listing_id) is None


def test_iso_raw_sql_never_crosses_tenants(
    two: tuple[TenantSeed, TenantSeed, Any], app_conn: Conn, admin_conn: Conn
) -> None:
    a, b, row = two
    _as_tenant(app_conn, b)
    assert app_conn.execute("SELECT count(*) FROM comparables").fetchone() == (0,)
    # A's tenant_id: RLS WITH CHECK
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_conn.execute(INSERT, (a.tenant_id, a.listing_id, a.account_id, None))
    # A's row: invisible to DELETE; UPDATE is not granted at all
    done = app_conn.execute("DELETE FROM comparables WHERE id = %s", (row,))
    assert done.rowcount == 0
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_conn.execute("UPDATE comparables SET partial = true WHERE id = %s", (row,))
    assert _count(admin_conn, a.tenant_id) == 1


@pytest.mark.parametrize("target", ["listing", "account", "job"])
def test_iso_a_set_naming_another_tenants_row_is_refused(
    two: tuple[TenantSeed, TenantSeed, Any], app_conn: Conn, admin_conn: Conn, target: str
) -> None:
    a, b, _row = two
    their_job = job_run(admin_conn, a.tenant_id)
    listing, account, job, constraint = {
        "listing": (a.listing_id, b.account_id, None, "fk_comparables_listing_id"),
        "account": (b.listing_id, a.account_id, None, "fk_comparables_marketplace_account_id"),
        "job": (b.listing_id, b.account_id, their_job, "fk_comparables_job_run_id"),
    }[target]
    _as_tenant(app_conn, b)
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as refused:
        app_conn.execute(INSERT, (b.tenant_id, listing, account, job))
    assert refused.value.diag.constraint_name == constraint


async def test_iso_prune_and_add_never_touch_another_tenant(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, Any], admin_conn: Conn
) -> None:
    from app.db.models.market import Comparable
    from app.repositories.uow import tenant_uow

    a, b, _row = two
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.comparables.prune(a.listing_id, keep=1) == 0
        for n in range(12):
            await uow.comparables.add(
                Comparable(
                    listing_id=b.listing_id, marketplace_account_id=b.account_id,
                    anchor_sku=f"SKU-{n}", pricing="ok",
                    fetched_at=datetime(2026, 12, 1, n, tzinfo=UTC),
                )
            )  # fmt: skip
    assert _count(admin_conn, a.tenant_id) == 1
    assert _count(admin_conn, b.tenant_id) == 10


async def test_iso_add_for_another_tenants_listing_is_refused(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, Any], admin_conn: Conn
) -> None:
    from app.db.models.market import Comparable
    from app.repositories.uow import tenant_uow

    a, b, _row = two
    with pytest.raises(Exception, match="fk_comparables_listing_id"):
        async with tenant_uow(b.tenant_id) as uow:
            await uow.comparables.add(
                Comparable(
                    listing_id=a.listing_id, marketplace_account_id=b.account_id,
                    anchor_sku="SKU", pricing="ok", fetched_at=datetime.now(UTC),
                )
            )  # fmt: skip
    assert _count(admin_conn, b.tenant_id) == 0
    assert _count(admin_conn, a.tenant_id) == 1


# ---- a set of a product (0054) ----


@pytest.fixture
def two_products(
    two: tuple[TenantSeed, TenantSeed, Any], admin_conn: Conn
) -> tuple[TenantSeed, TenantSeed, Any, Any]:
    """A's research of a product that has no listing, beside the listing set of `two`."""
    a, b, _row = two
    product = f.product(admin_conn, a.tenant_id)
    row = f.product_comparable(admin_conn, a.tenant_id, product, a.account_id)
    return a, b, product, row


async def test_iso_product_reads_never_cross_tenants(
    iso_settings: None, two_products: tuple[TenantSeed, TenantSeed, Any, Any]
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, product, row = two_products
    async with tenant_uow(a.tenant_id) as uow:
        found = await uow.comparables.latest_for_product(product)
        assert found is not None and found.id == row and found.listing_id is None
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.comparables.latest_for_product(product) is None
        assert await uow.comparables.get(row) is None
        assert await uow.comparables.prune_product(product, keep=1) == 0


def test_iso_raw_sql_never_reaches_a_product_set(
    two_products: tuple[TenantSeed, TenantSeed, Any, Any], app_conn: Conn, admin_conn: Conn
) -> None:
    a, b, product, row = two_products
    _as_tenant(app_conn, b)
    seen = app_conn.execute("SELECT count(*) FROM comparables WHERE product_id = %s", (product,))
    assert seen.fetchone() == (0,)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # A's tenant_id: RLS WITH CHECK
        app_conn.execute(PRODUCT_INSERT, (a.tenant_id, product, a.account_id))
    assert app_conn.execute("DELETE FROM comparables WHERE id = %s", (row,)).rowcount == 0
    # B's own row that names A's product: the composite FK
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as refused:
        app_conn.execute(PRODUCT_INSERT, (b.tenant_id, product, b.account_id))
    assert refused.value.diag.constraint_name == "fk_comparables_product_id"
    assert _count(admin_conn, a.tenant_id) == 2 and _count(admin_conn, b.tenant_id) == 0


async def test_iso_add_for_another_tenants_product_is_refused(
    iso_settings: None, two_products: tuple[TenantSeed, TenantSeed, Any, Any], admin_conn: Conn
) -> None:
    from app.db.models.market import Comparable
    from app.repositories.uow import tenant_uow

    a, b, product, _row = two_products
    with pytest.raises(Exception, match="fk_comparables_product_id"):
        async with tenant_uow(b.tenant_id) as uow:
            await uow.comparables.add(
                Comparable(
                    product_id=product, marketplace_account_id=b.account_id,
                    anchor_sku="SKU", pricing="ok", fetched_at=datetime.now(UTC),
                )
            )  # fmt: skip
    assert _count(admin_conn, b.tenant_id) == 0 and _count(admin_conn, a.tenant_id) == 2
