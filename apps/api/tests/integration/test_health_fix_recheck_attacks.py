"""v2-5 tester re-check (round 2) of fix round 1 (F1, F5), on the stub and the in-process fake:

- F1 race: a verify scan queued while the fix was live, then a later edit approved by a second
  member and published over the fix, closes the fix as superseded at the next sync; the queued
  verify scan ending afterwards never moves it (no `verified_live`, no Inbox warning);
- F5: `GET /listing-health/fixes` and `GET /listing-health/fixes/{id}` agree on the state and on
  `verify_failed_reason` (`superseded` here, `not_live` for a fix the marketplace never showed).
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, pub, publish_and_run
from .review_support import REVIEWER, Made, edited, run_job
from .test_health_fix_e2e_stub import (
    _fix,
    _published_fix,
    _read,
    demo_defs,
    world,
)
from .test_status_sync_job import _sync
from .test_status_sync_snapshots import SnapshotReads

pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]
__all__ = ["demo_defs", "pub", "world"]

FIXES = "/api/v1/listing-health/fixes"


def _warnings(pub: PubWorld, listing: Any) -> int:
    return int(
        pub.scalar(
            "SELECT count(*) FROM listing_issues WHERE listing_id = %s"
            " AND error_code = 'FIX_VERIFY_FAILED'",
            [listing],
        )
    )


async def _listed(api: httpx.AsyncClient, pub: PubWorld, listing: Any) -> list[dict[str, Any]]:
    got = await api.get(f"{FIXES}?listing_id={listing}", headers=_read(pub))
    assert got.status_code == 200, got.text
    return list(got.json()["data"])


async def test_a_verify_scan_queued_before_a_later_published_edit_never_moves_the_closed_fix(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    from app.repositories.uow import tenant_uow
    from app.services.review import ReviewItem, approve_batch

    made, sku, fix_id, new_title = await _published_fix(api, pub, world)
    world.titles[sku] = new_title  # the marketplace shows the fix: a verify scan is queued
    await _sync(pub, made.listing_id)
    verify_job = pub.scalar(
        "SELECT id FROM job_runs WHERE kind = 'health_scan' AND payload_json->>'fix_id' = %s",
        [fix_id],
    )
    assert verify_job is not None
    # before that scan runs, a seller edit of the fix version is approved by a second member,
    # published and live
    drafted = _fix(pub, fix_id)["after_version_id"]
    mine = await edited(api, pub.world, Made(made.listing_id, drafted, made.job_id))
    principal = pub.world.principal(REVIEWER)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        outcome = await approve_batch(
            uow,
            principal,
            [ReviewItem(made.listing_id, mine.version_id, "approve")],
            http_key=str(uuid.uuid4()),
        )
    assert outcome.items[0].http_status == 200, outcome.items[0]
    await publish_and_run(api, pub, mine)
    world.titles[sku] = str(
        pub.scalar(
            "SELECT content_json #>> '{content,title}' FROM listing_versions WHERE id = %s",
            [mine.version_id],
        )
    )
    await _sync(pub, made.listing_id)
    assert _fix(pub, fix_id)["state"] == "verify_failed"
    # the stale verify scan ends now: the closed fix does not move and gets no warning
    await run_job(verify_job)
    fix = _fix(pub, fix_id)
    assert fix["state"] == "verify_failed", fix["state"]
    assert _warnings(pub, made.listing_id) == 0
    got = await api.get(f"{FIXES}/{fix_id}", headers=_read(pub))
    assert got.status_code == 200, got.text
    assert (got.json()["state"], got.json()["verify_failed_reason"]) == (
        "verify_failed",
        "superseded",
    )
    listed = [d for d in await _listed(api, pub, made.listing_id) if d["id"] == fix_id]
    assert len(listed) == 1
    assert (listed[0]["state"], listed[0]["verify_failed_reason"]) == (
        "verify_failed",
        "superseded",
    )


async def test_the_fix_list_says_not_live_for_a_fix_the_marketplace_never_showed(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    made, _, fix_id, _ = await _published_fix(api, pub, world)
    await _sync(pub, made.listing_id)  # the old title still live: wait
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE optimization_versions SET published_at = now() - interval '73 hours'"
            " WHERE id = %s",
            [fix_id],
        )
    await _sync(pub, made.listing_id)
    assert _fix(pub, fix_id)["state"] == "verify_failed"
    assert _warnings(pub, made.listing_id) == 1
    listed = [d for d in await _listed(api, pub, made.listing_id) if d["id"] == fix_id]
    got = (await api.get(f"{FIXES}/{fix_id}", headers=_read(pub))).json()
    assert listed[0]["verify_failed_reason"] == got["verify_failed_reason"] == "not_live"
    failed = await api.get(f"{FIXES}?state=verify_failed", headers=_read(pub))
    assert fix_id in [d["id"] for d in failed.json()["data"]]
    published = await api.get(f"{FIXES}?state=published", headers=_read(pub))
    assert fix_id not in [d["id"] for d in published.json()["data"]]
