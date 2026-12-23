"""v2-3 T19 (AC7; D8, D10, D25, CD5): asking for scans, as app_rw. Targets resolve tenant-scoped
(a listing to its latest snapshot while that is what a fix starts from, else its current version); a live scan is returned, not queued
again; a listing and its own snapshot in one request share one job; a foreign id is 404 with
nothing written; more than 200 targets is 422 before any read; the tenant's scan spend at its cap
and a live backlog past 200 are 429 with no job; no scan row is ever written at request time;
two concurrent requests for one snapshot queue one job."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.core.errors import InputError, NotFoundError
from app.repositories.uow import tenant_uow
from app.services.budget import BudgetExceededError
from app.services.listing_health.fixes import on_rejected
from app.services.listing_health.scans import ScanTargetIn, request_scans
from mkos_schemas.codes import ErrorCode

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, insert_job, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

RESERVATION = Decimal("0.005")
CAP = Decimal("0.50")
NOW = datetime.now(UTC)


async def _ask(tenant: uuid.UUID, *targets: ScanTargetIn) -> list[dict[str, Any]]:
    async with tenant_uow(tenant) as uow:
        return await request_scans(
            uow, list(targets), user_id=None, reservation=RESERVATION, tenant_cap=CAP, now=NOW
        )


def _jobs(jw: JobWorld, tenant: uuid.UUID) -> list[tuple[Any, ...]]:
    rows = jw.conn.execute(
        "SELECT entity_id, listing_id, payload_json, queue FROM job_runs"
        " WHERE tenant_id = %s AND kind = 'health_scan' ORDER BY queued_at",
        [tenant],
    ).fetchall()
    return [tuple(r) for r in rows]


def _scans(jw: JobWorld) -> int:
    row = jw.conn.execute("SELECT count(*) FROM health_scans").fetchone()
    assert row is not None
    return int(row[0])


def _world(jw: JobWorld) -> tuple[uuid.UUID, uuid.UUID]:
    tenant = jw.tenant("acme")
    return tenant, f.marketplace_account(jw.conn, tenant, connected_by_user_id=jw.owner("acme"))


async def test_snapshot_and_draft_targets_queue_jobs_only(jobs_db: JobWorld) -> None:
    tenant, account = _world(jobs_db)
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account)
    draft = f.listing(jobs_db.conn, tenant, marketplace_account_id=account)
    version = f.version(jobs_db.conn, tenant, draft, generated_by_user_id=jobs_db.owner("acme"))
    jobs_db.conn.execute(
        "UPDATE listings SET current_version_id = %s WHERE id = %s", [version, draft]
    )
    got = await _ask(tenant, ScanTargetIn(snapshot_id=snapshot), ScanTargetIn(listing_id=draft))
    assert [g["status"] for g in got] == ["queued", "queued"]
    assert [g["reason"] for g in got] == ["bulk", "bulk"]
    assert got[0]["snapshot_id"] == str(snapshot) and got[0]["listing_id"] is None
    assert (got[1]["listing_id"], got[1]["listing_version_id"]) == (str(draft), str(version))
    jobs = {str(j[0]): j for j in _jobs(jobs_db, tenant)}
    snap_job, draft_job = jobs[got[0]["id"]], jobs[got[1]["id"]]
    assert snap_job[1] is None and snap_job[2]["snapshot_id"] == str(snapshot)
    assert draft_job[1] == draft and draft_job[2]["listing_version_id"] == str(version)
    assert snap_job[3] == "scan" and draft_job[3] == "scan"
    assert _scans(jobs_db) == 0  # append-only: the row is the job's to write


async def test_listing_with_a_snapshot_scans_the_snapshot(jobs_db: JobWorld) -> None:
    tenant, account = _world(jobs_db)
    listing = f.listing(jobs_db.conn, tenant, marketplace_account_id=account)
    f.listing_snapshot(jobs_db.conn, tenant, account, listing_id=listing,
                       fetched_at="2026-12-01T00:00:00Z")  # fmt: skip
    newest = f.listing_snapshot(jobs_db.conn, tenant, account, listing_id=listing,
                                fetched_at="2026-12-05T00:00:00Z")  # fmt: skip
    (got,) = await _ask(tenant, ScanTargetIn(listing_id=listing))
    assert got["snapshot_id"] == str(newest) and got["reason"] == "manual"


async def test_a_draft_that_is_not_what_is_live_is_scanned_itself(jobs_db: JobWorld) -> None:
    """Edited after publishing, or never accepted: the live copy is not what a fix would change."""
    tenant, account = _world(jobs_db)
    listing = f.listing(jobs_db.conn, tenant, marketplace_account_id=account)
    f.listing_snapshot(jobs_db.conn, tenant, account, listing_id=listing)
    draft = f.version(jobs_db.conn, tenant, listing, generated_by_user_id=jobs_db.owner("acme"))
    jobs_db.conn.execute(
        "UPDATE listings SET current_version_id = %s WHERE id = %s", [draft, listing]
    )
    (got,) = await _ask(tenant, ScanTargetIn(listing_id=listing))
    assert (got["listing_version_id"], got["snapshot_id"]) == (str(draft), None)


@pytest.mark.parametrize("base", ["live", "edit"])
async def test_a_rejected_fix_goes_back_to_live_only_when_built_on_it(
    jobs_db: JobWorld, base: str
) -> None:
    """Published v1, edited to v2, a fix of v2 rejected: a scan of the live copy would lead to a
    fix without the seller's edit, so the current version is scanned."""
    conn, owner = jobs_db.conn, jobs_db.owner("acme")
    tenant, account = _world(jobs_db)
    listing = f.listing(conn, tenant, marketplace_account_id=account)
    snapshot = f.listing_snapshot(conn, tenant, account, listing_id=listing)
    live, edit, fixed = (
        f.version(conn, tenant, listing, generated_by_user_id=owner) for _ in range(3)
    )
    before = live if base == "live" else edit
    scan = f.health_scan(conn, tenant, listing_id=listing, listing_version_id=before)
    async with tenant_uow(tenant) as uow:
        fixes = uow.optimization_versions
        fix = await fixes.add_proposed(listing, before, bytes(32), scan)
        assert await fixes.set_after(fix, fixed, bytes([8]) * 32, None)
        assert await on_rejected(uow, listing, fixed)
    conn.execute(
        "UPDATE listings SET current_version_id = %s, published_version_id = %s WHERE id = %s",
        [fixed, live, listing],
    )
    (got,) = await _ask(tenant, ScanTargetIn(listing_id=listing))
    want = (None, str(snapshot)) if base == "live" else (str(fixed), None)
    assert (got["listing_version_id"], got["snapshot_id"]) == want


async def test_live_scan_is_returned_not_queued_again(jobs_db: JobWorld) -> None:
    tenant, account = _world(jobs_db)
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account)
    (first,) = await _ask(tenant, ScanTargetIn(snapshot_id=snapshot))
    (again,) = await _ask(tenant, ScanTargetIn(snapshot_id=snapshot))
    assert again["id"] == first["id"] and len(_jobs(jobs_db, tenant)) == 1


async def test_listing_and_its_own_snapshot_share_one_job(jobs_db: JobWorld) -> None:
    tenant, account = _world(jobs_db)
    listing = f.listing(jobs_db.conn, tenant, marketplace_account_id=account)
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account, listing_id=listing)
    got = await _ask(tenant, ScanTargetIn(listing_id=listing), ScanTargetIn(snapshot_id=snapshot))
    assert got[0]["id"] == got[1]["id"] and len(_jobs(jobs_db, tenant)) == 1


async def test_foreign_or_missing_id_is_404_and_writes_nothing(jobs_db: JobWorld) -> None:
    tenant, account = _world(jobs_db)
    mine = f.listing_snapshot(jobs_db.conn, tenant, account)
    other = jobs_db.tenant("bharat")
    foreign = f.listing_snapshot(jobs_db.conn, other, f.marketplace_account(jobs_db.conn, other))
    for target in (ScanTargetIn(snapshot_id=foreign), ScanTargetIn(listing_id=uuid.uuid4())):
        with pytest.raises(NotFoundError):
            await _ask(tenant, ScanTargetIn(snapshot_id=mine), target)
    assert _jobs(jobs_db, tenant) == []


async def test_more_than_200_targets_is_refused_before_any_read(jobs_db: JobWorld) -> None:
    tenant, _ = _world(jobs_db)
    targets = [ScanTargetIn(snapshot_id=uuid.uuid4()) for _ in range(201)]
    with pytest.raises(InputError) as refused:
        await _ask(tenant, *targets)
    assert refused.value.code is ErrorCode.BATCH_TOO_LARGE


async def test_scan_budget_spent_is_429_and_no_job(jobs_db: JobWorld) -> None:
    tenant, account = _world(jobs_db)
    spent_job = insert_job(jobs_db.conn, tenant, kind="health_scan", entity_type="health_scan",
                           status="succeeded", finished_at=NOW, started_at=NOW,
                           payload_json={"scan_id": str(uuid.uuid4()), "reason": "manual"})  # fmt: skip
    f.agent_run(jobs_db.conn, tenant, job_id=spent_job, agent_name="health", trigger="evaluate",
                cost_usd=Decimal("0.497"), started_at=NOW)  # fmt: skip
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account)
    with pytest.raises(BudgetExceededError):
        await _ask(tenant, ScanTargetIn(snapshot_id=snapshot))
    assert len(_jobs(jobs_db, tenant)) == 1  # the seeded one only


def _seed_live(jw: JobWorld, tenant: uuid.UUID, n: int, entity_type: str = "health_scan") -> None:
    for _ in range(n):
        insert_job(jw.conn, tenant, kind="health_scan", entity_type=entity_type,
                   payload_json={"scan_id": str(uuid.uuid4()), "snapshot_id": str(uuid.uuid4()),
                                 "reason": "manual"})  # fmt: skip


async def test_live_backlog_past_200_is_429(jobs_db: JobWorld) -> None:
    tenant, account = _world(jobs_db)
    _seed_live(jobs_db, tenant, 199)
    _seed_live(jobs_db, tenant, 1, entity_type="optimization_version")  # a verify scan counts
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account)
    with pytest.raises(BudgetExceededError):
        await _ask(tenant, ScanTargetIn(snapshot_id=snapshot))
    assert len(_jobs(jobs_db, tenant)) == 200


async def test_backlog_counts_new_jobs_only(jobs_db: JobWorld) -> None:
    tenant, account = _world(jobs_db)
    _seed_live(jobs_db, tenant, 150)
    snapshots = [f.listing_snapshot(jobs_db.conn, tenant, account) for _ in range(51)]
    with pytest.raises(BudgetExceededError):
        await _ask(tenant, *(ScanTargetIn(snapshot_id=s) for s in snapshots))
    got = await _ask(tenant, *(ScanTargetIn(snapshot_id=s) for s in snapshots[:50]))
    assert len(got) == 50 and len(_jobs(jobs_db, tenant)) == 200


async def test_two_concurrent_requests_for_one_snapshot_queue_one_job(jobs_db: JobWorld) -> None:
    tenant, account = _world(jobs_db)
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account)
    first, second = await asyncio.gather(
        _ask(tenant, ScanTargetIn(snapshot_id=snapshot)),
        _ask(tenant, ScanTargetIn(snapshot_id=snapshot)),
    )
    assert first[0]["id"] == second[0]["id"] and len(_jobs(jobs_db, tenant)) == 1
