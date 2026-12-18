"""Prod 17 Dec: a fix's marketplace check failed on a blocker the fix did not add, over the
database, as app_rw, on the pipeline stub.

The listing has no barcode (V1's marketplace check blocks it on IDENTIFIER_MISSING, so it is
`blocked`), and the fix only rewrites the title. Before, the real `fix_market.marketplace_validate`
failed round 1 on the barcode, round 2 repeated it, and the fix was dropped after two paid
proposals. Now the check compares the fix version with its base: the barcode item was already
there, so the round goes on (`not_validated`, the item in its reasons), the fix is drafted and
`validated`, and the version stays `blocked` on the barcode for the seller to fix (the A08 ask).
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .health_support import enqueue_scan, fix_events, run_fix, switch
from .review_support import generated, run_job
from .test_health_draft_scan_db import _no_barcode_product
from .test_health_fix_api import _fix, _fix_row, _job_of, _one, demo_defs

__all__ = ["demo_defs", "gen_world"]
pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> None:
    switch(monkeypatch)  # Listing Health on for the worker and the API, as in prod


def _market(event: dict[str, Any]) -> dict[str, Any]:
    validation = event["validation"]
    return next(c for c in validation["checks"] if c["check"] == "marketplace")


async def test_a_blocker_already_on_the_listing_does_not_fail_the_fix(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    from app.workers.fix_market import PRE_EXISTING

    made = await generated(gen_world, sku=await _no_barcode_product(gen_world))
    assert gen_world.listing(made.listing_id)["status"] == "blocked"
    scan_job, scan_id = await enqueue_scan(
        gen_world.tenant("acme"), version=made.version_id, listing=made.listing_id
    )
    await run_job(scan_job)
    assert gen_world.scalar("SELECT status FROM health_scans WHERE id = %s", [scan_id]) == (
        "succeeded"
    )

    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 202, response.text
    fix = response.json()["fix"]
    assert fix is not None, response.json()  # the title is rewritten; the barcode is asked
    job = _job_of(gen_world, made.listing_id)
    assert await run_fix(gen_world, job) is None  # a blocked listing: drafted by the check job

    status, code = _one(gen_world, "SELECT status, error_code FROM job_runs WHERE id = %s", [job])
    assert (status, code) == ("succeeded", None)
    row = _fix_row(gen_world, fix["id"])
    assert row["state"] == "validated" and row["after"] is not None

    rounds = [e for e in fix_events(gen_world, fix["id"]) if e["kind"] == "validation"]
    assert rounds and all(e["passed"] for e in rounds), rounds
    market = _market(rounds[0])
    assert market["outcome"] == "not_validated", market
    assert any(
        r.startswith(f"{PRE_EXISTING}: ") and "identifier" in r for r in market["reasons"]
    ), market

    # the version is still blocked on the barcode: the seller fixes it, nobody approves it as is
    listing = gen_world.listing(made.listing_id)
    assert listing["current_version_id"] == row["after"]
    assert listing["status"] == "blocked", listing["status_reason"]
    open_codes = gen_world.conn.execute(
        "SELECT error_code FROM listing_issues WHERE listing_id = %s AND status = 'open'"
        " AND severity = 'error'",
        [made.listing_id],
    ).fetchall()
    assert ("IDENTIFIER_MISSING",) in set(map(tuple, open_codes)), open_codes
