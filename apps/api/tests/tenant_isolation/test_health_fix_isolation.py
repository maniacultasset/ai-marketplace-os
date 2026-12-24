"""v2-5 T36 (AC18; fix, read and verify clauses): fixes across tenants, as `app_rw` through
`tenant_uow` on `mos_iso`. Tenant B never reads, moves, drafts or verifies A's fix; a fix request
naming A's scan under B is 404 with no row and no job; A's fix cannot be drafted onto B's version
(the composite foreign keys). Bulk (W2-C): a bulk fix under B naming A's scan answers that item
`NOT_FOUND` and writes nothing. Rollback (DOC 2.13): a rollback under B naming A's fix is 404 and
writes nothing, and B reads none of A's rollbacks. The adopt clause is W2-B's."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from tests.integration import factories as f
from tests.integration.ops_support import TenantSeed, seed_tenant

from .conftest import Conn

pytestmark = pytest.mark.tenant_isolation
AT = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


@pytest.fixture
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed, dict[str, Any]]:
    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    t = a.tenant_id
    scan = f.health_scan(
        admin_conn, t, listing_id=a.listing_id, listing_version_id=a.version_id,
        status="succeeded", engine_version="e", checks_version=1, band="needs_work",
        coverage="0.5", confidence="medium", input_digest=bytes(32),
        report={"issues": []},
    )  # fmt: skip
    fix = f.optimization_version(admin_conn, t, a.listing_id, a.version_id, scan)
    return a, b, {"scan": scan, "fix": fix}


async def test_iso_fix_reads_and_writes_never_cross_tenants(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, rows = two
    fix = rows["fix"]
    async with tenant_uow(a.tenant_id) as uow:
        assert await uow.optimization_versions.get(fix) is not None
        assert await uow.optimization_versions.open_for_listing(a.listing_id) is not None
    async with tenant_uow(b.tenant_id) as uow:
        repo = uow.optimization_versions
        assert await repo.get(fix) is None
        assert await repo.open_for_listing(a.listing_id) is None
        assert await repo.page(listing_id=a.listing_id) == ([], False)
        assert not await repo.move(fix, from_states=["proposed"], to="rejected", at=AT)
        assert not await repo.set_after(fix, b.version_id, bytes(32), None)
        assert not await repo.set_verify_scan(fix, rows["scan"])
        assert await uow.health_scans.live_for_fix(fix) is None
        # the batched fix-list reads (fix round 1, F5) see none of A's rows
        assert await uow.health_scans.scores([rows["scan"]]) == {}
        assert await uow.listing_issues.keys_with_code([a.listing_id], "FIX_VERIFY_FAILED") == []
        assert await uow.listing_versions.get_many([a.version_id]) == {}
    state = admin_conn.execute(
        "SELECT state, after_version_id FROM optimization_versions WHERE id = %s", [fix]
    ).fetchone()
    assert state == ("proposed", None)


async def test_iso_hooks_under_b_never_move_as_fix(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow
    from app.services.listing_health import fixes, verify

    a, b, rows = two
    async with tenant_uow(b.tenant_id) as uow:
        for hook in (fixes.on_approved, fixes.on_rejected, fixes.on_published):
            assert await hook(uow, a.listing_id, a.version_id) is False
        await verify.on_verify_scan_terminal(uow, rows["fix"], None, AT)
        assert await verify.on_sync(
            uow, listing_id=a.listing_id, account_id=a.account_id, marketplace="amazon",
            items=[], now=AT,
        ) == set()  # fmt: skip
    state = admin_conn.execute(
        "SELECT state FROM optimization_versions WHERE id = %s", [rows["fix"]]
    ).fetchone()
    assert state == ("proposed",)


async def test_iso_fix_request_naming_as_scan_under_b_is_404(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    from app.core.errors import NotFoundError
    from app.core.rbac import Principal
    from app.repositories.uow import tenant_uow
    from app.services.health_fix_requests import request_fix

    _a, b, rows = two
    principal = Principal(b.user_id, b.tenant_id, "owner", "owner@b.example", "jti")
    with pytest.raises(NotFoundError):
        async with tenant_uow(b.tenant_id, user_id=b.user_id) as uow:
            await request_fix(
                uow, principal, f"k-{uuid.uuid4()}", rows["scan"], None, available=True
            )
    for table in ("optimization_versions", "job_runs"):
        found = admin_conn.execute(
            f"SELECT count(*) FROM {table} WHERE tenant_id = %s",  # noqa: S608
            [b.tenant_id],
        ).fetchone()
        assert found == (0,), table


async def test_iso_as_fix_cannot_be_drafted_onto_bs_version(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]]
) -> None:
    from app.core.errors import DomainError
    from app.repositories.uow import tenant_uow
    from sqlalchemy.exc import DBAPIError

    a, b, rows = two
    with pytest.raises((DomainError, DBAPIError)):
        async with tenant_uow(a.tenant_id) as uow:
            await uow.optimization_versions.set_after(rows["fix"], b.version_id, bytes(32), None)


async def test_iso_bulk_fix_naming_as_scan_under_b_is_that_items_not_found(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    """v2-5 W2-C T36: the item answers NOT_FOUND inside the batch; B writes no fix and no job."""
    from app.core.rbac import Principal
    from app.repositories.uow import tenant_uow
    from app.services.health_fix_requests import FixItemIn, request_fixes
    from mkos_schemas.codes import ErrorCode

    _a, b, rows = two
    principal = Principal(b.user_id, b.tenant_id, "owner", "owner@b.example", "jti")
    async with tenant_uow(b.tenant_id, user_id=b.user_id) as uow:
        body, accepted = await request_fixes(
            uow,
            principal,
            f"k-{uuid.uuid4()}",
            [FixItemIn(rows["scan"]), FixItemIn(uuid.uuid4())],
            available=True,
        )
    assert accepted == []
    assert [d["error_code"] for d in body["data"]] == [ErrorCode.NOT_FOUND, ErrorCode.NOT_FOUND]
    for table in ("optimization_versions", "job_runs"):
        found = admin_conn.execute(
            f"SELECT count(*) FROM {table} WHERE tenant_id = %s",  # noqa: S608
            [b.tenant_id],
        ).fetchone()
        assert found == (0,), table


def _sent(admin_conn: Conn, a: TenantSeed, rows: dict[str, Any]) -> uuid.UUID:
    """A fix of A proved live, which `rows["fix"]` (still `proposed`) rolls back. The state guard
    refuses a fix inserted past `proposed`, so this test row is written with triggers off."""
    t = a.tenant_id
    with admin_conn.transaction():
        admin_conn.execute("SET LOCAL session_replication_role = replica")
        fix = f.optimization_version(
            admin_conn, t, a.listing_id, a.version_id, rows["scan"],
            after_version_id=a.version_id, after_digest=bytes(32), state="verified_live",
            approved_at=AT, published_at=AT, verified_at=AT,
        )  # fmt: skip
    f.fix_event(
        admin_conn, t, rows["fix"], a.listing_id, kind="request", prior_status="published",
        reason_code="rollback", version_id=a.version_id,
    )  # fmt: skip
    return fix


async def test_iso_rollback_naming_as_fix_under_b_is_404_and_writes_nothing(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    from app.core.errors import NotFoundError
    from app.core.rbac import Principal
    from app.repositories.uow import tenant_uow
    from app.services.health_fix_rollback import find_scan, request_rollback

    a, b, rows = two
    fix = _sent(admin_conn, a, rows)
    assert await find_scan(b.tenant_id, fix) is None
    principal = Principal(b.user_id, b.tenant_id, "owner", "owner@b.example", "jti")
    for available in (True, False):  # the same answer whatever the switch says
        with pytest.raises(NotFoundError):
            async with tenant_uow(b.tenant_id, user_id=b.user_id) as uow:
                await request_rollback(
                    uow, principal, f"k-{uuid.uuid4()}", fix, rows["scan"], available=available
                )
    for table in ("optimization_versions", "job_runs", "fix_events"):
        found = admin_conn.execute(
            f"SELECT count(*) FROM {table} WHERE tenant_id = %s",  # noqa: S608
            [b.tenant_id],
        ).fetchone()
        assert found == (0,), table
    state = admin_conn.execute(
        "SELECT state FROM optimization_versions WHERE id = %s", [fix]
    ).fetchone()
    assert state == ("verified_live",)


async def test_iso_rollback_reads_never_cross_tenants(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow
    from app.services.listing_health.fix_rollback import undone_fix

    a, b, rows = two
    fix = _sent(admin_conn, a, rows)
    async with tenant_uow(a.tenant_id) as uow:
        back, version = rows["fix"], a.version_id
        assert await uow.fix_events.rollbacks_for([a.listing_id]) == [(back, version)]
        assert await uow.optimization_versions.ids_by_after_version([version]) == {version: fix}
        assert await uow.optimization_versions.sent_ids([fix, back]) == {fix}
        undone = await undone_fix(uow, back)
        assert undone is not None and undone.id == fix
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.fix_events.rollbacks_for([a.listing_id]) == []
        assert await uow.optimization_versions.ids_by_after_version([a.version_id]) == {}
        assert await uow.optimization_versions.sent_ids([fix, back]) == set()
        assert await undone_fix(uow, back) is None
