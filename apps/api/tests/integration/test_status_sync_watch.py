"""V2 week 2, T40: the daily check goes on after an edit, a refusal or a block, against the real
database. A watched read only looks: it stores a snapshot (origin `monitor`) and the next slot.

1. an edited live listing is read again, and its row, versions, items, submissions, issues and
   jobs stay as they were;
2. a refused and a blocked listing whose copy is good again close their open monitor alert;
3. the sweep gives a listing with an empty slot one moment in the next 24 hours, once;
4. a published edit while the read was running saves nothing;
5. the runbook's rollback statement clears the slots of refused and blocked listings, no others.
"""

from __future__ import annotations

import re
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.core.config import get_settings
from app.repositories.uow import tenant_uow

from . import factories as f
from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, pub
from .review_support import edited
from .test_status_sync_issues import _published
from .test_status_sync_job import _sku, _sync
from .test_status_sync_snapshots import SnapshotReads

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub"]

MAY_MOVE = {"next_sync_at", "last_synced_at", "updated_at"}


async def live(api: httpx.AsyncClient, pub: PubWorld, sku: str | None = None) -> Any:
    """A published listing Kuinn has read live, its first snapshot two days old."""
    made = await _published(api, pub, sku=sku)
    skus = "SELECT seller_sku FROM listing_items WHERE listing_id = %s"
    for (item,) in pub.rows(skus, [made.listing_id]):
        pub.fake.read_states[item] = "live"
    await _sync(pub, made.listing_id)
    assert pub.listing(made.listing_id)["live_confirmed_at"] is not None
    age_snapshots(pub, made.listing_id, timedelta(days=2))
    return made


def age_snapshots(pub: PubWorld, listing_id: uuid.UUID, by: timedelta) -> None:
    """The rows are append-only for the app; the admin connection of the test moves them back."""
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE listing_snapshots SET fetched_at = fetched_at - %s, "
            "created_at = created_at - %s WHERE listing_id = %s",
            [by, by, listing_id],
        )


def origins(pub: PubWorld, listing_id: uuid.UUID) -> list[str]:
    return [
        str(r[0])
        for r in pub.rows(
            "SELECT origin FROM listing_snapshots WHERE listing_id = %s ORDER BY fetched_at",
            [listing_id],
        )
    ]


async def run_pass(pub: PubWorld, listing_id: uuid.UUID) -> dict[str, Any]:
    from app.workers.monitor_jobs import monitor_account

    row = pub.listing(listing_id)
    async with tenant_uow(row["tenant_id"]) as uow:
        return await monitor_account(
            uow,
            account_id=row["marketplace_account_id"],
            marketplace="amazon",
            job_id=uuid.uuid4(),
            settings=get_settings(),
        )


def _world(pub: PubWorld, listing_id: uuid.UUID) -> dict[str, Any]:
    """Everything a look must leave as it is."""
    row = {k: v for k, v in pub.listing(listing_id).items() if k not in MAY_MOVE}
    tables = {
        "items": "SELECT * FROM listing_items WHERE listing_id = %s ORDER BY id",
        "versions": "SELECT id, approved_by_user_id FROM listing_versions WHERE listing_id = %s "
        "ORDER BY id",
        "submissions": "SELECT id, outcome FROM listing_submissions WHERE listing_id = %s "
        "ORDER BY id",
        "issues": "SELECT id, status, message FROM listing_issues WHERE listing_id = %s ORDER BY id",
        "jobs": "SELECT id, kind FROM job_runs WHERE listing_id = %s "
        "AND kind <> 'listing_status_sync' ORDER BY id",
    }
    return {"listing": row, **{k: pub.rows(sql, [listing_id]) for k, sql in tables.items()}}


async def test_a_watched_read_never_changes_the_draft(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    SnapshotReads(pub, monkeypatch)
    made = await live(api, pub)
    await edited(api, pub.world, made)
    before = _world(pub, made.listing_id)
    assert before["listing"]["status"] != "published"
    job = await _sync(pub, made.listing_id)
    assert _world(pub, made.listing_id) == before
    assert origins(pub, made.listing_id) == ["status_sync", "monitor"]
    gap = pub.scalar("SELECT next_sync_at - now() FROM listings WHERE id = %s", [made.listing_id])
    assert timedelta(hours=23) < gap < timedelta(hours=26)
    assert pub.job(job)["result_json"] == {"skus": 1, "watch": True}
    scans = "SELECT count(*) FROM job_runs WHERE tenant_id = %s AND kind = 'health_scan'"
    assert pub.scalar(scans, [before["listing"]["tenant_id"]]) == 0


@pytest.mark.parametrize("state", ["rejected", "inactive"])
async def test_a_refused_listing_that_is_good_again_closes_its_alert(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    SnapshotReads(pub, monkeypatch)
    made = await live(api, pub)
    sku = _sku(pub, made.listing_id)
    if state == "rejected":  # as such a listing was stored before its reads went on by themselves
        with pub.conn.transaction():
            pub.conn.execute("SET LOCAL session_replication_role = replica")
            pub.conn.execute(
                "UPDATE listings SET status = 'failed', status_reason = 'marketplace_rejected', "
                "marketplace_state = 'rejected', next_sync_at = NULL WHERE id = %s",
                [made.listing_id],
            )
    else:
        pub.fake.read_states[sku] = state
        await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert row["status"] in ("failed", "blocked") and row["next_sync_at"] is None
    alert = f.listing_issue(
        pub.conn,
        row["tenant_id"],
        made.listing_id,
        source="monitor",
        field_path="listing",
        error_code="LISTING_NOT_BUYABLE",
        error_class="compliance_error",
        severity="warning",
        dedupe_key=f"monitor|listing|LISTING_NOT_BUYABLE|sku:{sku}",
    )
    old = f.listing_issue(
        pub.conn,
        row["tenant_id"],
        made.listing_id,
        source="amazon_adapter",
        field_path="listing",
        error_code="MARKETPLACE_UNKNOWN_ERROR",
        error_class="compliance_error",
    )
    age_snapshots(pub, made.listing_id, timedelta(days=2))
    pub.fake.read_states[sku] = "live"
    await _sync(pub, made.listing_id)
    assert origins(pub, made.listing_id)[-1] == "monitor"
    await run_pass(pub, made.listing_id)
    for issue in (alert, old):
        closed = pub.rows("SELECT status, resolution FROM listing_issues WHERE id = %s", [issue])
        assert closed == [("resolved", "marketplace_cleared")]
    # Kuinn's own status is not the read's to move
    assert pub.listing(made.listing_id)["status"] == row["status"]


async def test_the_sweep_fills_an_empty_slot_once(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import periodic

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "off")
    get_settings.cache_clear()
    SnapshotReads(pub, monkeypatch)
    made = await live(api, pub)
    await edited(api, pub.world, made)
    clear = "UPDATE listings SET next_sync_at = NULL WHERE id = %s"
    pub.conn.execute(clear, [made.listing_id])
    assert await periodic.fill_watch_slots() == 0  # the snapshots are off for this scheduler
    settings = get_settings().model_copy(update={"listing_health_enabled": "on"})
    monkeypatch.setattr(periodic, "get_settings", lambda: settings)
    assert await periodic.fill_watch_slots() == 1
    gap = pub.scalar("SELECT next_sync_at - now() FROM listings WHERE id = %s", [made.listing_id])
    assert timedelta(minutes=-1) < gap <= timedelta(hours=24)
    assert await periodic.fill_watch_slots() == 0
    pub.conn.execute(
        "UPDATE listings SET next_sync_at = NULL, paused_at = now() WHERE id = %s",
        [made.listing_id],
    )
    assert await periodic.fill_watch_slots() == 0


async def test_an_edit_during_the_read_saves_nothing(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = SnapshotReads(pub, monkeypatch)
    made = await live(api, pub)
    await edited(api, pub.world, made)

    def published_meanwhile() -> None:
        pub.conn.execute(
            "UPDATE listings SET last_published_at = now() WHERE id = %s", [made.listing_id]
        )

    reads.on_read = published_meanwhile
    await _sync(pub, made.listing_id)
    assert origins(pub, made.listing_id) == ["status_sync"]
    assert pub.listing(made.listing_id)["next_sync_at"] is not None


@pytest.mark.parametrize(
    ("columns", "cleared"),
    [
        ("status = 'blocked', status_reason = 'marketplace_action_required'", True),
        ("status = 'failed', status_reason = 'marketplace_rejected'", True),
        ("status = 'failed', status_reason = 'publish_partial'", False),
        (
            "status = 'failed', status_reason = 'marketplace_rejected', "
            "marketplace_state = 'rejected', live_confirmed_at = NULL",
            False,
        ),
        ("status = 'published', status_reason = NULL", False),
    ],
)
async def test_the_rollback_statement_clears_only_the_slots_of_the_daily_look(
    api: httpx.AsyncClient,
    pub: PubWorld,
    monkeypatch: pytest.MonkeyPatch,
    repo_root: Path,
    columns: str,
    cleared: bool,
) -> None:
    SnapshotReads(pub, monkeypatch)
    made = await live(api, pub)
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            f"UPDATE listings SET {columns}, next_sync_at = now() WHERE id = %s",  # noqa: S608
            [made.listing_id],
        )
    runbook = (repo_root / "docs/runbooks/V2-RELEASE.md").read_text(encoding="utf-8")
    before = pub.listing(made.listing_id)
    pub.conn.execute(rollback_statement(runbook))
    after = pub.listing(made.listing_id)
    assert (after["next_sync_at"] is None) is cleared
    keep = {"next_sync_at", "updated_at"}
    assert {k: v for k, v in after.items() if k not in keep} == {
        k: v for k, v in before.items() if k not in keep
    }


def rollback_statement(runbook: str) -> str:
    found = re.findall(r"UPDATE listings SET next_sync_at = NULL[^;]*;", runbook)
    assert len(found) == 1
    return str(found[0])
