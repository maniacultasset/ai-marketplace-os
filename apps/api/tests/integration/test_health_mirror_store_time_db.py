"""v2-3 CD8 at store time (T18, AC9): the Inbox mirror is decided when the scan is stored, not
when its inputs are read. Each test moves the listing on while the engine call runs, through the
real job wrapper, the real rules and the stub pipeline, as app_rw.

- A snapshot scan whose listing gets a newer snapshot during the call mirrors nothing (its
  snapshot is no longer the listing's latest), though its report still has the T06 hard gate.
- A draft scan whose listing gets its first snapshot during the call mirrors nothing (the live
  copy is now the one the Inbox speaks for).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from app.workers import health_seam

from .conftest import LOCAL_HOSTS
from .generation_support import CATEGORY, GenWorld, gen_world
from .health_support import enqueue_scan, live_snapshot, seed_defs, switch
from .jobs_support import JobWorld, jobs_db
from .review_support import Made, generated, run_job

__all__ = ["gen_world", "jobs_db"]
pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]


@pytest.fixture
def demo_defs(gen_world: GenWorld) -> Iterator[str]:
    """The demo category's seed definitions for this test only (as the draft scan DB file does)."""
    seed_defs(gen_world.conn, CATEGORY)
    yield CATEGORY
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        for table in ("evaluation_checks", "evaluation_dimensions"):
            gen_world.conn.execute(
                f"DELETE FROM {table} WHERE marketplace = 'amazon' AND category = %s",  # noqa: S608
                [CATEGORY],
            )


def _health_rows(conn: Any, listing: uuid.UUID) -> list[tuple[Any, ...]]:
    rows: list[tuple[Any, ...]] = conn.execute(
        "SELECT status, severity, error_code FROM listing_issues WHERE listing_id = %s"
        " AND source = 'health'",
        [listing],
    ).fetchall()
    return rows


def _scan(conn: Any, scan_id: uuid.UUID) -> tuple[Any, ...]:
    row = conn.execute(
        "SELECT status, band, hard_gates FROM health_scans WHERE id = %s", [scan_id]
    ).fetchone()
    assert row is not None
    return tuple(row)


def _during_the_call(monkeypatch: pytest.MonkeyPatch, change: Any) -> None:
    real = health_seam.call_evaluate_listing

    async def change_then_answer(request: Any, credentials: Any) -> Any:
        change()
        return await real(request, credentials)

    monkeypatch.setattr(health_seam, "call_evaluate_listing", change_then_answer)


async def test_a_newer_snapshot_during_the_call_is_never_mirrored(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)
    tenant = jobs_db.tenant("acme")
    category = seed_defs(jobs_db.conn)
    listing, snapshot = live_snapshot(
        jobs_db.conn, tenant, category=category, title="Kurta [hard-gate]"
    )
    found = jobs_db.conn.execute(
        "SELECT marketplace_account_id FROM listing_snapshots WHERE id = %s", [snapshot]
    ).fetchone()
    assert found is not None
    account = found[0]

    def status_sync() -> None:  # a newer read of the same listing lands while the engine runs
        live_snapshot(
            jobs_db.conn, tenant, category=category, listing_id=listing, account=account,
            fetched_at=datetime.now(UTC) - timedelta(minutes=5),
        )  # fmt: skip

    _during_the_call(monkeypatch, status_sync)
    job, scan_id = await enqueue_scan(tenant, snapshot=snapshot)
    await run_job(job)
    # the report is the one that mirrors when nothing moves (test_health_scan_job.py)
    assert _scan(jobs_db.conn, scan_id) == ("succeeded", "critical", ["T06"])
    assert _health_rows(jobs_db.conn, listing) == []


async def test_a_first_snapshot_during_a_draft_call_is_never_mirrored(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    from .products_support import bearer_for

    switch(monkeypatch)
    made = await generated(gen_world)
    response = await api.patch(
        f"/api/v1/listings/{made.listing_id}/content",
        headers={**bearer_for(gen_world, "owner@acme.test"), "If-Match": f'"{made.version_id}"'},
        json={
            "content": {
                "title": "Cotton Kurta Set [weak-title]",
                "bullets": ["Soft cotton fabric"],
                "description": "A cotton kurta set with a straight fit.",
            }
        },
    )
    assert response.status_code == 200, response.text
    weak = Made(made.listing_id, uuid.UUID(response.json()["current_version_id"]), made.job_id)
    tenant = gen_world.tenant("acme")

    def first_sync() -> None:  # the listing goes live while the engine runs
        live_snapshot(gen_world.conn, tenant, category=CATEGORY, listing_id=made.listing_id)

    _during_the_call(monkeypatch, first_sync)
    job, scan_id = await enqueue_scan(tenant, version=weak.version_id, listing=weak.listing_id)
    await run_job(job)
    assert _scan(gen_world.conn, scan_id)[0] == "succeeded"
    # without the change the same scan mirrors one HEALTH_CONTENT_WEAK warning
    # (test_health_draft_scan_db.py::test_weak_title_on_the_current_draft_mirrors_one_warning)
    assert _health_rows(gen_world.conn, made.listing_id) == []
