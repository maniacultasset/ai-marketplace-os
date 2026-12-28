"""V2 week 2, T41: a listing Amazon no longer finds, against the real database.

1. a gone listing gives one alert at the first miss, while it is still published; the second look,
   the next daily read and the daily pass leave it as it is;
2. found again, the alert closes, also when the read equals one stored the same day;
3. one gone size of a listing is named, and only that one;
4. a not-found read closes no Amazon error.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
from app.core.config import get_settings

from . import factories as f
from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, pub
from .test_status_sync_job import _sku, _sync, first_miss_ago
from .test_status_sync_snapshots import SnapshotReads
from .test_status_sync_watch import age_snapshots, live, run_pass

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub"]

GONE = "Amazon no longer shows this listing. Check it in your Amazon seller account."


@pytest.fixture
def monitored(pub: PubWorld, monkeypatch: pytest.MonkeyPatch) -> SnapshotReads:
    import app.workers.status_sync as worker

    reads = SnapshotReads(pub, monkeypatch)
    settings = get_settings().model_copy(
        update={"listing_health_enabled": "on", "monitoring_enabled": "on"}
    )
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    return reads


def _alerts(pub: PubWorld, listing_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return pub.rows(
        "SELECT id, status, message, first_seen_at, last_seen_at, occurrences FROM listing_issues "
        "WHERE listing_id = %s AND source = 'monitor' ORDER BY created_at",
        [listing_id],
    )


async def test_a_gone_listing_gives_one_alert(
    api: httpx.AsyncClient, pub: PubWorld, monitored: SnapshotReads
) -> None:
    made = await live(api, pub)
    pub.fake.read_states[_sku(pub, made.listing_id)] = "gone"
    await _sync(pub, made.listing_id)
    (alert,) = _alerts(pub, made.listing_id)
    assert alert[1:3] == ("open", GONE)
    assert pub.listing(made.listing_id)["status"] == "published"
    first_miss_ago(pub, made.listing_id, 6)
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["status_reason"]) == ("blocked", "marketplace_action_required")
    assert _alerts(pub, made.listing_id) == [alert]
    await _sync(pub, made.listing_id)  # the next day's read is a watched one
    await run_pass(pub, made.listing_id)
    assert _alerts(pub, made.listing_id) == [alert]


async def test_a_found_again_listing_closes_the_alert(
    api: httpx.AsyncClient, pub: PubWorld, monitored: SnapshotReads
) -> None:
    made = await live(api, pub)  # its last snapshot is two days old, so the next one is stored
    sku = _sku(pub, made.listing_id)
    pub.fake.read_states[sku] = "gone"
    await _sync(pub, made.listing_id)
    pub.fake.read_states[sku] = "live"
    await _sync(pub, made.listing_id)
    await run_pass(pub, made.listing_id)
    (alert,) = _alerts(pub, made.listing_id)
    assert alert[1] == "resolved"
    assert pub.listing(made.listing_id)["status"] == "published"


async def test_found_again_unchanged_the_same_day_closes_the_alert(
    api: httpx.AsyncClient, pub: PubWorld, monitored: SnapshotReads
) -> None:
    made = await live(api, pub)
    stored = "SELECT count(*) FROM listing_snapshots WHERE listing_id = %s"
    await _sync(pub, made.listing_id)  # today's row
    before = pub.scalar(stored, [made.listing_id])
    sku = _sku(pub, made.listing_id)
    pub.fake.read_states[sku] = "gone"
    await _sync(pub, made.listing_id)
    pub.fake.read_states[sku] = "live"
    await _sync(pub, made.listing_id)
    assert pub.scalar(stored, [made.listing_id]) == before + 1
    await _sync(pub, made.listing_id)  # an ordinary look: nothing more is stored
    assert pub.scalar(stored, [made.listing_id]) == before + 1
    await run_pass(pub, made.listing_id)
    (alert,) = _alerts(pub, made.listing_id)
    assert alert[1] == "resolved"


async def test_one_gone_size_gives_an_alert(
    api: httpx.AsyncClient, pub: PubWorld, monitored: SnapshotReads
) -> None:
    made = await live(api, pub, sku="KURTA-FAM-01")
    children = pub.rows(
        "SELECT seller_sku FROM listing_items WHERE listing_id = %s AND item_role = 'child' "
        "ORDER BY seller_sku",
        [made.listing_id],
    )
    assert len(children) >= 2
    gone = children[-1][0]
    pub.fake.read_states[gone] = "gone"
    await _sync(pub, made.listing_id)
    (alert,) = _alerts(pub, made.listing_id)
    assert alert[1] == "open" and f"SKU {gone}" in alert[2]


async def test_a_gone_read_closes_no_amazon_error(
    api: httpx.AsyncClient, pub: PubWorld, monitored: SnapshotReads
) -> None:
    made = await live(api, pub)
    age_snapshots(pub, made.listing_id, timedelta(days=1))
    row = pub.listing(made.listing_id)
    old = f.listing_issue(
        pub.conn,
        row["tenant_id"],
        made.listing_id,
        source="amazon_adapter",
        field_path="listing",
        error_code="MARKETPLACE_UNKNOWN_ERROR",
        error_class="unknown",
    )
    pub.fake.read_states[_sku(pub, made.listing_id)] = "gone"
    await _sync(pub, made.listing_id)
    assert pub.rows("SELECT status FROM listing_issues WHERE id = %s", [old]) == [("open",)]
