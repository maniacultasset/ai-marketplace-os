"""v2-5 W2-B T36 (AC5, AC18; adopt clause): Bring into Kuinn across tenants, as `app_rw`
through `tenant_uow` on `mos_iso`. Tenant B adopting A's snapshot is `NOT_FOUND` with no product,
listing, version, item, job or audit row written in either tenant; A's adopted listing reads as
not adopted (and not there) under B."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from psycopg.types.json import Jsonb
from tests.integration import factories as f
from tests.integration.ops_support import TenantSeed, seed_tenant

from .conftest import Conn

pytestmark = pytest.mark.tenant_isolation
TABLES = ("products", "listings", "listing_versions", "listing_items", "job_runs", "audit_log")


def _counts(conn: Conn, tenant: uuid.UUID) -> tuple[int, ...]:
    out: list[int] = []
    for table in TABLES:
        row: Any = conn.execute(
            f"SELECT count(*) FROM {table} WHERE tenant_id = %s", [tenant]  # noqa: S608
        ).fetchone()
        out.append(int(row[0]))
    return tuple(out)


@pytest.fixture
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed, uuid.UUID]:
    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    # `mos_iso` starts with no templates: one current T-shirt template, so the read's product
    # type maps exactly one category (the adopt rule), as on the seeded `mos_test`
    admin_conn.execute(
        "INSERT INTO category_templates (marketplace, category, version, is_current, "
        "product_type, source, attributes) VALUES ('amazon', 'tshirts', 1, true, 'SHIRT', "
        "'manual', %s) ON CONFLICT DO NOTHING",
        [Jsonb({"required_attributes": [], "optional_attributes": [], "specs": {}})],
    )
    snapshot = f.listing_snapshot(
        admin_conn,
        a.tenant_id,
        a.account_id,
        product_type="SHIRT",
        origin="catalog_import",
        content={"title": "T", "bullets": ["b"], "description": "d"},
    )
    return a, b, snapshot


async def test_iso_b_adopting_a_snapshot_of_a_is_not_found(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, uuid.UUID], admin_conn: Conn
) -> None:
    from app.core.errors import NotFoundError
    from app.core.rbac import Principal
    from app.repositories.uow import tenant_uow
    from app.services.health_adopt import adopt_snapshot

    a, b, snapshot = two
    before = _counts(admin_conn, a.tenant_id), _counts(admin_conn, b.tenant_id)
    principal = Principal(b.user_id, b.tenant_id, "owner", "owner@b.example", "jti")
    with pytest.raises(NotFoundError):
        async with tenant_uow(b.tenant_id, user_id=b.user_id) as uow:
            await adopt_snapshot(uow, principal, snapshot)
    assert (_counts(admin_conn, a.tenant_id), _counts(admin_conn, b.tenant_id)) == before


async def test_iso_an_adopted_listing_of_a_is_invisible_to_b(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, uuid.UUID], admin_conn: Conn
) -> None:
    from app.core.rbac import Principal
    from app.repositories.uow import tenant_uow
    from app.services.health_adopt import adopt_snapshot

    a, b, snapshot = two
    principal = Principal(a.user_id, a.tenant_id, "owner", "owner@a.example", "jti")
    async with tenant_uow(a.tenant_id, user_id=a.user_id) as uow:
        status, out = await adopt_snapshot(uow, principal, snapshot)
    assert status == 201
    listing_id = uuid.UUID(out["listing_id"])
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.listings.get(listing_id) is None
        assert await uow.listings.import_rooted(listing_id) is False
        found: Any = await uow.listing_items.listing_ids_by_sku(a.account_id, ["any"])
        assert found == {}
