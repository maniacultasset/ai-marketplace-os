"""v2-7 P4 (0048; CODE-PLAN T23) [DB]: category requests across tenants, as `app_rw` on
`mos_iso`. Tenant B never reads A's request (repository and raw SQL), cannot insert a row with
A's `tenant_id`, cannot name A's product (the composite FK) nor A's member as `created_by`,
cannot update or delete A's row, and B's upsert on its own product replaces only its own row
(app_rw's narrow UPDATE grant is enough for the replace, and it holds no DELETE). The route case
(A's `product_id` under B's token is 404) comes with the route (W3C-38); the generic raw-SQL sweep
covers the table through `TENANT_COLUMN` in `test_rls_raw_sql.py`."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from tests.integration import factories as f
from tests.integration.ops_support import TenantSeed, seed_tenant

from .conftest import Conn

pytestmark = pytest.mark.tenant_isolation


@pytest.fixture
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed, Any]:
    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    row = f.category_request(admin_conn, a.tenant_id, a.user_id, a.product_id)
    return a, b, row


def _as_tenant(conn: Conn, seed: TenantSeed) -> None:
    conn.execute("SELECT set_config('app.tenant_id', %s, false)", (str(seed.tenant_id),))


async def test_iso_reads_never_cross_tenants(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, Any]
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, row = two
    async with tenant_uow(a.tenant_id) as uow:
        assert (await uow.category_requests.get(row)) is not None
        assert (await uow.category_requests.for_product(a.product_id)) is not None
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.category_requests.get(row) is None
        assert await uow.category_requests.for_product(a.product_id) is None
        assert await uow.category_requests.count_today_without_product() == 0


def test_iso_raw_sql_never_crosses_tenants(
    two: tuple[TenantSeed, TenantSeed, Any], app_conn: Conn, admin_conn: Conn
) -> None:
    a, b, row = two
    _as_tenant(app_conn, b)
    assert app_conn.execute("SELECT count(*) FROM category_requests").fetchone() == (0,)
    # A's tenant_id: RLS WITH CHECK
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_conn.execute(
            "INSERT INTO category_requests (tenant_id, words, words_key, created_by) "
            "VALUES (%s, 'x', 'x', %s)",
            (a.tenant_id, a.user_id),
        )
    # A's row: invisible to UPDATE; DELETE is not granted at all
    done = app_conn.execute(
        "UPDATE category_requests SET words = 'taken', words_key = 'taken' WHERE id = %s", (row,)
    )
    assert done.rowcount == 0
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_conn.execute("DELETE FROM category_requests WHERE id = %s", (row,))
    found = admin_conn.execute(
        "SELECT tenant_id, words FROM category_requests WHERE id = %s", (row,)
    ).fetchone()
    assert found is not None and found[0] == a.tenant_id and found[1] != "taken"


@pytest.mark.parametrize("target", ["product", "member"])
def test_iso_a_request_naming_another_tenants_row_is_refused(
    two: tuple[TenantSeed, TenantSeed, Any], app_conn: Conn, target: str
) -> None:
    a, b, _row = two
    _as_tenant(app_conn, b)
    product, member, constraint = (
        (a.product_id, b.user_id, "fk_category_requests_product_id")
        if target == "product"
        else (None, a.user_id, "fk_category_requests_created_by")
    )
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as refused:
        app_conn.execute(
            "INSERT INTO category_requests (tenant_id, product_id, words, words_key, created_by) "
            "VALUES (%s, %s, 'x', 'x', %s)",
            (b.tenant_id, product, member),
        )
    assert refused.value.diag.constraint_name == constraint


async def test_iso_upsert_on_another_tenants_product_is_refused(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, Any], admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, row = two
    with pytest.raises(Exception, match="fk_category_requests_product_id"):
        async with tenant_uow(b.tenant_id) as uow:
            await uow.category_requests.upsert(
                product_id=a.product_id, words="mine", words_key="mine", created_by=b.user_id
            )
    found = admin_conn.execute(
        "SELECT count(*), min(words) FROM category_requests WHERE product_id = %s",
        (a.product_id,),
    ).fetchone()
    assert found is not None and found[0] == 1 and found[1] != "mine"
    assert admin_conn.execute(
        "SELECT count(*) FROM category_requests WHERE tenant_id = %s", (b.tenant_id,)
    ).fetchone() == (0,)
    assert row is not None


async def test_iso_upsert_replaces_only_its_own_row(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, Any], admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, row = two
    async with tenant_uow(b.tenant_id) as uow:
        first = await uow.category_requests.upsert(
            product_id=b.product_id, words="Pet beds", words_key="pet beds", created_by=b.user_id
        )
    async with tenant_uow(b.tenant_id) as uow:
        second = await uow.category_requests.upsert(
            product_id=b.product_id, words="Dog beds", words_key="dog beds", created_by=b.user_id
        )
        assert second.id == first.id and second.words == "Dog beds"
    rows = admin_conn.execute(
        "SELECT tenant_id, words FROM category_requests ORDER BY tenant_id = %s", (b.tenant_id,)
    ).fetchall()
    assert [(r[0], r[1]) for r in rows][1] == (b.tenant_id, "Dog beds")
    assert rows[0][0] == a.tenant_id and rows[0][1] != "Dog beds"
    assert len(rows) == 2 and row is not None
