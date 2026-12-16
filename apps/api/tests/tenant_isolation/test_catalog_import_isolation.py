"""v2-1 Week 2 (T27, T28; AC10) [DB]: the catalog import request and the snapshot list across
tenants, as `app_rw` through `tenant_uow` on `mos_iso`. Tenant B cannot start an import on A's
account (404, no job), never sees A's import job through the job reads, and B's snapshot list
holds none of A's rows (with or without A's account id as the filter). The job's own writes are
`tests/integration/test_catalog_import.py`."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from mkos_schemas.enums import JobKind
from tests.integration import factories as f
from tests.integration.ops_support import TenantSeed, seed_tenant

from .conftest import Conn

pytestmark = pytest.mark.tenant_isolation


def _principal(seed: TenantSeed) -> Any:
    from app.core.rbac import Principal

    return Principal(
        user_id=seed.user_id,
        tenant_id=seed.tenant_id,
        role="owner",
        email="owner@iso.test",
        jti=str(uuid.uuid4()),
    )


@pytest.fixture
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed]:
    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    for seed, sku in ((a, "A-SKU-1"), (b, "B-SKU-1")):
        f.listing_snapshot(
            admin_conn,
            seed.tenant_id,
            seed.account_id,
            seller_sku=sku,
            origin="catalog_import",
            fetched_at=datetime(2026, 12, 12, tzinfo=UTC),
        )
    return a, b


async def test_iso_b_cannot_import_as_account(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed], admin_conn: Conn
) -> None:
    from app.core.errors import NotFoundError
    from app.services.catalog_imports import start_catalog_import

    a, b = two
    with pytest.raises(NotFoundError):
        await start_catalog_import(
            _principal(b), a.account_id, str(uuid.uuid4()), "/api/v1/x", b"{}"
        )
    jobs = admin_conn.execute(
        "SELECT count(*) FROM job_runs WHERE entity_type = 'catalog_import'"
    ).fetchone()
    assert jobs is not None and jobs[0] == 0


async def test_iso_b_never_reads_as_import_job(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed]
) -> None:
    from app.repositories.uow import tenant_uow
    from app.services.catalog_imports import start_catalog_import

    a, b = two
    status, body = await start_catalog_import(
        _principal(a), a.account_id, str(uuid.uuid4()), "/api/v1/x", b"{}"
    )
    assert status == 202
    job_id = uuid.UUID(body["job_id"])
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.job_runs.get_by_id(job_id) is None
        kind = JobKind.BULK_IMPORT
        assert await uow.job_runs.live_for_entity(kind, "catalog_import", a.account_id) is None
        assert await uow.job_runs.last_succeeded_at(kind, "catalog_import", a.account_id) is None


async def test_iso_snapshot_list_holds_only_the_callers_rows(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed]
) -> None:
    from app.services.listing_health.snapshot_list import page

    a, b = two
    mine, _ = await page(
        _principal(b), account_id=None, in_kuinn=None, suppressed=None, after=None, limit=200
    )
    assert {r["seller_sku"] for r in mine} == {"B-SKU-1"}
    theirs, more = await page(
        _principal(b), account_id=a.account_id, in_kuinn=None, suppressed=None, after=None,
        limit=200,
    )  # fmt: skip
    assert theirs == [] and more is False
