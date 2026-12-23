"""v2-3 T28 (AC15, scan clauses): the scan service's reads and writes across tenants, as `app_rw`
through `tenant_uow` on `mos_iso`. Tenant B never reads A's scans (`get`, `get_view`, `page`,
`reusable`, `live_for_target`), results or issues, A's latest snapshot, A's open Inbox
field/codes or A's scan spend; `request_scans` naming A's snapshot or listing under B is 404
with no job; a mirror for A's listing written under B is refused. A property test runs `page`
over random tenant pairs. The listing-read clause is the creation gate's (M5-01)."""

from __future__ import annotations

import types
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from tests.integration import factories as f
from tests.integration.ops_support import TenantSeed, seed_tenant

from .conftest import Conn

pytestmark = pytest.mark.tenant_isolation


@pytest.fixture
def two(clean_tenants: None, admin_conn: Conn) -> tuple[TenantSeed, TenantSeed, dict[str, Any]]:
    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    t = a.tenant_id
    snapshot = f.listing_snapshot(admin_conn, t, a.account_id, listing_id=a.listing_id)
    digest = bytes(range(32))
    scan = f.health_scan(admin_conn, t, snapshot_id=snapshot, input_digest=digest)
    job = f.insert(admin_conn, "job_runs", tenant_id=t, kind="health_scan",
                   entity_type="health_scan", entity_id=uuid.uuid4(), queue="scan",
                   correlation_id=uuid.uuid4(),
                   payload_json={"scan_id": str(uuid.uuid4()), "snapshot_id": str(snapshot),
                                 "reason": "manual"})  # fmt: skip
    f.health_check_result(admin_conn, t, scan)
    f.health_issue(admin_conn, t, scan)
    f.listing_issue(admin_conn, t, a.listing_id)
    return a, b, {"snapshot": snapshot, "scan": scan, "digest": digest, "job": job}


async def test_iso_scan_reads_never_cross_tenants(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]]
) -> None:
    from app.repositories.uow import tenant_uow

    a, b, rows = two
    since = datetime.now(UTC) - timedelta(days=1)
    async with tenant_uow(a.tenant_id) as uow:
        assert await uow.health_scans.get_view(rows["scan"]) is not None
        assert await uow.health_scans.live_for_target(snapshot_id=rows["snapshot"]) is not None
        assert (await uow.health_scans.page(listing_id=a.listing_id, limit=10))[0]
        assert await uow.listing_snapshots.latest_for_listing(a.listing_id) is not None
        assert await uow.listing_issues.open_field_codes(a.listing_id, ("health",))
        assert await uow.listing_issues.open_live_severities(a.listing_id, ("rules_engine",))
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.health_scans.get(rows["scan"]) is None
        assert await uow.health_scans.get_view(rows["scan"]) is None
        assert await uow.health_scans.live_for_target(snapshot_id=rows["snapshot"]) is None
        assert await uow.health_scans.count_live() == 0
        assert await uow.health_scans.page(listing_id=a.listing_id, limit=10) == ([], False)
        assert await uow.health_scans.page(snapshot_id=rows["snapshot"], limit=10) == ([], False)
        assert await uow.health_scans.reusable(rows["digest"], 1, "health-1.0", since) is None
        assert await uow.health_check_results.for_scan(rows["scan"]) == []
        assert await uow.health_issues.for_scan(rows["scan"]) == []
        assert await uow.listing_snapshots.latest_for_listings([a.listing_id]) == {}
        assert await uow.listing_issues.open_field_codes(a.listing_id, ("health",)) == set()
        live = await uow.listing_issues.open_live_severities(a.listing_id, ("rules_engine",))
        assert live == set()
        assert await uow.budget.health_scan_spend(datetime.now(UTC).date()) == Decimal("0")


async def test_iso_request_scans_with_another_tenants_ids_is_404(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    from app.core.errors import NotFoundError
    from app.repositories.uow import tenant_uow
    from app.services.listing_health.scans import ScanTargetIn, request_scans

    a, b, rows = two
    for target in (
        ScanTargetIn(snapshot_id=rows["snapshot"]),
        ScanTargetIn(listing_id=a.listing_id),
    ):
        with pytest.raises(NotFoundError):
            async with tenant_uow(b.tenant_id) as uow:
                await request_scans(
                    uow, [target], user_id=None, reservation=Decimal("0.005"),
                    tenant_cap=Decimal("0.5"),
                )  # fmt: skip
    found = admin_conn.execute(
        "SELECT count(*) FROM job_runs WHERE tenant_id = %s", [b.tenant_id]
    ).fetchone()
    assert found == (0,)


async def test_iso_refresh_target_never_crosses_tenants(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    """W1 audit P0-3 (the staff snapshot refresh): A's published listing resolves to its own
    latest snapshot under A; under B the same listing id is 404, like a missing one."""
    from app.core.errors import NotFoundError
    from app.repositories.uow import tenant_uow
    from app.services.listing_health.scans import ScanTargetIn, refresh_target

    a, b, rows = two
    with admin_conn.transaction():
        admin_conn.execute("SET LOCAL session_replication_role = replica")
        admin_conn.execute(
            "UPDATE listings SET status = 'published', current_version_id = %s,"
            " published_version_id = %s, first_published_at = now(), last_published_at = now(),"
            " marketplace_state = 'processing' WHERE id = %s",
            [a.version_id, a.version_id, a.listing_id],
        )
    async with tenant_uow(a.tenant_id) as uow:
        assert await refresh_target(uow, a.listing_id) == ScanTargetIn(snapshot_id=rows["snapshot"])
    with pytest.raises(NotFoundError):
        async with tenant_uow(b.tenant_id) as uow:
            await refresh_target(uow, a.listing_id)


async def test_iso_mirror_for_another_tenants_listing_is_refused(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    from app.core.errors import ConflictError
    from app.repositories.listing_issues import NewIssue
    from app.repositories.uow import tenant_uow
    from app.services.listing_health.mirror import MirrorPlan, apply_mirror

    a, b, _rows = two
    key = "health|content.title|HEALTH_CONTENT_WEAK|check:T02"
    row = NewIssue(
        listing_id=a.listing_id, marketplace="amazon", source="health",
        field_path="content.title", error_code="HEALTH_CONTENT_WEAK", error_class="unknown",
        retry_class="ai_correct", severity="error", message="Title reads well", dedupe_key=key,
    )  # fmt: skip
    plan = MirrorPlan(applies=True, rows={key: row}, link={"t02:a": key})
    listing = types.SimpleNamespace(id=a.listing_id, marketplace="amazon")
    with pytest.raises(ConflictError, match="fk_listing_issues_listing_id"):
        async with tenant_uow(b.tenant_id) as uow:
            await apply_mirror(uow, listing, plan)
    found = admin_conn.execute(
        "SELECT count(*) FROM listing_issues WHERE listing_id = %s AND source = 'health'",
        [a.listing_id],
    ).fetchone()
    assert found == (0,)


@settings(
    max_examples=8, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(n=st.integers(min_value=1, max_value=3))
async def test_iso_page_property_over_tenant_pairs(
    iso_settings: None, clean_tenants: None, admin_conn: Conn, n: int
) -> None:
    from app.repositories.uow import tenant_uow

    a, b = seed_tenant(admin_conn), seed_tenant(admin_conn)
    snapshot = f.listing_snapshot(admin_conn, a.tenant_id, a.account_id, listing_id=a.listing_id)
    for _ in range(n):
        f.health_scan(admin_conn, a.tenant_id, snapshot_id=snapshot)
    async with tenant_uow(a.tenant_id) as uow:
        rows, _ = await uow.health_scans.page(listing_id=a.listing_id, limit=50)
        assert len(rows) == n
    async with tenant_uow(b.tenant_id) as uow:
        assert await uow.health_scans.page(listing_id=a.listing_id, limit=50) == ([], False)


async def test_iso_draft_scan_inputs_never_cross_tenants(
    iso_settings: None, two: tuple[TenantSeed, TenantSeed, dict[str, Any]], admin_conn: Conn
) -> None:
    """T17a draft half: B naming A's listing and version reads nothing (the job then fails
    `NOT_FOUND`); A reads its own draft."""
    from app.repositories.uow import tenant_uow
    from app.services.listing_health.inputs import draft_scan_inputs

    a, b, _rows = two
    content = {
        "content": {"title": "Kurta", "bullets": ["Soft"], "description": "A kurta."},
        "attributes": {"color": "Navy"},
    }
    version = f.version(admin_conn, a.tenant_id, a.listing_id, content_json=content)
    async with tenant_uow(a.tenant_id) as uow:
        mine = await draft_scan_inputs(uow, a.listing_id, version)
        assert mine is not None and mine.ref.listing_version_id == version
    async with tenant_uow(b.tenant_id) as uow:
        assert await draft_scan_inputs(uow, a.listing_id, version) is None
