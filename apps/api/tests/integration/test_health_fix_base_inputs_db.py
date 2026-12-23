"""A health fix is judged on the inputs of its base scan (`health_fix_job._scan_truth`), over the
database as app_rw on the pipeline stub.

- For a draft scan and for its fix's own after-scan, the request built again from the stored rows
  has the scan's stored `input_digest` (a marketplace snapshot scan and its fix's after-scan:
  `test_health_fix_e2e_stub.py`).
- A seller fact edited between the scan and the fix job refuses the fix before any reservation or
  model call, with a sentence that asks for a new scan; a `blocked` listing the request moved to
  `generating` gets its status and reason back, and a fix on a new scan runs.
- The same edit before the request answers 409 `STALE_VERSION`, alone or as one item of a bulk
  request, with nothing written.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world, set_status
from .health_support import assert_scan_builds_again, enqueue_scan, run_fix, switch
from .review_support import run_job
from .test_health_fix_api import _fix, _fix_row, _fixes, _one, _scanned, demo_defs
from .test_health_fix_bulk_api import _bulk

__all__ = ["demo_defs", "gen_world"]
pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    switch(monkeypatch)
    yield


def _edit_a_fact(world: GenWorld, listing_id: uuid.UUID) -> None:
    """A new seller value that is no critical fact the copy states, so a fix keeps its target."""
    with world.conn.transaction():
        world.conn.execute("SET LOCAL session_replication_role = replica")
        world.conn.execute(
            "UPDATE products SET attributes = jsonb_set(attributes, '{neckline}',"
            " (attributes->'fabric_type') || '{\"value\": \"V-Neck\"}')"
            " WHERE id = (SELECT product_id FROM listings WHERE id = %s)",
            [listing_id],
        )


async def test_a_draft_scan_and_its_fixs_after_scan_build_again(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    tenant = gen_world.tenant("acme")
    made, scan_id = await _scanned(gen_world)
    await assert_scan_builds_again(tenant, scan_id)
    # the request moves the listing to `generating`: its status is no input
    set_status(gen_world, made.listing_id, "blocked", "validation_errors")
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 202, response.text
    await run_fix(gen_world, uuid.UUID(response.json()["fix"]["job_id"]))
    row = _fix_row(gen_world, response.json()["fix"]["id"])
    assert row["after_scan"] is not None
    await assert_scan_builds_again(tenant, row["after_scan"])


async def test_an_edited_fact_refuses_the_fix_and_puts_the_listing_back(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    from app.workers.health_fix_job import STALE_SCAN

    made, scan_id = await _scanned(gen_world)
    set_status(gen_world, made.listing_id, "blocked", "validation_errors")
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 202, response.text
    assert gen_world.listing(made.listing_id)["status"] == "generating"
    _edit_a_fact(gen_world, made.listing_id)
    job = uuid.UUID(response.json()["fix"]["job_id"])
    assert await run_fix(gen_world, job) is None
    status, code, reserved, message = _one(
        gen_world,
        "SELECT status, error_code, cost_reserved_usd,"
        " error_report_json->'errors'->0->>'message' FROM job_runs WHERE id = %s",
        [job],
    )
    assert (status, code, reserved, message) == ("failed", "GENERATION_FAILED", 0, STALE_SCAN)
    assert gen_world.count("agent_runs", "job_id = %s", [job]) == 0
    listing = gen_world.listing(made.listing_id)
    assert (listing["status"], listing["status_reason"]) == ("blocked", "validation_errors")
    assert _fix_row(gen_world, response.json()["fix"]["id"])["state"] == "rejected"

    # a new scan reads the edited facts, so a fix on it is judged on them and runs
    scan_job, fresh = await enqueue_scan(
        gen_world.tenant("acme"), version=made.version_id, listing=made.listing_id
    )
    await run_job(scan_job)
    again = await _fix(api, gen_world, fresh)
    assert again.status_code == 202, again.text
    second = uuid.UUID(again.json()["fix"]["job_id"])
    await run_fix(gen_world, second)
    assert gen_world.count("agent_runs", "job_id = %s", [second]) > 0


async def test_a_stale_scan_is_refused_at_the_request_with_nothing_written(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    made, scan_id = await _scanned(gen_world)
    other, other_scan = await _scanned(gen_world)
    set_status(gen_world, made.listing_id, "blocked", "validation_errors")
    _edit_a_fact(gen_world, made.listing_id)
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["type"] == "STALE_VERSION"
    bulk = await _bulk(api, gen_world, [{"scan_id": str(scan_id)}, {"scan_id": str(other_scan)}])
    assert bulk.status_code == 202, bulk.text
    first, second = bulk.json()["data"]
    assert (first["error_code"], first["fix_id"]) == ("STALE_VERSION", None)
    assert second["error_code"] is None and second["fix_id"]
    assert _fixes(gen_world, made.listing_id) == 0
    assert _fixes(gen_world, other.listing_id) == 1
    listing = gen_world.listing(made.listing_id)
    assert (listing["status"], listing["status_reason"]) == ("blocked", "validation_errors")
