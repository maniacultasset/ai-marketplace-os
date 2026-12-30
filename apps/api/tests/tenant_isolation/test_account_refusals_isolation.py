"""The "was this account refused before" read as `app_rw` through `tenant_uow` on `mos_iso`: it
counts the tenant's own stored refusals and never another tenant's rows."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from tests.integration import factories as f
from tests.integration.ops_support import seed_tenant

from .conftest import Conn

pytestmark = pytest.mark.tenant_isolation


def _refused_import(conn: Conn, tenant: uuid.UUID, account: uuid.UUID) -> None:
    at = datetime.now(UTC) - timedelta(hours=2)
    f.insert(
        conn,
        "job_runs",
        tenant_id=tenant,
        kind="bulk_import",
        entity_type="catalog_import",
        entity_id=account,
        payload_json={"op": "catalog_import"},
        correlation_id=uuid.uuid4(),
        attempt=1,
        status="failed",
        error_code="ACCOUNT_PERMISSION_DENIED",
        error_report_json={"status": "failed"},
        result_json={"op": "catalog_import", "report_id": None},
        queued_at=at,
        started_at=at,
        finished_at=at,
    )


async def test_iso_only_the_tenants_own_refusals_count(
    iso_settings: None, clean_tenants: None, admin_conn: Conn
) -> None:
    from app.repositories.account_refusals import AccountRefusalRepository
    from app.repositories.uow import tenant_uow

    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    _refused_import(admin_conn, a.tenant_id, a.account_id)

    async def before(tenant: uuid.UUID, account: uuid.UUID) -> bool:
        async with tenant_uow(tenant) as uow:
            return await AccountRefusalRepository(uow.session, tenant).refused_before(
                account, job_id=uuid.uuid4(), request_id="r", listing_id=None
            )

    assert await before(a.tenant_id, a.account_id) is True
    assert await before(b.tenant_id, b.account_id) is False
    assert await before(b.tenant_id, a.account_id) is False
    # another tenant's later use of its own account takes nothing from the first one's answer
    admin_conn.execute(
        "SELECT public.audit(%s, 'system', NULL, 'marketplace_account.credential_used', "
        "'marketplace_account', %s, NULL, NULL, 'marketplace_call', 'x', NULL, NULL, NULL)",
        [b.tenant_id, b.account_id],
    )
    assert await before(a.tenant_id, a.account_id) is True
