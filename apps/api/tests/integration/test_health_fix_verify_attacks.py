"""v2-5 tester attacks on verify-live (AC12, AC13), end to end on the stub and the in-process fake:

- a new marketplace ERROR on the SKU after the publish -> `verify_failed` at once (no wait for
  the window) with one inert `FIX_VERIFY_FAILED` Inbox warning; a sync after that terminal state
  records no further `fix_verify` row, queues no verify scan and writes no second warning;
- a verify scan whose evaluator fails leaves the fix `published` and the next sync queues a new
  verify scan;
- a fix verified live closes the listing's Inbox rows its verify scan proves solved, and only those:
  none once a newer read of the listing exists.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from app.workers import health_seam

from . import factories as f
from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, pub
from .review_support import run_job
from .test_health_fix_e2e_stub import _fix, _published_fix, demo_defs, world
from .test_status_sync_job import _sync
from .test_status_sync_snapshots import SnapshotReads

pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]
__all__ = ["demo_defs", "pub", "world"]


def _count(pub: PubWorld, query: str, params: list[Any]) -> int:
    return int(pub.scalar(query, params))


def _verify_rows(pub: PubWorld, listing: Any) -> int:
    return _count(
        pub,
        "SELECT count(*) FROM listing_snapshots WHERE listing_id = %s AND origin = 'fix_verify'",
        [listing],
    )


def _verify_jobs(pub: PubWorld, fix_id: str) -> int:
    return _count(
        pub,
        "SELECT count(*) FROM job_runs WHERE kind = 'health_scan' AND payload_json->>'fix_id' = %s",
        [fix_id],
    )


def _warnings(pub: PubWorld, listing: Any) -> int:
    return _count(
        pub,
        "SELECT count(*) FROM listing_issues WHERE listing_id = %s"
        " AND error_code = 'FIX_VERIFY_FAILED'",
        [listing],
    )


async def test_a_new_marketplace_error_fails_verify_at_once_and_a_later_sync_writes_nothing(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    made, sku, fix_id, new_title = await _published_fix(api, pub, world)
    world.titles[sku] = new_title  # the fix is live, but Amazon now reports an ERROR on the SKU
    plain = world.body

    def with_error(seller_sku: str) -> dict[str, Any]:
        body = plain(seller_sku)
        body["issues"] = [
            {
                "code": "90220",
                "message": "item_name is invalid",
                "severity": "ERROR",
                "attributeNames": ["item_name"],
            }
        ]
        return body

    world.body = with_error  # type: ignore[method-assign,assignment]
    await _sync(pub, made.listing_id)
    assert _fix(pub, fix_id)["state"] == "verify_failed"
    assert _verify_jobs(pub, fix_id) == 0
    assert _warnings(pub, made.listing_id) == 1
    rows = _verify_rows(pub, made.listing_id)
    # AC13: re-running the sync after a terminal state writes nothing more for the fix
    await _sync(pub, made.listing_id)
    await _sync(pub, made.listing_id)
    assert _fix(pub, fix_id)["state"] == "verify_failed"
    assert _verify_rows(pub, made.listing_id) == rows
    assert _verify_jobs(pub, fix_id) == 0
    assert _warnings(pub, made.listing_id) == 1


async def test_a_failed_verify_scan_leaves_the_fix_published_and_the_next_sync_retries(
    api: httpx.AsyncClient,
    pub: PubWorld,
    world: SnapshotReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made, sku, fix_id, new_title = await _published_fix(api, pub, world)
    world.titles[sku] = new_title
    await _sync(pub, made.listing_id)
    assert _verify_jobs(pub, fix_id) == 1
    first = pub.scalar(
        "SELECT id FROM job_runs WHERE kind = 'health_scan' AND payload_json->>'fix_id' = %s",
        [fix_id],
    )

    async def down(*_a: Any) -> Any:
        raise RuntimeError("evaluator down")

    monkeypatch.setattr(health_seam, "call_evaluate_listing", down)
    await run_job(first)
    fix = _fix(pub, fix_id)
    assert fix["state"] == "published", fix["state"]
    assert _warnings(pub, made.listing_id) == 0
    await _sync(pub, made.listing_id)
    assert _verify_jobs(pub, fix_id) == 2  # the next sync asks again
    assert _fix(pub, fix_id)["state"] == "published"


def _health_row(pub: PubWorld, listing: uuid.UUID, end: str, **columns: Any) -> uuid.UUID:
    tenant = pub.world.tenant("acme")
    code = columns.setdefault("error_code", "HEALTH_CONTENT_WEAK")
    return f.listing_issue(
        pub.conn,
        tenant,
        listing,
        source="health",
        dedupe_key=f"health|content.title|{code}|{end}",
        severity="warning",
        **columns,
    )


def _linked(pub: PubWorld, scan: uuid.UUID, row: uuid.UUID, checks: list[str]) -> None:
    tenant = pub.world.tenant("acme")
    f.health_issue(pub.conn, tenant, scan, check_ids=checks, listing_issue_id=row)


@pytest.mark.parametrize("newer_read", [False, True])
async def test_a_fix_verified_live_closes_only_the_inbox_rows_it_solved(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads, newer_read: bool
) -> None:
    """The stub's report: T01, T06 and T07 pass, S01 is weak, T02 is not in it."""
    made, sku, fix_id, new_title = await _published_fix(api, pub, world)
    scan = _fix(pub, fix_id)["before_scan_id"]
    solved = _health_row(pub, made.listing_id, "check:T01")
    _linked(pub, scan, solved, ["T01"])
    merged = _health_row(pub, made.listing_id, "check:T06", error_code="UNSUPPORTED_CLAIM")
    _linked(pub, scan, merged, ["T06", "T07"])
    part = _health_row(pub, made.listing_id, "check:T07")  # its other check is still weak
    _linked(pub, scan, part, ["T07", "S01"])
    weak = _health_row(pub, made.listing_id, "check:S01")
    unmeasured = _health_row(pub, made.listing_id, "check:T02")
    warning = _health_row(pub, made.listing_id, f"fix:{uuid.uuid4()}")
    world.titles[sku] = new_title
    await _sync(pub, made.listing_id)
    job = pub.scalar(
        "SELECT id FROM job_runs WHERE kind = 'health_scan' AND payload_json->>'fix_id' = %s",
        [fix_id],
    )
    if newer_read:
        account = pub.scalar(
            "SELECT marketplace_account_id FROM listings WHERE id = %s", [made.listing_id]
        )
        f.listing_snapshot(
            pub.conn,
            pub.world.tenant("acme"),
            account,
            listing_id=made.listing_id,
            fetched_at=datetime.now(UTC),
        )
    total = _count(pub, "SELECT count(*) FROM listing_issues", [])
    await run_job(job)
    assert _fix(pub, fix_id)["state"] == "verified_live"
    closed = {
        r[0]: r[1]
        for r in pub.rows(
            "SELECT id, resolution FROM listing_issues WHERE listing_id = %s"
            " AND source = 'health' AND status <> 'open'",
            [made.listing_id],
        )
    }
    ours = {i: closed.get(i) for i in (solved, merged, part, weak, unmeasured, warning)}
    done = None if newer_read else "revalidated_clean"
    assert ours == {
        solved: done,
        merged: done,
        part: None,
        weak: None,
        unmeasured: None,
        warning: None,
    }
    assert _count(pub, "SELECT count(*) FROM listing_issues", []) == total  # opened nothing
