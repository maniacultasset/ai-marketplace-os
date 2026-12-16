"""v2-3 T10 (AC4, AC6, AC8; B5, B6): the scan service's reads as app_rw. Live scans are read
from `job_runs` (no scan row exists while queued or running); history is the finished rows,
newest first, a listing's page holding its snapshots' scans; reuse needs the same digest and
definitions; the scan spend counts `health_scan` jobs only; another tenant reads nothing."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from app.repositories.uow import tenant_uow
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, insert_job, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

TODAY = date(2026, 12, 7)
NOON = datetime(2026, 12, 7, 12, tzinfo=UTC)
LEASE = datetime(2099, 1, 1, tzinfo=UTC)
FAILED_REPORT = {"status": "failed", "error_code": "NOT_FOUND"}
SUMMARY: dict[str, Any] = {
    "report": {"band": "healthy"},
    "engine_version": "stub-1",
    "checks_version": 3,
    "band": "healthy",
    "coverage": Decimal("0.9"),
    "confidence": "high",
}


def _draft(jw: JobWorld, slug: str = "acme") -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant = jw.tenant(slug)
    account = f.marketplace_account(jw.conn, tenant, connected_by_user_id=jw.owner(slug))
    listing = f.listing(jw.conn, tenant, marketplace_account_id=account)
    version = f.version(jw.conn, tenant, listing, generated_by_user_id=jw.owner(slug))
    return tenant, account, listing, version


def _scan_job(
    jw: JobWorld,
    tenant: uuid.UUID,
    *,
    status: str = "queued",
    listing_id: uuid.UUID | None = None,
    version: uuid.UUID | None = None,
    snapshot: uuid.UUID | None = None,
    entity_type: str = "health_scan",
    **columns: object,
) -> tuple[uuid.UUID, uuid.UUID]:
    scan_id = uuid.uuid4()
    payload: dict[str, object] = {"scan_id": str(scan_id), "reason": "manual"}
    if status == "running":
        columns.setdefault("lease_expires_at", LEASE)
        columns.setdefault("started_at", NOON)
    if status in ("succeeded", "failed"):
        columns.setdefault("finished_at", NOON)
    if status == "failed":
        columns.setdefault("error_report_json", FAILED_REPORT)
    if version is not None:
        payload["listing_version_id"] = str(version)
    if snapshot is not None:
        payload["snapshot_id"] = str(snapshot)
    job = insert_job(
        jw.conn,
        tenant,
        kind="health_scan",
        entity_type=entity_type,
        entity_id=scan_id,
        listing_id=listing_id,
        status=status,
        payload_json=payload,
        **columns,
    )
    return scan_id, job


async def test_live_for_target_and_count_live(jobs_db: JobWorld) -> None:
    tenant, account, listing, version = _draft(jobs_db)
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account)
    other_snapshot = f.listing_snapshot(jobs_db.conn, tenant, account)
    draft_scan, _ = _scan_job(jobs_db, tenant, listing_id=listing, version=version)
    snap_scan, _ = _scan_job(jobs_db, tenant, snapshot=snapshot, status="running")
    _scan_job(jobs_db, tenant, snapshot=other_snapshot, status="succeeded")
    ended = f.listing_snapshot(jobs_db.conn, tenant, account)
    _scan_job(jobs_db, tenant, snapshot=ended, status="succeeded")
    _scan_job(jobs_db, tenant, entity_type="optimization_version", snapshot=other_snapshot)
    insert_job(
        jobs_db.conn, tenant, kind="listing_generate", entity_type="listing", listing_id=listing
    )
    new_version = f.version(
        jobs_db.conn, tenant, listing, generated_by_user_id=jobs_db.owner("acme")
    )
    async with tenant_uow(tenant) as uow:
        assert await uow.health_scans.live_for_target(listing_id=listing) == draft_scan
        assert new_version != version  # keyed on the listing: a newer version still finds it
        assert await uow.health_scans.live_for_target(snapshot_id=snapshot) == snap_scan
        assert await uow.health_scans.live_for_target(snapshot_id=uuid.uuid4()) is None
        assert await uow.health_scans.live_for_target(snapshot_id=ended) is None
        assert await uow.health_scans.count_live() == 3  # draft + snapshot + verify scan
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.health_scans.live_for_target(listing_id=listing) is None
        assert await uow.health_scans.count_live() == 0


async def test_get_view_queued_written_and_failed_without_row(jobs_db: JobWorld) -> None:
    tenant, account, listing, version = _draft(jobs_db)
    queued, _ = _scan_job(jobs_db, tenant, listing_id=listing, version=version)
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account)
    failed, _ = _scan_job(
        jobs_db,
        tenant,
        snapshot=snapshot,
        status="failed",
        error_code="NOT_FOUND",
    )
    done, done_job = _scan_job(jobs_db, tenant, snapshot=snapshot, status="succeeded")
    async with tenant_uow(tenant) as uow:
        await uow.health_scans.add_finished(
            done,
            reason="manual",
            status="succeeded",
            snapshot_id=snapshot,
            job_run_id=done_job,
            **SUMMARY,
        )
    async with tenant_uow(tenant) as uow:
        view = await uow.health_scans.get_view(queued)
        assert view is not None and view.status == "queued" and view.row is None
        assert view.listing_id == listing and view.listing_version_id == version
        view = await uow.health_scans.get_view(failed)
        assert view is not None and view.status == "failed" and view.error_code == "NOT_FOUND"
        assert view.snapshot_id == snapshot and view.listing_id is None
        view = await uow.health_scans.get_view(done)
        assert view is not None and view.status == "succeeded" and view.row is not None
        assert view.finished_at == view.row.created_at
        assert await uow.health_scans.get_view(uuid.uuid4()) is None
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.health_scans.get_view(queued) is None
        assert await uow.health_scans.get_view(done) is None


async def test_reusable_needs_digest_versions_recency_and_success(jobs_db: JobWorld) -> None:
    tenant, account, _listing, _version = _draft(jobs_db)
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account)
    digest = bytes(range(32))
    ok = f.health_scan(
        jobs_db.conn,
        tenant,
        snapshot_id=snapshot,
        status="succeeded",
        input_digest=digest,
        **{**SUMMARY, "report": Jsonb(SUMMARY["report"])},
    )
    f.health_scan(
        jobs_db.conn,
        tenant,
        snapshot_id=snapshot,
        status="failed",
        input_digest=digest,
        checks_version=3,
    )
    since = datetime.now(UTC) - timedelta(hours=24)
    async with tenant_uow(tenant) as uow:
        found = await uow.health_scans.reusable(digest, 3, "stub-1", since)
        assert found is not None and found.id == ok
        assert await uow.health_scans.reusable(digest, 4, "stub-1", since) is None
        assert await uow.health_scans.reusable(bytes(32), 3, "stub-1", since) is None
        # another engine's score is never reused (engine 0.11.0 pin safeguard)
        assert await uow.health_scans.reusable(digest, 3, "stub-2", since) is None
        later = datetime.now(UTC) + timedelta(minutes=5)
        assert await uow.health_scans.reusable(digest, 3, "stub-1", later) is None
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.health_scans.reusable(digest, 3, "stub-1", since) is None


async def test_page_is_finished_history_with_snapshot_scans(jobs_db: JobWorld) -> None:
    tenant, account, listing, version = _draft(jobs_db)
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account, listing_id=listing)
    ids = [
        f.health_scan(jobs_db.conn, tenant, listing_id=listing, listing_version_id=version)
        for _ in range(3)
    ] + [f.health_scan(jobs_db.conn, tenant, snapshot_id=snapshot) for _ in range(2)]
    _scan_job(jobs_db, tenant, listing_id=listing, version=version)  # live: not history
    seen: list[uuid.UUID] = []
    after = None
    async with tenant_uow(tenant) as uow:
        while True:
            rows, more = await uow.health_scans.page(listing_id=listing, after=after, limit=2)
            seen.extend(r.id for r in rows)
            if not more:
                break
            after = (rows[-1].created_at, rows[-1].id)
        snap_rows, _ = await uow.health_scans.page(snapshot_id=snapshot, limit=10)
    assert sorted(seen) == sorted(ids) and len(seen) == len(set(seen))
    assert {r.id for r in snap_rows} == set(ids[3:])
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.health_scans.page(listing_id=listing, limit=10) == ([], False)


async def test_latest_snapshot_of_listings(jobs_db: JobWorld) -> None:
    tenant, account, listing, _version = _draft(jobs_db)
    f.listing_snapshot(
        jobs_db.conn, tenant, account, listing_id=listing, fetched_at="2026-12-01T00:00:00Z"
    )
    newest = f.listing_snapshot(
        jobs_db.conn, tenant, account, listing_id=listing, fetched_at="2026-12-07T00:00:00Z"
    )
    async with tenant_uow(tenant) as uow:
        got = await uow.listing_snapshots.latest_for_listing(listing)
        assert got is not None and got.id == newest
        assert await uow.listing_snapshots.latest_for_listings([listing, uuid.uuid4()]) == {
            listing: got
        }
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.listing_snapshots.latest_for_listing(listing) is None


async def test_health_scan_spend_counts_scan_jobs_only(jobs_db: JobWorld) -> None:
    tenant, _account, _listing, _version = _draft(jobs_db)
    _, scan_job = _scan_job(
        jobs_db,
        tenant,
        snapshot=uuid.uuid4(),
        status="running",
        cost_reserved_usd=Decimal("0.005"),
    )
    generate = insert_job(
        jobs_db.conn,
        tenant,
        kind="listing_generate",
        entity_type="listing",
        listing_id=_listing,
        started_at=NOON,
        lease_expires_at=LEASE,
        status="running",
        cost_reserved_usd=Decimal("0.2"),
    )
    for job in (scan_job, generate):
        f.agent_run(
            jobs_db.conn,
            tenant,
            job_id=job,
            agent_name="health",
            trigger="evaluate",
            cost_usd=Decimal("0.003"),
            started_at=NOON,
        )
    async with tenant_uow(tenant) as uow:
        assert await uow.budget.health_scan_spend(TODAY) == Decimal("0.008")
        assert await uow.budget.health_scan_spend(date(2026, 12, 8)) == Decimal("0")
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.budget.health_scan_spend(TODAY) == Decimal("0")
