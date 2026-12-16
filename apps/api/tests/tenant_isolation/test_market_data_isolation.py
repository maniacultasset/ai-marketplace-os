"""0047 (v2-6 T37 repository part; design V2-W2-0047 2.3) [DB]: the keyword-set repository and the
set-once acknowledge across tenants, as `app_rw` through `tenant_uow` on `mos_iso`. Tenant B never
reads A's keyword set (`get`, `latest`, `for_scan`), cannot write a set naming A's listing (the
composite tenant FKs), and cannot acknowledge A's monitor alert. The route cases (read and apply)
come with the keywords port; the raw-SQL layer on the table is `test_rls_raw_sql.py` (the table is
in its `TENANT_COLUMN` registry)."""

from __future__ import annotations

from typing import Any

import pytest
from tests.integration import factories as f
from tests.integration.ops_support import TenantSeed, seed_tenant

from .conftest import Conn

pytestmark = pytest.mark.tenant_isolation


@pytest.fixture
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed, dict[str, Any]]:
    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    scan = f.health_scan(
        admin_conn, a.tenant_id, listing_id=a.listing_id, listing_version_id=a.version_id
    )
    keyword_set = f.listing_keyword_set(
        admin_conn, a.tenant_id, a.listing_id, a.version_id, scan_id=scan
    )
    alert = f.listing_issue(
        admin_conn,
        a.tenant_id,
        a.listing_id,
        source="monitor",
        field_path="listing",
        error_code="LISTING_SUPPRESSED",
        error_class="compliance_error",
        dedupe_key=f"monitor|listing|LISTING_SUPPRESSED|listing:{a.listing_id}",
    )
    return a, b, {"set": keyword_set, "scan": scan, "alert": alert}


async def test_iso_keyword_set_reads_never_cross_tenants(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]]
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, rows = two
    async with tenant_uow(a.tenant_id) as uow:
        latest = await uow.keyword_sets.latest(a.listing_id)
        assert latest is not None and latest.id == rows["set"]
        assert (await uow.keyword_sets.get(rows["set"])) is not None
        assert (await uow.keyword_sets.for_scan(rows["scan"])) is not None
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.keyword_sets.get(rows["set"]) is None
        assert await uow.keyword_sets.latest(a.listing_id) is None
        assert await uow.keyword_sets.for_scan(rows["scan"]) is None


async def test_iso_a_set_naming_another_tenants_listing_is_refused(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    from app.core.errors import ConflictError
    from app.db.models.market import ListingKeywordSet
    from app.repositories.uow import tenant_uow

    a, b, _rows = two
    own_scan = f.health_scan(
        admin_conn, b.tenant_id, listing_id=b.listing_id, listing_version_id=b.version_id
    )
    # the unit of work maps the refused key to ConflictError, as for the health mirror
    with pytest.raises(ConflictError, match="fk_listing_keyword_sets_listing_id"):
        async with tenant_uow(b.tenant_id) as uow:
            await uow.keyword_sets.add(
                ListingKeywordSet(
                    listing_id=a.listing_id,
                    scan_id=own_scan,
                    listing_version_id=a.version_id,
                    engine_version="health-1.0",
                    clusters=[],
                    coverage=[],
                )
            )
    found = admin_conn.execute(
        "SELECT count(*) FROM listing_keyword_sets WHERE scan_id = %s", (own_scan,)
    ).fetchone()
    assert found == (0,)


async def test_iso_acknowledge_never_reaches_another_tenants_alert(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow

    _a, b, rows = two
    async with tenant_uow(b.tenant_id, user_id=b.user_id) as uow:
        assert await uow.listing_issues.acknowledge(rows["alert"], b.user_id) is None
    found = admin_conn.execute(
        "SELECT acknowledged_at, acknowledged_by_user_id FROM listing_issues WHERE id = %s",
        (rows["alert"],),
    ).fetchone()
    assert found == (None, None)
