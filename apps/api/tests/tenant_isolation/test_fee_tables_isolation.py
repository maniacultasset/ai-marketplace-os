"""v2-6 PROFIT-07, PROFIT-12 (0051) [DB]: fee tables across tenants, as `app_rw` on `mos_iso`.
Tenant B never reads A's table (repository and raw SQL), cannot insert a row with A's
`tenant_id` nor name A's member as `updated_by`, cannot update A's row (RLS hides it; the
repository's save at A's id returns None) and cannot delete any row (no DELETE grant). The route
cases come with the routes (W4-P3); the generic raw-SQL sweep covers the table through
`TENANT_COLUMN` in `test_rls_raw_sql.py`."""

from __future__ import annotations

import uuid
from typing import Any

import psycopg
import pytest
from tests.integration import factories as f
from tests.integration.ops_support import TenantSeed, seed_tenant

from .conftest import Conn

pytestmark = pytest.mark.tenant_isolation

INSERT = (
    "INSERT INTO fee_tables (id, tenant_id, marketplace, category, rules, version, updated_by) "
    "VALUES (%s, %s, 'amazon', 'kurta', '{}'::jsonb, 1, %s)"
)


@pytest.fixture
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed, Any]:
    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    row = f.fee_table(admin_conn, a.tenant_id, a.user_id, category="kurta")
    return a, b, row


def _as_tenant(conn: Conn, seed: TenantSeed) -> None:
    conn.execute("SELECT set_config('app.tenant_id', %s, false)", (str(seed.tenant_id),))


async def test_iso_reads_never_cross_tenants(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, Any]
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, row = two
    async with tenant_uow(a.tenant_id) as uow:
        assert (await uow.fee_tables.get(row)) is not None
        assert (await uow.fee_tables.for_pair("amazon", "kurta")) is not None
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.fee_tables.get(row) is None
        assert await uow.fee_tables.for_pair("amazon", "kurta") is None
        assert await uow.fee_tables.list_for_tenant() == []


def test_iso_raw_sql_never_crosses_tenants(
    two: tuple[TenantSeed, TenantSeed, Any], app_conn: Conn, admin_conn: Conn
) -> None:
    a, b, row = two
    _as_tenant(app_conn, b)
    assert app_conn.execute("SELECT count(*) FROM fee_tables").fetchone() == (0,)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_conn.execute(INSERT, (uuid.uuid4(), a.tenant_id, a.user_id))
    done = app_conn.execute("UPDATE fee_tables SET version = 9 WHERE id = %s", (row,))
    assert done.rowcount == 0
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_conn.execute("DELETE FROM fee_tables WHERE id = %s", (row,))
    found = admin_conn.execute(
        "SELECT tenant_id, version FROM fee_tables WHERE id = %s", (row,)
    ).fetchone()
    assert found == (a.tenant_id, 1)


def test_iso_a_table_naming_another_tenants_member_is_refused(
    two: tuple[TenantSeed, TenantSeed, Any], app_conn: Conn
) -> None:
    a, b, _row = two
    _as_tenant(app_conn, b)
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as refused:
        app_conn.execute(INSERT, (uuid.uuid4(), b.tenant_id, a.user_id))
    assert refused.value.diag.constraint_name == "fk_fee_tables_updated_by"


async def test_iso_a_save_at_another_tenants_id_changes_nothing(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, Any], admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, row = two
    async with tenant_uow(b.tenant_id) as uow:
        saved = await uow.fee_tables.upsert(
            fee_table_id=row, marketplace="amazon", category="kurta",
            rules={"shape": "taken"}, expected_version=1, updated_by=b.user_id,
        )  # fmt: skip
        assert saved is None
    found = admin_conn.execute(
        "SELECT tenant_id, version, rules FROM fee_tables WHERE id = %s", (row,)
    ).fetchone()
    assert found == (a.tenant_id, 1, {"shape": "opaque"})
