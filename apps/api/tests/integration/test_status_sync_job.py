"""S21 T21, T22 (DW7; AC10, AC14; D7; CP5): the `listing_status_sync` job over the reader, its
writes, and the per-minute scheduler."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from mkos_schemas.codes import ErrorCode

from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, approved, pub, publish_and_run, run_job

UNCONFIRMED = (
    'Amazon has not confirmed this yet. Kuinn checks once a day. Press "Check status now" to look '
    "sooner."
)
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub"]


def _sku(pub: PubWorld, listing_id: uuid.UUID) -> str:
    return str(
        pub.scalar("SELECT seller_sku FROM listing_items WHERE listing_id = %s", [listing_id])
    )


def _due(pub: PubWorld, listing_id: uuid.UUID) -> None:
    pub.conn.execute(
        "UPDATE listings SET next_sync_at = now() - interval '1 second' WHERE id = %s",
        [listing_id],
    )


async def _sync(pub: PubWorld, listing_id: uuid.UUID) -> Any:
    """One scheduler pass for the due listing, then its sync job."""
    from app.workers.periodic import schedule_status_sync

    _due(pub, listing_id)
    assert await schedule_status_sync() >= 1
    job = pub.scalar(
        "SELECT id FROM job_runs WHERE listing_id = %s AND kind = 'listing_status_sync' "
        "AND status = 'queued'",
        [listing_id],
    )
    assert job is not None
    assert pub.listing(listing_id)["next_sync_at"] is None
    await run_job(job)
    return job


def first_miss_ago(pub: PubWorld, listing_id: uuid.UUID, hours: int) -> None:
    """The items not found yet were first not found `hours` ago."""
    pub.conn.execute(
        "UPDATE listing_items SET state_changed_at = now() - make_interval(hours => %s) "
        "WHERE listing_id = %s AND marketplace_state = 'removed'",
        [hours, listing_id],
    )


def _hours_to_next_read(pub: PubWorld, listing_id: uuid.UUID) -> float:
    return float(
        pub.scalar(
            "SELECT extract(epoch FROM next_sync_at - now()) / 3600 FROM listings WHERE id = %s",
            [listing_id],
        )
    )


async def test_published_not_live_until_sync(api: httpx.AsyncClient, pub: PubWorld) -> None:
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    response = await api.get(
        f"/api/v1/listings/{made.listing_id}", headers=pub.world.headers("operator@acme.test")
    )
    body = response.json()
    assert (body["status"], body["marketplace_state"], body["live_url"]) == (
        "published",
        "processing",
        None,
    )


async def test_status_sync_live(api: httpx.AsyncClient, pub: PubWorld) -> None:
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    pub.fake.read_states[_sku(pub, made.listing_id)] = "live"
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"], row["live_version_id"]) == (
        "published",
        "live",
        made.version_id,
    )
    assert row["live_confirmed_at"] is not None and row["last_synced_at"] is not None
    assert row["last_event"] == "sync" and row["next_sync_at"] is not None
    item = pub.rows(
        "SELECT marketplace_state, live_version_id, external_id FROM listing_items "
        "WHERE listing_id = %s",
        [made.listing_id],
    )
    assert item[0][0] == "live" and item[0][1] == made.version_id and item[0][2]
    (sub,) = pub.submissions(made.listing_id)
    assert sub["outcome"] == "live"


async def test_status_sync_processing_counts_then_waits_daily(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    """The 9th counted poll with no terminal state: still `published`, the send still `accepted`,
    one read a day, and the step says so. "Check status" works, nothing is sent again, and a
    later read makes it live."""
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    pub.fake.read_states[_sku(pub, made.listing_id)] = "processing"
    headers = pub.world.headers("owner@acme.test")
    step = f"/api/v1/listings/{made.listing_id}/resolution"
    before = pub.listing(made.listing_id)["last_event_at"]
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["sync_poll_count"], row["last_event_at"]) == (1, before)  # write economy
    assert (await api.get(step, headers=headers)).json()["next_step"]["text"] == ""
    calls = len(pub.fake.calls)
    pub.conn.execute("UPDATE listings SET sync_poll_count = 8 WHERE id = %s", [made.listing_id])
    for _ in range(2):  # the ninth, and the day after
        await _sync(pub, made.listing_id)
        row = pub.listing(made.listing_id)
        assert (row["status"], row["status_reason"], row["marketplace_state"]) == (
            "published",
            None,
            "processing",
        )
        assert (row["sync_poll_count"], row["last_event_at"]) == (9, before)
        hours = pub.scalar(
            "SELECT extract(epoch FROM next_sync_at - now()) / 3600 FROM listings WHERE id = %s",
            [made.listing_id],
        )
        assert 23.9 < float(hours) < 25.1
        told = (await api.get(step, headers=headers)).json()["next_step"]
        assert (told["kind"], told["text"]) == ("none", UNCONFIRMED)
    (sub,) = pub.submissions(made.listing_id)
    assert (sub["outcome"], sub["error_code"]) == ("accepted", None)

    pressed = await api.post(
        f"/api/v1/listings/{made.listing_id}/refresh-status",
        headers={**headers, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert pressed.status_code == 202, pressed.text
    pub.fake.read_states[_sku(pub, made.listing_id)] = "live"
    await run_job(uuid.UUID(pressed.json()["job_id"]))
    row = pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"]) == ("published", "live")
    (sub,) = pub.submissions(made.listing_id)
    assert sub["outcome"] == "live"
    assert len(pub.fake.calls) == calls  # only reads
    assert (await api.get(step, headers=headers)).json()["next_step"]["text"] == ""


async def test_status_sync_rejected_failed(api: httpx.AsyncClient, pub: PubWorld) -> None:
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    pub.fake.read_states[_sku(pub, made.listing_id)] = "rejected"
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["status_reason"]) == ("failed", "marketplace_rejected")
    assert pub.submissions(made.listing_id)[0]["outcome"] == "rejected"


async def test_status_sync_removed_blocked(api: httpx.AsyncClient, pub: PubWorld) -> None:
    """One "not found" only sets the next look; the one some hours later ends the listing."""
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    sku = _sku(pub, made.listing_id)
    pub.fake.read_states[sku] = "live"
    await _sync(pub, made.listing_id)
    before = pub.listing(made.listing_id)
    pub.fake.read_states[sku] = "gone"
    jobs = pub.scalar("SELECT count(*) FROM job_runs WHERE kind <> 'listing_status_sync'")
    calls = len(pub.fake.calls)
    may_move = {"last_synced_at", "next_sync_at", "updated_at"}
    for hours in (0, 1):  # the first miss, then somebody looks again an hour later
        first_miss_ago(pub, made.listing_id, hours)
        await _sync(pub, made.listing_id)
        row = pub.listing(made.listing_id)
        assert {k for k in row if row[k] != before[k]} <= may_move
        assert (row["status"], row["marketplace_state"]) == ("published", "live")
        assert 5.5 - hours < _hours_to_next_read(pub, made.listing_id) <= 6 - hours
        states = "SELECT marketplace_state FROM listing_items WHERE listing_id = %s"
        assert pub.rows(states, [made.listing_id]) == [("removed",)]
    first_miss_ago(pub, made.listing_id, 6)
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["status_reason"], row["marketplace_state"]) == (
        "blocked",
        "marketplace_action_required",
        "removed",
    )
    # nothing was sent, and no other job started
    assert len(pub.fake.calls) == calls
    now = pub.scalar("SELECT count(*) FROM job_runs WHERE kind <> 'listing_status_sync'")
    assert now == jobs


async def test_status_sync_found_again_goes_on(api: httpx.AsyncClient, pub: PubWorld) -> None:
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    sku = _sku(pub, made.listing_id)
    pub.fake.read_states[sku] = "live"
    await _sync(pub, made.listing_id)
    pub.fake.read_states[sku] = "gone"
    await _sync(pub, made.listing_id)
    first_miss_ago(pub, made.listing_id, 6)
    pub.fake.read_states[sku] = "live"
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"]) == ("published", "live")
    assert _hours_to_next_read(pub, made.listing_id) > 23
    pub.fake.read_states[sku] = "gone"  # and this one is a first miss again
    await _sync(pub, made.listing_id)
    assert pub.listing(made.listing_id)["status"] == "published"
    assert len(pub.submissions(made.listing_id)) == 1


async def test_status_sync_a_family_not_found_once_goes_on(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await approved(pub, sku="KURTA-FAM-01")
    await publish_and_run(api, pub, made)
    skus = [
        str(r[0])
        for r in pub.rows(
            "SELECT seller_sku FROM listing_items WHERE listing_id = %s ORDER BY seller_sku",
            [made.listing_id],
        )
    ]
    for sku in skus:
        pub.fake.read_states[sku] = "live"
    await _sync(pub, made.listing_id)
    for sku in skus:
        pub.fake.read_states[sku] = "gone"
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"]) == ("published", "live")
    first_miss_ago(pub, made.listing_id, 6)
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"]) == ("blocked", "removed")


async def test_status_sync_partial_listing_items_synced(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    """D7: a `failed/publish_partial` listing's items are synced; its status stays."""
    made = await approved(pub)
    pub.fake.set_fail_fields({"content.title": ("T", "t", ErrorCode.RATE_LIMITED)})
    await publish_and_run(api, pub, made)
    pub.fake.read_states[_sku(pub, made.listing_id)] = "live"
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["status_reason"], row["marketplace_state"]) == (
        "failed",
        "publish_partial",
        "live",
    )


async def test_status_sync_slot_fires_once_two_workers(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    """Two scheduler passes over one due slot enqueue one job (the first sets `next_sync_at`
    NULL in the enqueue transaction)."""
    import asyncio

    from app.workers.periodic import schedule_status_sync

    made = await approved(pub)
    await publish_and_run(api, pub, made)
    _due(pub, made.listing_id)
    results = await asyncio.gather(schedule_status_sync(), schedule_status_sync())
    assert sum(results) == 1
    assert (
        pub.scalar(
            "SELECT count(*) FROM job_runs WHERE listing_id = %s AND kind = 'listing_status_sync'",
            [made.listing_id],
        )
        == 1
    )


@pytest.mark.parametrize("column", ["paused_at", "archived_at"])
async def test_status_sync_paused_archived_never(
    api: httpx.AsyncClient, pub: PubWorld, column: str
) -> None:
    from app.workers.periodic import schedule_status_sync

    made = await approved(pub)
    await publish_and_run(api, pub, made)
    _due(pub, made.listing_id)
    sql = f"UPDATE listings SET {column} = now() WHERE id = %s"  # noqa: S608
    pub.conn.execute(sql, [made.listing_id])
    assert await schedule_status_sync() == 0


async def test_status_sync_suspended_tenant_never(api: httpx.AsyncClient, pub: PubWorld) -> None:
    from app.workers.periodic import schedule_status_sync

    made = await approved(pub)
    await publish_and_run(api, pub, made)
    _due(pub, made.listing_id)
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE tenants SET status = 'suspended' WHERE id = %s", [pub.world.tenant("acme")]
        )
    assert await schedule_status_sync() == 0


async def test_status_sync_job_no_user_audit_ok(api: httpx.AsyncClient, pub: PubWorld) -> None:
    """A scheduled sync has no `created_by`: its writes run with no user GUC."""
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    pub.fake.read_states[_sku(pub, made.listing_id)] = "live"
    job = await _sync(pub, made.listing_id)
    row = pub.job(job)
    assert (row["created_by"], row["status"]) == (None, "succeeded")


async def test_status_sync_dead_letter_counts(api: httpx.AsyncClient, pub: PubWorld) -> None:
    from app.adapters.base import MarketplaceUnavailable
    from mkos_schemas.errors import ErrorReport

    made = await approved(pub)
    await publish_and_run(api, pub, made)

    async def down(*a: Any, **k: Any) -> Any:
        raise MarketplaceUnavailable(ErrorReport(status="failed"))

    pub.fake.get_listing = down
    from app.workers.periodic import schedule_status_sync

    _due(pub, made.listing_id)
    await schedule_status_sync()
    job = pub.scalar(
        "SELECT id FROM job_runs WHERE listing_id = %s AND kind = 'listing_status_sync'",
        [made.listing_id],
    )
    for _ in range(3):
        try:
            await run_job(job)
        except Exception as exc:
            assert type(exc).__name__ == "RetryLater"
    assert pub.job(job)["status"] == "dead_letter"
    row = pub.listing(made.listing_id)
    assert row["sync_poll_count"] == 1 and row["next_sync_at"] is not None


@pytest.mark.parametrize("polls", [8, 9])
async def test_status_sync_dead_letter_at_nine_is_tried_the_next_day(
    api: httpx.AsyncClient, pub: PubWorld, polls: int
) -> None:
    from app.adapters.base import MarketplaceUnavailable
    from mkos_schemas.errors import ErrorReport

    made = await approved(pub)
    await publish_and_run(api, pub, made)
    pub.conn.execute(
        "UPDATE listings SET sync_poll_count = %s WHERE id = %s", [polls, made.listing_id]
    )

    async def down(*a: Any, **k: Any) -> Any:
        raise MarketplaceUnavailable(ErrorReport(status="failed"))

    pub.fake.get_listing = down
    from app.workers.periodic import schedule_status_sync

    _due(pub, made.listing_id)
    await schedule_status_sync()
    job = pub.scalar(
        "SELECT id FROM job_runs WHERE listing_id = %s AND kind = 'listing_status_sync'",
        [made.listing_id],
    )
    for _ in range(3):
        try:
            await run_job(job)
        except Exception as exc:
            assert type(exc).__name__ == "RetryLater"
    assert pub.job(job)["status"] == "dead_letter"
    row = pub.listing(made.listing_id)
    assert (row["status"], row["status_reason"], row["sync_poll_count"]) == ("published", None, 9)
    assert row["next_sync_at"] is not None
    (sub,) = pub.submissions(made.listing_id)
    assert sub["outcome"] == "accepted"
