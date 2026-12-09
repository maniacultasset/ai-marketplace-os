"""v2-5 tester attacks on verify-live (AC12, AC13), end to end on the stub and the in-process fake:

- a new marketplace ERROR on the SKU after the publish -> `verify_failed` at once (no wait for
  the window) with one inert `FIX_VERIFY_FAILED` Inbox warning; a sync after that terminal state
  records no further `fix_verify` row, queues no verify scan and writes no second warning;
- a verify scan whose evaluator fails leaves the fix `published` and the next sync queues a new
  verify scan.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.workers import health_seam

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
