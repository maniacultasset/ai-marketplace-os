"""v2-3 draft scans under attack (AC3, AC4, AC6, AC9, AC10 on the draft leg), as app_rw through the
real job wrapper, the real rules and the stub pipeline.

- A job naming one listing's version under another listing of the same tenant ends `failed`
  `NOT_FOUND` with no succeeded row and no reservation left.
- The same draft scan job delivered twice writes one scan row and one set of results.
- A second scan of the same unchanged version is a copy at cost 0 naming the earlier scan; a scan
  after an edit is a fresh engine call.
- `[weak-title]` scanned twice on the current version keeps one open `health` row (dedupe); a
  cleaner edit scanned afterwards closes it.
- A draft scan never mirrors when its reason is `creation_gate`, nor once the listing has a
  marketplace snapshot (the live copy is the one the Inbox speaks for).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import CATEGORY, GenWorld, gen_world
from .health_support import enqueue_scan, live_snapshot, seed_defs, switch
from .review_support import Made, generated, run_job

__all__ = ["gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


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


def _job(world: GenWorld, job: uuid.UUID) -> tuple[Any, ...]:
    row = world.conn.execute(
        "SELECT status, error_code, cost_reserved_usd, result_json FROM job_runs WHERE id = %s",
        [job],
    ).fetchone()
    assert row is not None
    return tuple(row)


def _scan_rows(world: GenWorld, scan_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return world.conn.execute(
        "SELECT status, listing_version_id, cost_usd FROM health_scans WHERE id = %s", [scan_id]
    ).fetchall()


def _health_rows(world: GenWorld, listing: uuid.UUID, status: str = "open") -> list[Any]:
    return world.conn.execute(
        "SELECT severity, error_code FROM listing_issues WHERE listing_id = %s"
        " AND source = 'health' AND status = %s",
        [listing, status],
    ).fetchall()


async def _edit_title(api: httpx.AsyncClient, world: GenWorld, made: Made, title: str) -> Made:
    from .products_support import bearer_for

    response = await api.patch(
        f"/api/v1/listings/{made.listing_id}/content",
        headers={**bearer_for(world, "owner@acme.test"), "If-Match": f'"{made.version_id}"'},
        json={
            "content": {
                "title": title,
                "bullets": ["Soft cotton fabric"],
                "description": "A cotton kurta set with a straight fit.",
            }
        },
    )
    assert response.status_code == 200, response.text
    return Made(made.listing_id, uuid.UUID(response.json()["current_version_id"]), made.job_id)


async def _scan(world: GenWorld, made: Made, reason: str = "manual") -> tuple[uuid.UUID, uuid.UUID]:
    job, scan_id = await enqueue_scan(
        world.tenant("acme"), version=made.version_id, listing=made.listing_id, reason=reason
    )
    await run_job(job)
    return job, scan_id


async def test_a_version_named_under_another_listing_is_not_found(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)
    tenant = gen_world.tenant("acme")
    category = seed_defs(gen_world.conn)
    owner = f.listing(gen_world.conn, tenant, category=category)
    content = {
        "content": {"title": "Kurta", "bullets": ["Soft"], "description": "A kurta."},
        "attributes": {"color": "Navy"},
    }
    version = f.version(gen_world.conn, tenant, owner, content_json=content)
    other = f.listing(gen_world.conn, tenant, category=category)
    job, scan_id = await enqueue_scan(tenant, version=version, listing=other)
    await run_job(job)
    status, code, reserved, _ = _job(gen_world, job)
    assert (status, code, reserved) == ("failed", "NOT_FOUND", 0)
    assert all(r[0] != "succeeded" for r in _scan_rows(gen_world, scan_id))


async def test_duplicate_delivery_of_a_draft_scan_writes_one_row(
    gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    switch(monkeypatch)
    made = await generated(gen_world)
    job, scan_id = await _scan(gen_world, made)
    await run_job(job)  # the same job claimed again
    assert [r[0] for r in _scan_rows(gen_world, scan_id)] == ["succeeded"]
    per_check = gen_world.conn.execute(
        "SELECT check_id, count(*) FROM health_check_results WHERE scan_id = %s"
        " GROUP BY check_id HAVING count(*) > 1",
        [scan_id],
    ).fetchall()
    assert per_check == []


async def test_unchanged_version_is_reused_and_an_edit_is_fresh(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    switch(monkeypatch)
    made = await generated(gen_world)
    _first_job, first = await _scan(gen_world, made)
    second_job, second = await _scan(gen_world, made)
    status, _code, reserved, result = _job(gen_world, second_job)
    assert (status, reserved) == ("succeeded", 0)
    assert result.get("reused_scan_id") == str(first), result
    rows = _scan_rows(gen_world, second)
    assert len(rows) == 1 and rows[0][0] == "succeeded" and rows[0][1] == made.version_id
    assert rows[0][2] == 0
    edited = await _edit_title(api, gen_world, made, "Cotton Kurta Set in Indigo")
    third_job, _third = await _scan(gen_world, edited)
    assert "reused_scan_id" not in _job(gen_world, third_job)[3]


@pytest.mark.stub_only
async def test_weak_title_rescanned_keeps_one_row_and_a_cleaner_edit_closes_it(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    switch(monkeypatch)
    made = await generated(gen_world)
    weak = await _edit_title(api, gen_world, made, "Cotton Kurta Set [weak-title]")
    await _scan(gen_world, weak)
    await _scan(gen_world, weak)
    assert [tuple(r) for r in _health_rows(gen_world, made.listing_id)] == [
        ("warning", "HEALTH_CONTENT_WEAK")
    ]
    clean = await _edit_title(api, gen_world, weak, "Cotton Kurta Set in Indigo")
    await _scan(gen_world, clean)
    assert _health_rows(gen_world, made.listing_id) == []


@pytest.mark.stub_only
async def test_creation_gate_reason_never_mirrors(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    switch(monkeypatch)
    made = await generated(gen_world)
    weak = await _edit_title(api, gen_world, made, "Cotton Kurta Set [weak-title]")
    job, scan_id = await _scan(gen_world, weak, reason="creation_gate")
    assert _job(gen_world, job)[0] == "succeeded"
    assert [r[0] for r in _scan_rows(gen_world, scan_id)] == ["succeeded"]
    assert _health_rows(gen_world, made.listing_id) == []


@pytest.mark.stub_only
async def test_draft_of_a_listing_with_a_snapshot_never_mirrors(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str
) -> None:
    switch(monkeypatch)
    made = await generated(gen_world)
    weak = await _edit_title(api, gen_world, made, "Cotton Kurta Set [weak-title]")
    live_snapshot(
        gen_world.conn, gen_world.tenant("acme"), category=CATEGORY, listing_id=made.listing_id
    )
    _job_id, scan_id = await _scan(gen_world, weak)
    assert [r[0] for r in _scan_rows(gen_world, scan_id)] == ["succeeded"]
    assert _health_rows(gen_world, made.listing_id) == []
