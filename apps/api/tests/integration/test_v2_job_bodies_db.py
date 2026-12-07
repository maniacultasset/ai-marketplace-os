"""V2 (migration 0042; v2-0 CODE-PLAN T19, B2, B8): the `health_scan` and `monitor_pass` v2-0
bodies through the real job wrapper, as app_rw. A scan job is enqueued about a `health_scan`
entity whose id was drawn first; it runs on the `scan` queue; until it runs no scan row exists;
then the job is `succeeded`, exactly one `unavailable` scan row carries that id and the job, and
nothing was reserved. A draft-scan job names its listing (one live scan per listing, 409
LISTING_BUSY), a snapshot scan and a monitor pass name none; deleting the product cancels a
queued draft scan and is refused while one runs."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from app.repositories.jobs import EnqueueSpec
from app.repositories.uow import tenant_uow
from mkos_schemas.enums import JobKind

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .jobs_support import override_body
from .review_support import OWNER, generated, run_job

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world", "override_body"]


async def _enqueue(
    tenant: uuid.UUID,
    kind: JobKind,
    entity_type: str,
    entity_id: uuid.UUID,
    payload: dict[str, Any],
    listing_id: uuid.UUID | None = None,
) -> uuid.UUID:
    async with tenant_uow(tenant) as uow:
        made = await uow.job_runs.enqueue(
            EnqueueSpec(
                kind=kind,
                entity_type=entity_type,
                entity_id=entity_id,
                created_by=None,
                listing_id=listing_id,
                payload=payload,
            )
        )
        return made.job.id


async def _draft(world: GenWorld) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    made = await generated(world)
    version = world.scalar(
        "SELECT current_version_id FROM listings WHERE id = %s", [made.listing_id]
    )
    product = world.scalar("SELECT product_id FROM listings WHERE id = %s", [made.listing_id])
    return made.listing_id, uuid.UUID(str(version)), uuid.UUID(str(product))


async def _queue_draft_scan(world: GenWorld) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    listing, version, product = await _draft(world)
    scan_id = uuid.uuid4()
    job = await _enqueue(
        world.tenant("acme"),
        JobKind.HEALTH_SCAN,
        "health_scan",
        scan_id,
        {"scan_id": str(scan_id), "listing_version_id": str(version), "reason": "manual"},
        listing_id=listing,
    )
    return job, scan_id, listing, product


async def test_draft_scan_job_writes_one_unavailable_scan(gen_world: GenWorld) -> None:
    job, scan_id, listing, _product = await _queue_draft_scan(gen_world)
    queued = gen_world.conn.execute(
        "SELECT queue, listing_id, entity_type, entity_id FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert queued == ("scan", listing, "health_scan", scan_id)
    assert gen_world.scalar("SELECT count(*) FROM health_scans WHERE id = %s", [scan_id]) == 0
    await run_job(job)
    done = gen_world.conn.execute(
        "SELECT status, cost_reserved_usd, result_json FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert done is not None
    assert (done[0], done[1]) == ("succeeded", 0)
    assert (done[2]["status"], done[2]["scan_id"]) == ("unavailable", str(scan_id))
    rows = gen_world.conn.execute(
        "SELECT status, job_run_id, listing_id, report FROM health_scans WHERE id = %s", [scan_id]
    ).fetchall()
    assert rows == [("unavailable", job, listing, None)]


async def test_one_live_draft_scan_per_listing(gen_world: GenWorld) -> None:
    from app.core.errors import ConflictError

    _job, _scan, listing, _product = await _queue_draft_scan(gen_world)
    version = gen_world.scalar("SELECT current_version_id FROM listings WHERE id = %s", [listing])
    second = uuid.uuid4()
    with pytest.raises(ConflictError) as busy:
        await _enqueue(
            gen_world.tenant("acme"),
            JobKind.HEALTH_SCAN,
            "health_scan",
            second,
            {"scan_id": str(second), "listing_version_id": str(version), "reason": "manual"},
            listing_id=listing,
        )
    assert busy.value.code.value == "LISTING_BUSY"


async def test_snapshot_scan_and_monitor_pass_name_no_listing(gen_world: GenWorld) -> None:
    tenant = gen_world.tenant("acme")
    # the world's live Flipkart account, or a new one (one live account per marketplace)
    account = gen_world.scalar(
        "SELECT id FROM marketplace_accounts WHERE tenant_id = %s AND marketplace = 'flipkart' "
        "AND status <> 'revoked'",
        [tenant],
    ) or f.marketplace_account(
        gen_world.conn, tenant, marketplace="flipkart", connected_by_user_id=gen_world.user(OWNER)
    )
    snapshot = f.listing_snapshot(gen_world.conn, tenant, account)
    scan_id = uuid.uuid4()
    job = await _enqueue(
        tenant,
        JobKind.HEALTH_SCAN,
        "health_scan",
        scan_id,
        {"scan_id": str(scan_id), "snapshot_id": str(snapshot), "reason": "monitor"},
    )
    monitor = await _enqueue(tenant, JobKind.MONITOR_PASS, "monitor_pass", account, {})
    for job_id in (job, monitor):
        row = gen_world.conn.execute(
            "SELECT queue, listing_id FROM job_runs WHERE id = %s", [job_id]
        ).fetchone()
        assert row == ("scan", None)
    await run_job(job)
    await run_job(monitor)
    assert gen_world.conn.execute(
        "SELECT snapshot_id, listing_id, status FROM health_scans WHERE id = %s", [scan_id]
    ).fetchone() == (snapshot, None, "unavailable")
    assert gen_world.scalar("SELECT status FROM job_runs WHERE id = %s", [monitor]) == "succeeded"


async def test_product_delete_cancels_a_queued_draft_scan(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    job, scan_id, _listing, product = await _queue_draft_scan(gen_world)
    response = await api.delete(f"/api/v1/products/{product}", headers=gen_world.headers(OWNER))
    assert response.status_code in (200, 204), response.text
    assert gen_world.scalar("SELECT status FROM job_runs WHERE id = %s", [job]) == "cancelled"
    # v2-3 T13 (was "no row" in v2-0): the scan hook records the cancelled scan as `failed`
    rows = gen_world.conn.execute(
        "SELECT status, job_run_id FROM health_scans WHERE id = %s", [scan_id]
    ).fetchall()
    assert rows == [("failed", job)]


async def test_product_delete_refused_while_a_draft_scan_runs(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    job, _scan, _listing, product = await _queue_draft_scan(gen_world)
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        gen_world.conn.execute(
            "UPDATE job_runs SET status = 'running', attempt = 1, started_at = now(), "
            "lease_expires_at = now() + interval '10 minutes' WHERE id = %s",
            [job],
        )
    response = await api.delete(f"/api/v1/products/{product}", headers=gen_world.headers(OWNER))
    assert response.status_code == 409
    assert response.json()["error"]["type"] == "LISTING_BUSY"
    assert gen_world.scalar("SELECT status FROM job_runs WHERE id = %s", [job]) == "running"


async def test_reaped_scan_attempt_writes_no_scan_row(
    gen_world: GenWorld, override_body: Any
) -> None:
    """v2-0c round 2 (tester, R1-2): the lease is reaped while the body runs (the row goes back to
    `queued`), so the fenced terminal write is dropped, and the scan row with it: no `unavailable`
    row sits beside a job another attempt now owns. (Against the round-1 body, which inserted in
    its own unit of work, the row is already committed here.)"""
    from app.workers.health_jobs import run_health_scan
    from app.workers.registry import JobContext, Outcome

    job, scan_id, _listing, _product = await _queue_draft_scan(gen_world)

    async def reaped_meanwhile(ctx: JobContext) -> Outcome:
        outcome = await run_health_scan(ctx)
        with gen_world.conn.transaction():
            gen_world.conn.execute("SET LOCAL session_replication_role = replica")
            gen_world.conn.execute(
                "UPDATE job_runs SET status = 'queued', lease_expires_at = NULL WHERE id = %s",
                [job],
            )
        return outcome

    override_body(JobKind.HEALTH_SCAN, reaped_meanwhile)
    await run_job(job)
    assert gen_world.scalar("SELECT status FROM job_runs WHERE id = %s", [job]) == "queued"
    assert gen_world.scalar("SELECT count(*) FROM health_scans WHERE id = %s", [scan_id]) == 0


async def test_failed_terminal_write_rolls_the_scan_row_back(
    gen_world: GenWorld, override_body: Any
) -> None:
    """v2-0c round 2 (tester, R1-2): the scan insert shares the terminal transaction, so an error
    after it (here raised right after the real `persist`) rolls it back; the fallback write ends
    the job `failed` + INTERNAL_ERROR and the only scan row is the hook's `failed` one."""
    import dataclasses

    from app.workers.health_jobs import run_health_scan
    from app.workers.registry import JobContext, Outcome

    job, scan_id, _listing, _product = await _queue_draft_scan(gen_world)

    async def persist_then_crash(ctx: JobContext) -> Outcome:
        outcome = await run_health_scan(ctx)
        real = outcome.persist
        assert real is not None

        async def persist(uow: Any) -> None:
            await real(uow)
            raise RuntimeError("terminal write fails after the scan insert")

        return dataclasses.replace(outcome, persist=persist)

    override_body(JobKind.HEALTH_SCAN, persist_then_crash)
    await run_job(job)
    row = gen_world.conn.execute(
        "SELECT status, error_code FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert row == ("failed", "INTERNAL_ERROR")
    # the `unavailable` insert rolled back with its transaction; v2-3 T13's hook then records the
    # failed job's scan as `failed` in the fallback write (v2-0 pinned no row here)
    rows = gen_world.conn.execute(
        "SELECT status, job_run_id FROM health_scans WHERE id = %s", [scan_id]
    ).fetchall()
    assert rows == [("failed", job)]
