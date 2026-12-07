"""v2-3 T30 (AC5; V2:564 "a scan of 100 listings on the scan queue does not delay drafting"): 100
queued scans sit on the `scan` queue; a generation queued after them is the next job the
`default` queue's worker fetches (each queue has its own worker loop, `app/workers/settings.py`
`QUEUE_CONCURRENCY`), so drafting never waits behind scans."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from app.repositories.jobs import EnqueueSpec
from app.repositories.uow import tenant_uow
from app.services.listing_health.scans import ScanTargetIn, request_scans
from app.workers.settings import QUEUE_CONCURRENCY
from mkos_schemas.enums import JobKind

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


async def test_100_queued_scans_do_not_delay_a_generation(jobs_db: JobWorld) -> None:
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(
        jobs_db.conn, tenant, connected_by_user_id=jobs_db.owner("acme")
    )
    snapshots = [f.listing_snapshot(jobs_db.conn, tenant, account) for _ in range(100)]
    async with tenant_uow(tenant) as uow:
        queued = await request_scans(
            uow,
            [ScanTargetIn(snapshot_id=s) for s in snapshots],
            user_id=None,
            reservation=Decimal("0.005"),
            tenant_cap=Decimal("0.50"),
        )
    assert len(queued) == 100
    listing = f.listing(jobs_db.conn, tenant, marketplace_account_id=account)
    async with tenant_uow(tenant) as uow:
        made = await uow.job_runs.enqueue(
            EnqueueSpec(
                kind=JobKind.LISTING_GENERATE,
                entity_type="listing",
                entity_id=listing,
                created_by=None,
                listing_id=listing,
                payload={},
            )
        )
    generate = made.job
    counts: dict[str, int] = dict(
        jobs_db.conn.execute(
            "SELECT queue_name, count(*) FROM procrastinate_jobs WHERE status = 'todo'"
            " GROUP BY queue_name"
        ).fetchall()
    )
    assert counts.get("scan") == 100 and counts.get("default") == 1
    fetched = jobs_db.conn.execute(
        "SELECT id, task_name FROM procrastinate_fetch_job_v2(ARRAY['default'], NULL)"
    ).fetchone()
    assert fetched is not None and str(fetched[0]) == str(generate.queue_job_id)
    assert fetched[1] == JobKind.LISTING_GENERATE.value
    # the default queue has its own worker loop beside the one-slot scan queue
    queues = dict(QUEUE_CONCURRENCY)
    assert queues["scan"] == 1 and queues["default"] >= 1
    assert uuid.UUID(str(generate.id))
