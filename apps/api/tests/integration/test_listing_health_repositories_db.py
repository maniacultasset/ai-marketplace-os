"""V2 (0042; v2-0 CODE-PLAN T15): the listing-health repositories as app_rw, against a committed
world: a round trip per table, the scan write idempotent on its id, the definitions reader, and
another tenant's rows invisible."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from app.db.models.listing_health import HealthCheckResult, HealthIssue, ListingSnapshot
from app.repositories.uow import tenant_uow

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


def _draft(jw: JobWorld, slug: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant = jw.tenant(slug)
    account = f.marketplace_account(jw.conn, tenant, connected_by_user_id=jw.owner(slug))
    listing = f.listing(jw.conn, tenant, marketplace_account_id=account)
    version = f.version(jw.conn, tenant, listing, generated_by_user_id=jw.owner(slug))
    return tenant, account, listing, version


async def test_scan_written_once_per_id(jobs_db: JobWorld) -> None:
    tenant, _account, listing, version = _draft(jobs_db, "acme")
    scan_id = uuid.uuid4()
    for _ in range(2):
        async with tenant_uow(tenant) as uow:
            got = await uow.health_scans.add_finished(
                scan_id,
                reason="manual",
                status="unavailable",
                listing_id=listing,
                listing_version_id=version,
            )
            assert got == scan_id
    async with tenant_uow(tenant) as uow:
        row = await uow.health_scans.get(scan_id)
        assert row is not None
        assert (row.status, row.listing_version_id, row.report) == ("unavailable", version, None)
    count = jobs_db.conn.execute(
        "SELECT count(*) FROM health_scans WHERE id = %s", (scan_id,)
    ).fetchone()
    assert count == (1,)
    # another tenant sees nothing
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.health_scans.get(scan_id) is None


async def test_snapshot_results_and_issues_round_trip(jobs_db: JobWorld) -> None:
    tenant, account, _listing, _version = _draft(jobs_db, "acme")
    async with tenant_uow(tenant) as uow:
        snapshot = await uow.listing_snapshots.add(
            ListingSnapshot(
                marketplace_account_id=account,
                marketplace="amazon",
                seller_sku="SKU-RT-1",
                origin="status_sync",
                content={"title": "शुद्ध सूती कुर्ता"},
                content_digest=bytes(32),
                fetched_at=datetime(2026, 12, 7, 4, 30, tzinfo=UTC),
            )
        )
        snapshot_id = snapshot.id
        scan_id = await uow.health_scans.add_finished(
            uuid.uuid4(),
            reason="monitor",
            status="succeeded",
            snapshot_id=snapshot_id,
            engine_version="health-1.0",
            checks_version=1,
            band="needs_work",
            coverage=Decimal("0.9"),
            confidence="high",
            score=Decimal("71.5"),
            report={"band": "needs_work"},
        )
        await uow.health_check_results.add_many(
            [
                HealthCheckResult(
                    scan_id=scan_id,
                    check_id="T01",
                    dimension="T",
                    result="score",
                    score=85,
                    status="pass",
                    source="code",
                    evidence=[],
                ),
                HealthCheckResult(
                    scan_id=scan_id,
                    check_id="C01",
                    dimension="C",
                    result="no_data",
                    source="code",
                    evidence=[],
                ),
            ]
        )
        await uow.health_issues.add_many(
            [
                HealthIssue(
                    scan_id=scan_id,
                    issue_key="t01.title_short",
                    check_ids=["T01"],
                    severity="medium",
                    impact=Decimal("0.4"),
                    confidence=Decimal("0.7"),
                    effort=1,
                    priority=Decimal("0.28"),
                    label="content_quality",
                    recommendation="Name the fabric in the title.",
                )
            ]
        )
    async with tenant_uow(tenant) as uow:
        read = await uow.listing_snapshots.get(snapshot_id)
        assert read is not None and read.content == {"title": "शुद्ध सूती कुर्ता"}
        scan = await uow.health_scans.get(scan_id)
        assert scan is not None and scan.snapshot_id == snapshot_id and scan.listing_id is None
    issue = jobs_db.conn.execute(
        "SELECT approval_required, status FROM health_issues WHERE scan_id = %s", (scan_id,)
    ).fetchone()
    assert issue == (True, "open")
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.listing_snapshots.get(snapshot_id) is None


async def test_definitions_reader_returns_the_current_version(jobs_db: JobWorld) -> None:
    category = f"cat_{uuid.uuid4().hex[:10]}"
    conn = jobs_db.conn
    for version, current in ((1, False), (2, True)):
        f.insert(
            conn,
            "evaluation_dimensions",
            marketplace="amazon",
            category=category,
            checks_version=version,
            dimension="T",
            name="Title",
            weight="15.4",
            effective_from="2026-12-07T00:00:00Z",
            is_current=current,
        )
        f.insert(
            conn,
            "evaluation_checks",
            marketplace="amazon",
            category=category,
            checks_version=version,
            check_id="T07",
            dimension="T",
            name="No restricted claims",
            weight="12.5",
            check_type="code_judge",
            hard_gate=False,
            owner_check_id="C03",
            required_inputs=["content.title"],
            effective_from="2026-12-07T00:00:00Z",
            is_current=current,
        )
    async with tenant_uow(jobs_db.tenant("acme")) as uow:
        found = await uow.evaluation_defs.current("amazon", category)
        assert await uow.evaluation_defs.current("flipkart", category) is None
    assert found is not None and found.checks_version == 2
    (check,) = found.checks
    assert (check.check_id, check.owner_check, check.required_inputs) == (
        "T07",
        "C03",
        ["content.title"],
    )
    assert [d.dimension for d in found.dimensions] == ["T"]
