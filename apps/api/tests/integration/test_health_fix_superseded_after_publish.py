"""v2-5 fix round 1 (F1; tester repro `test_published_fix_superseded_by_edit.py`): a `published`
fix that a later seller edit replaces on the marketplace (approved by a second member, published,
live) is closed as superseded, never blamed on the marketplace:

- the next sync closes it at once (no 72 h wait), with no `FIX_VERIFY_FAILED` Inbox warning and
  no live match against the old fix version; `GET /listing-health/fixes/{id}` says
  `verify_failed` with `verify_failed_reason` `superseded`;
- the listing takes a new fix straight away (no `LISTING_BUSY`);
- the tester's original case (the window passed too) ends the same way.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, pub, publish_and_run
from .review_support import REVIEWER, Made, edited
from .test_health_fix_e2e_stub import (
    OWNER,
    SCANS,
    _fix,
    _published_fix,
    _read,
    _scan_listing,
    demo_defs,
    world,
)
from .test_status_sync_job import _sync
from .test_status_sync_snapshots import SnapshotReads

pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]
__all__ = ["demo_defs", "pub", "world"]


def _warnings(pub: PubWorld, listing: Any) -> int:
    return int(
        pub.scalar(
            "SELECT count(*) FROM listing_issues WHERE listing_id = %s"
            " AND error_code = 'FIX_VERIFY_FAILED'",
            [listing],
        )
    )


async def _edit_published_over_the_fix(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> tuple[Made, str]:
    """A published fix, then a seller edit of its version approved by a second member, published
    and live: (made, fix id)."""
    from app.repositories.uow import tenant_uow
    from app.services.review import ReviewItem, approve_batch

    made, sku, fix_id, _ = await _published_fix(api, pub, world)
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
    assert pub.listing(made.listing_id)["published_version_id"] == mine.version_id
    assert _fix(pub, fix_id)["state"] == "published"
    world.titles[sku] = str(
        pub.scalar(
            "SELECT content_json #>> '{content,title}' FROM listing_versions WHERE id = %s",
            [mine.version_id],
        )
    )
    return made, fix_id


async def test_a_later_published_edit_closes_the_fix_as_superseded_at_the_next_sync(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    made, fix_id = await _edit_published_over_the_fix(api, pub, world)
    await _sync(pub, made.listing_id)  # well inside the 72 h window
    assert _fix(pub, fix_id)["state"] == "verify_failed"
    assert _warnings(pub, made.listing_id) == 0
    got = await api.get(f"/api/v1/listing-health/fixes/{fix_id}", headers=_read(pub))
    assert got.status_code == 200, got.text
    assert got.json()["state"] == "verify_failed"
    assert got.json()["verify_failed_reason"] == "superseded"
    # no verify scan is queued for the old fix version
    queued = (
        "SELECT count(*) FROM job_runs WHERE kind = 'health_scan' AND payload_json->>'fix_id' = %s"
    )
    assert pub.scalar(queued, [fix_id]) == 0
    # the listing is free for a new fix: no open fix row, and a new request passes the busy gate
    # (the edited title leaves the stub report nothing a fix writes, so it ends at step 7)
    open_fixes = (
        "SELECT count(*) FROM optimization_versions WHERE listing_id = %s"
        " AND state IN ('proposed', 'validated', 'approved', 'published')"
    )
    assert pub.scalar(open_fixes, [made.listing_id]) == 0
    scan_id = await _scan_listing(api, pub, made.listing_id)
    again = await api.post(
        f"{SCANS}/{scan_id}/fix",
        json=None,
        headers=pub.world.headers(OWNER, str(uuid.uuid4())),
    )
    assert again.status_code in (202, 422), again.text
    if again.status_code == 422:
        assert again.json()["error"]["details"][0]["loc"] == ["body", "issue_keys"]


async def test_a_later_edit_published_over_a_published_fix_is_never_blamed_on_the_marketplace(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    """The tester's repro: the same, with the fix's window already past at the sync."""
    made, fix_id = await _edit_published_over_the_fix(api, pub, world)
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE optimization_versions SET published_at = now() - interval '73 hours'"
            " WHERE id = %s",
            [fix_id],
        )
    await _sync(pub, made.listing_id)
    assert (_fix(pub, fix_id)["state"], _warnings(pub, made.listing_id)) == ("verify_failed", 0)
