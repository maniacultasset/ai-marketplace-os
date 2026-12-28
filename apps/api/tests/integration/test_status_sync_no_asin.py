"""A read of a just sent listing with no ASIN and no error, through the real Amazon adapter: Amazon
is still working on it. The listing stays published, the next read is planned, and a later good
read makes it live."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_and_run
from .review_support import Made
from .test_status_sync_not_buyable import _gap, _sku, _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]


async def _read_without_asin(api: httpx.AsyncClient, amz: AmzWorld) -> tuple[Made, str]:
    made = await approved(amz.pub)
    await publish_and_run(api, amz.pub, made)
    sku = _sku(amz.pub, made.listing_id)
    amz.state.spapi_get[sku] = "no_asin"
    await _sync(amz.pub, made.listing_id)
    return made, sku


async def test_no_asin_and_no_error_is_still_working(api: httpx.AsyncClient, amz: AmzWorld) -> None:
    made, _ = await _read_without_asin(api, amz)
    row = amz.pub.listing(made.listing_id)
    assert (row["status"], row["status_reason"], row["marketplace_state"]) == (
        "published",
        None,
        "processing",
    )
    assert row["external_id"] is None and row["live_confirmed_at"] is None
    assert row["sync_poll_count"] == 1
    assert timedelta(0) < _gap(amz.pub, made.listing_id) <= timedelta(minutes=8)
    (sub,) = amz.pub.submissions(made.listing_id)
    assert sub["outcome"] == "accepted"
    assert amz.pub.scalar("SELECT count(*) FROM human_tasks WHERE status = 'open'") == 0


async def test_a_later_good_read_makes_it_live(api: httpx.AsyncClient, amz: AmzWorld) -> None:
    made, sku = await _read_without_asin(api, amz)
    await _sync(amz.pub, made.listing_id)
    assert amz.pub.listing(made.listing_id)["sync_poll_count"] == 2
    amz.state.spapi_get[sku] = "buyable"
    await _sync(amz.pub, made.listing_id)
    row = amz.pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"], row["live_version_id"]) == (
        "published",
        "live",
        made.version_id,
    )
    assert row["external_id"]
    assert amz.writes() == 1  # read again, never sent again
