"""V2 (migration 0042; v2-0 CODE-PLAN T16): the five listing-health tenant tables as `app_rw` on
`mos_iso`. For each: tenant B never reads A's row, cannot insert a row carrying A's tenant, cannot
point a row of its own at A's parent, and its repository `get` of A's id is None; with no tenant
set, nothing is visible. A property test runs the scan check over random tenant pairs."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from psycopg import sql
from tests.integration import factories as f
from tests.integration.ops_support import TenantSeed, seed_tenant

Conn = psycopg.Connection[tuple[Any, ...]]

TABLES = (
    "listing_snapshots",
    "health_scans",
    "health_check_results",
    "health_issues",
    "optimization_versions",
)


def _rows(conn: Conn, side: TenantSeed) -> dict[str, uuid.UUID]:
    """One row per table in `side`'s tenant: a snapshot, a draft scan of its version, the scan's
    result and issue, and a proposed fix."""
    t = side.tenant_id
    snapshot = f.listing_snapshot(conn, t, side.account_id, listing_id=side.listing_id)
    scan = f.health_scan(conn, t, listing_id=side.listing_id, listing_version_id=side.version_id)
    return {
        "listing_snapshots": snapshot,
        "health_scans": scan,
        "health_check_results": f.health_check_result(conn, t, scan),
        "health_issues": f.health_issue(conn, t, scan),
        "optimization_versions": f.optimization_version(
            conn, t, side.listing_id, side.version_id, scan
        ),
    }


@pytest.fixture
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed, dict[str, Any]]:
    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    return a, b, _rows(admin_conn, a)


@contextmanager
def as_tenant(conn: Conn, tenant: uuid.UUID | None) -> Iterator[Conn]:
    """One transaction on the app_rw login, with `app.tenant_id` set when `tenant` is given,
    always rolled back."""
    with conn.transaction(force_rollback=True):
        if tenant is not None:
            conn.execute("SELECT set_config('app.tenant_id', %s, true)", [str(tenant)])
        yield conn


def _visible(conn: Conn, table: str, row: uuid.UUID) -> int:
    query = sql.SQL("SELECT count(*) FROM {} WHERE id = %s").format(sql.Identifier(table))
    found = conn.execute(query, [row]).fetchone()
    assert found is not None
    return int(found[0])


@pytest.mark.parametrize("table", TABLES)
def test_iso_other_tenant_reads_nothing(
    two: tuple[TenantSeed, TenantSeed, dict[str, Any]], app_conn: Conn, table: str
) -> None:
    a, b, rows = two
    with as_tenant(app_conn, a.tenant_id):
        assert _visible(app_conn, table, rows[table]) == 1
    with as_tenant(app_conn, b.tenant_id):
        assert _visible(app_conn, table, rows[table]) == 0
    with as_tenant(app_conn, None):
        total = sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(table))
        assert app_conn.execute(total).fetchone() == (0,)


@pytest.mark.parametrize("table", TABLES)
def test_iso_insert_with_another_tenant_refused(
    two: tuple[TenantSeed, TenantSeed, dict[str, Any]], app_conn: Conn, table: str
) -> None:
    """B copies A's row (A's tenant_id, a fresh id): RLS's WITH CHECK refuses it."""
    a, b, rows = two
    copy = sql.SQL(
        "INSERT INTO {t} SELECT (jsonb_populate_record(NULL::{t}, "
        "to_jsonb(r) || jsonb_build_object('id', gen_random_uuid()))).* FROM {t} r WHERE r.id = %s"
    ).format(t=sql.Identifier(table))
    with as_tenant(app_conn, b.tenant_id):
        # B cannot even read the source row, so the copy inserts nothing...
        app_conn.execute(copy, [rows[table]])
        assert _visible(app_conn, table, rows[table]) == 0
    # ...and an explicit row in A's tenant is refused outright
    with as_tenant(app_conn, b.tenant_id), pytest.raises(psycopg.errors.InsufficientPrivilege):
        f.listing_snapshot(app_conn, a.tenant_id, a.account_id)


def test_iso_parent_of_another_tenant_refused(
    two: tuple[TenantSeed, TenantSeed, dict[str, Any]], app_conn: Conn
) -> None:
    """B's own rows can never name A's account, listing, version, snapshot, scan or Inbox row:
    every reference is a composite (tenant_id, id) foreign key."""
    a, b, rows = two
    attempts: list[tuple[str, dict[str, Any]]] = [
        ("snapshot on A's account", {"fn": "snapshot", "account": a.account_id}),
        ("snapshot of A's listing", {"fn": "snapshot", "listing_id": a.listing_id}),
        ("scan of A's snapshot", {"fn": "scan", "snapshot_id": rows["listing_snapshots"]}),
        ("scan of A's version", {"fn": "scan_draft"}),
        ("result of A's scan", {"fn": "result"}),
        ("issue of A's scan", {"fn": "issue"}),
        ("fix from A's scan", {"fn": "fix"}),
    ]
    for label, attempt in attempts:
        with as_tenant(app_conn, b.tenant_id), pytest.raises(psycopg.errors.ForeignKeyViolation):
            kind = attempt["fn"]
            if kind == "snapshot":
                f.listing_snapshot(
                    app_conn,
                    b.tenant_id,
                    attempt.get("account", b.account_id),
                    **({"listing_id": attempt["listing_id"]} if "listing_id" in attempt else {}),
                )
            elif kind == "scan":
                f.health_scan(app_conn, b.tenant_id, snapshot_id=attempt["snapshot_id"])
            elif kind == "scan_draft":
                f.health_scan(
                    app_conn, b.tenant_id, listing_id=a.listing_id, listing_version_id=a.version_id
                )
            elif kind == "result":
                f.health_check_result(app_conn, b.tenant_id, rows["health_scans"])
            elif kind == "issue":
                f.health_issue(app_conn, b.tenant_id, rows["health_scans"])
            else:
                f.optimization_version(
                    app_conn, b.tenant_id, b.listing_id, b.version_id, rows["health_scans"]
                )
        assert label


@pytest.mark.usefixtures("iso_settings")
async def test_iso_repository_get_of_another_tenants_id(
    two: tuple[TenantSeed, TenantSeed, dict[str, Any]],
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, rows = two
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.listing_snapshots.get(rows["listing_snapshots"]) is None
        assert await uow.health_scans.get(rows["health_scans"]) is None
        assert await uow.optimization_versions.get(rows["optimization_versions"]) is None
        assert await uow.health_check_results.get_by_id(rows["health_check_results"]) is None
        assert await uow.health_issues.get_by_id(rows["health_issues"]) is None
    async with tenant_uow(a.tenant_id) as uow:
        assert await uow.health_scans.get(rows["health_scans"]) is not None


@pytest.mark.usefixtures("iso_settings")
async def test_iso_scan_write_through_another_tenants_unit_is_refused(
    two: tuple[TenantSeed, TenantSeed, dict[str, Any]],
) -> None:
    from app.db.guard import CrossTenantQueryError
    from app.repositories.listing_health import HealthScanRepository
    from app.repositories.uow import tenant_uow

    a, b, rows = two
    async with tenant_uow(b.tenant_id) as uow:
        foreign = HealthScanRepository(uow.session, a.tenant_id)
        with pytest.raises(CrossTenantQueryError):
            await foreign.add_finished(
                uuid.uuid4(),
                reason="manual",
                status="unavailable",
                snapshot_id=rows["listing_snapshots"],
            )


@settings(
    max_examples=10,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(order=st.permutations([0, 1, 2]))
def test_iso_scans_property_over_tenant_pairs(
    clean_tenants: None, admin_conn: Conn, app_conn: Conn, order: list[int]
) -> None:
    """Over any ordering of three tenants each holding a scan, a tenant sees exactly its own."""
    sides = [seed_tenant(admin_conn) for _ in range(3)]
    scans = {
        side.tenant_id: f.health_scan(
            admin_conn,
            side.tenant_id,
            listing_id=side.listing_id,
            listing_version_id=side.version_id,
        )
        for side in sides
    }
    for index in order:
        tenant = sides[index].tenant_id
        with as_tenant(app_conn, tenant):
            seen = {
                r[0]
                for r in app_conn.execute(
                    "SELECT id FROM health_scans WHERE id = ANY(%s)", [list(scans.values())]
                ).fetchall()
            }
        assert seen == {scans[tenant]}
