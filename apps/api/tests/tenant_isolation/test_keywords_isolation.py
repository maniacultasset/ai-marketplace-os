"""v2-6 (Week 2; AC11, AC17) [DB]: the keyword reads, the apply, the store hook and the keyword-set
repository across tenants, as `app_rw` through `tenant_uow` on `mos_iso`. Tenant B never reads A's
keyword sets (latest, by id or by scan); B's reads and apply naming A's listing are 404
with no version written; B's apply naming A's set on B's own listing is 422 (the set is not that
listing's); B's store hook copying A's scan finds nothing; a set naming A's listing cannot be
inserted under B. The raw-SQL layer is `test_rls_raw_sql.py` (the table is in its
`TENANT_COLUMN` registry)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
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
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed, dict[str, Any]]:
    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    keyword_set = f.listing_keyword_set(admin_conn, a.tenant_id, a.listing_id, a.version_id)
    scan = admin_conn.execute(
        "SELECT scan_id FROM listing_keyword_sets WHERE id = %s", (keyword_set,)
    ).fetchone()
    assert scan is not None
    return a, b, {"set": keyword_set, "scan": scan[0]}


async def test_iso_repositories_never_cross_tenants(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]]
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, rows = two
    async with tenant_uow(a.tenant_id) as uow:
        assert (await uow.keyword_sets.latest(a.listing_id)) is not None
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.keyword_sets.get(rows["set"]) is None
        assert await uow.keyword_sets.latest(a.listing_id) is None
        assert await uow.keyword_sets.for_scan(rows["scan"]) is None


async def test_iso_read_and_apply_of_another_tenants_listing_are_404(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    from app.core.errors import NotFoundError
    from app.repositories.uow import tenant_uow
    from app.services.market_data.keywords import apply_terms
    from app.services.market_data.views import keywords_view

    a, b, rows = two
    before = admin_conn.execute(
        "SELECT count(*) FROM listing_versions WHERE listing_id = %s", (a.listing_id,)
    ).fetchone()
    with pytest.raises(NotFoundError):
        async with tenant_uow(b.tenant_id) as uow:
            await keywords_view(uow, a.listing_id)
    with pytest.raises(NotFoundError):
        async with tenant_uow(b.tenant_id) as uow:
            await apply_terms(
                uow, _principal(b), a.listing_id, keyword_set_id=rows["set"],
                based_on_version_id=a.version_id, terms=["linen shirt"],
            )  # fmt: skip
    after = admin_conn.execute(
        "SELECT count(*) FROM listing_versions WHERE listing_id = %s", (a.listing_id,)
    ).fetchone()
    assert before == after


async def test_iso_another_tenants_set_on_my_listing_is_refused(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    import psycopg
    from app.core.errors import InputError
    from app.repositories.uow import tenant_uow
    from app.services.market_data.keywords import apply_terms
    from mkos_schemas.codes import ErrorCode

    a, b, rows = two
    # B's listing is drafted (past `created`, with a current version), so the edit gate passes
    # and the apply reaches the set lookup: A's set id is looked up under B's tenant
    with admin_conn.transaction():
        admin_conn.execute("SET LOCAL session_replication_role = replica")
        admin_conn.execute(
            "UPDATE listings SET status = 'needs_review', current_version_id = %s WHERE id = %s",
            (b.version_id, b.listing_id),
        )
    count = "SELECT count(*) FROM listing_versions WHERE listing_id = %s"
    before = admin_conn.execute(count, (b.listing_id,)).fetchone()
    with pytest.raises(InputError) as refused:
        async with tenant_uow(b.tenant_id) as uow:
            await apply_terms(
                uow, _principal(b), b.listing_id, keyword_set_id=rows["set"],
                based_on_version_id=b.version_id, terms=["linen shirt"],
            )  # fmt: skip
    assert refused.value.code is ErrorCode.VALIDATION_FAILED
    assert refused.value.field == "keyword_set_id"
    assert admin_conn.execute(count, (b.listing_id,)).fetchone() == before
    # a set naming A's listing cannot be written under B (composite tenant FKs)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        f.listing_keyword_set(admin_conn, b.tenant_id, a.listing_id, a.version_id)
    admin_conn.rollback()


async def test_iso_the_store_hook_never_copies_another_tenants_set(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow
    from app.services.listing_health.keyword_store import KeywordTarget, copy_keyword_set

    _a, b, rows = two
    target = KeywordTarget(b.listing_id, b.version_id, None)
    async with tenant_uow(b.tenant_id) as uow:
        assert not await copy_keyword_set(uow, uuid.uuid4(), target, rows["scan"])
    count = admin_conn.execute(
        "SELECT count(*) FROM listing_keyword_sets WHERE tenant_id = %s", (b.tenant_id,)
    ).fetchone()
    assert count == (0,)
