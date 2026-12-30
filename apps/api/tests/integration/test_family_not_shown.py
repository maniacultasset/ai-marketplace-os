"""A size the marketplace accepted and never showed [DB]: the seller is told once, a day after the
send, until it is shown. A size the marketplace refused is not called accepted."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.core.config import get_settings
from app.services.monitoring.inbox import gone_text

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_one
from .review_support import OWNER
from .test_family_long_path import _refuses, _takes_all
from .test_family_stop_points import Family, Line, _new, line
from .test_family_third_send import _press
from .test_first_refusals import _sku
from .test_publish_identifiers import _new_version
from .test_status_sync_gone import _alerts
from .test_status_sync_job import _hours_to_next_read
from .test_status_sync_not_buyable import _sync
from .test_status_sync_watch import run_pass

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "line"]


@pytest.fixture(autouse=True)
def _monitored(amz: AmzWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.status_sync as worker

    settings = get_settings().model_copy(
        update={"listing_health_enabled": "on", "monitoring_enabled": "on"}
    )
    monkeypatch.setattr(worker, "get_settings", lambda: settings)


def _told(sku: str) -> str:
    return (
        f"Amazon accepted the SKU {sku} more than a day ago but does not show it yet. Check it in "
        "Seller Central."
    )


def _answered_ago(amz: AmzWorld, one: Any, hours: int) -> None:
    """The last send got its answer `hours` ago."""
    with amz.pub.conn.transaction():
        amz.pub.conn.execute("SET LOCAL session_replication_role = replica")
        amz.pub.conn.execute(
            "UPDATE listing_submissions SET responded_at = now() - make_interval(hours => %s), "
            "resolved_at = resolved_at - (responded_at - (now() - make_interval(hours => %s))) "
            "WHERE listing_id = %s AND responded_at IS NOT NULL",
            [hours, hours, one.made.listing_id if isinstance(one, Family) else one.listing_id],
        )


def _states(amz: AmzWorld, one: Family) -> dict[str, str]:
    return dict(
        amz.pub.rows(
            "SELECT seller_sku, marketplace_state FROM listing_items WHERE listing_id = %s",
            [one.made.listing_id],
        )
    )


async def _hidden(
    api: httpx.AsyncClient, amz: AmzWorld, *, sold: bool = True
) -> tuple[Family, str]:
    """An accepted family of which the marketplace shows every size but one."""
    one = await _new(amz)
    await _press(api, amz, one.made)
    lost = one.sizes[1]
    for sku in one.sizes:
        amz.state.spapi_get[sku] = "gone" if sku == lost else "buyable" if sold else "discoverable"
    return one, lost


@pytest.mark.parametrize("sold", [True, False], ids=["the others on sale", "the others wait"])
async def test_an_accepted_size_never_shown_gives_one_alert_after_a_day(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, sold: bool
) -> None:
    one, lost = await _hidden(api, amz, sold=sold)
    await _sync(amz.pub, one.made.listing_id)
    _answered_ago(amz, one, 23)
    await _sync(amz.pub, one.made.listing_id)
    assert _alerts(amz.pub, one.made.listing_id) == []
    _answered_ago(amz, one, 25)
    assert _hours_to_next_read(amz.pub, one.made.listing_id) <= 25  # a read comes within the day
    await _sync(amz.pub, one.made.listing_id)
    (alert,) = _alerts(amz.pub, one.made.listing_id)
    assert alert[1:3] == ("open", _told(lost))
    await _sync(amz.pub, one.made.listing_id)
    await run_pass(amz.pub, one.made.listing_id)
    assert _alerts(amz.pub, one.made.listing_id) == [alert]
    listing = amz.pub.listing(one.made.listing_id)
    assert listing["status"] == "published"
    head = amz.world.headers(OWNER)
    got = await api.get(f"/api/v1/issues?listing_id={one.made.listing_id}", headers=head)
    assert got.status_code == 200, got.text
    (row,) = [i for i in got.json()["data"] if i["source"] == "monitor"]
    assert (row["kind"], row["severity"]) == ("not_for_sale", "warning")


@pytest.mark.parametrize("mode", ["buyable", "discoverable"])
async def test_the_alert_closes_once_the_size_is_shown(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, mode: str
) -> None:
    """On sale or not yet: it is there, so nothing says that it is not."""
    one, lost = await _hidden(api, amz)
    _answered_ago(amz, one, 25)
    await _sync(amz.pub, one.made.listing_id)
    assert [a[1] for a in _alerts(amz.pub, one.made.listing_id)] == ["open"]
    amz.state.spapi_get[lost] = mode
    await _sync(amz.pub, one.made.listing_id)
    await run_pass(amz.pub, one.made.listing_id)
    assert [a[1:3] for a in _alerts(amz.pub, one.made.listing_id)] == [("resolved", _told(lost))]


async def test_an_alert_the_seller_put_away_stays_away_and_hides_no_later_loss(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one, lost = await _hidden(api, amz)
    _answered_ago(amz, one, 25)
    await _sync(amz.pub, one.made.listing_id)
    ((issue, *_),) = _alerts(amz.pub, one.made.listing_id)
    put = await api.post(
        f"/api/v1/issues/{issue}/dismiss",
        headers=amz.world.headers(OWNER),
    )
    assert put.status_code == 200, put.text
    await _sync(amz.pub, one.made.listing_id)
    assert [a[1] for a in _alerts(amz.pub, one.made.listing_id)] == ["dismissed"]
    amz.state.spapi_get[lost] = "buyable"
    await _sync(amz.pub, one.made.listing_id)
    amz.state.spapi_get[lost] = "gone"
    await _sync(amz.pub, one.made.listing_id)
    rows = [a[1:3] for a in _alerts(amz.pub, one.made.listing_id)]
    assert rows[0][0] == "dismissed" and rows[1][0] == "open"
    assert rows[1][1].startswith("Amazon no longer shows one item of this listing, SKU ")


async def test_a_single_product_never_shown_gives_no_such_alert(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made = await approved(amz.pub)
    await _press(api, amz, made)
    amz.state.spapi_get[_sku(amz.pub, made)] = "gone"
    _answered_ago(amz, made, 25)
    await _sync(amz.pub, made.listing_id)
    assert _alerts(amz.pub, made.listing_id) == []


# ---- a size the marketplace showed once ----


def _has(amz: AmzWorld, one: Family, sku: str) -> tuple[Any, ...]:
    """What Kuinn keeps of an item it once read: its id, its stored reads, no time on sale."""
    (row,) = amz.pub.rows(
        "SELECT i.external_id IS NOT NULL, i.live_confirmed_at IS NOT NULL, (SELECT count(*) FROM "
        "listing_snapshots s WHERE s.seller_sku = i.seller_sku) FROM listing_items i "
        "WHERE i.listing_id = %s AND i.seller_sku = %s",
        [one.made.listing_id, sku],
    )
    return row


@pytest.mark.parametrize("mode", ["discoverable", "inactive", "rejected", "no_asin"])
async def test_a_size_read_once_is_never_called_not_shown(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, mode: str
) -> None:
    """In the account with no stock, or refused at a read: one read that misses it is no news."""
    one, size = await _hidden(api, amz)
    amz.state.spapi_get[size] = mode
    await _sync(amz.pub, one.made.listing_id)
    assert _has(amz, one, size) == (mode != "no_asin", False, 1)
    _answered_ago(amz, one, 75)
    amz.state.spapi_get[size] = "gone"
    for _ in range(2):
        await _sync(amz.pub, one.made.listing_id)
        assert _alerts(amz.pub, one.made.listing_id) == []


async def test_an_alert_that_ended_does_not_come_back(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one, lost = await _hidden(api, amz)
    _answered_ago(amz, one, 25)
    for mode in ("gone", "discoverable", "gone", "discoverable", "gone"):
        amz.state.spapi_get[lost] = mode
        await _sync(amz.pub, one.made.listing_id)
        await run_pass(amz.pub, one.made.listing_id)
        told = [a[1:3] for a in _alerts(amz.pub, one.made.listing_id)]
        assert told[1:] == [] and told[0][1] == _told(lost)
    assert told[0][0] == "resolved"


@pytest.mark.parametrize("before", [False, True], ids=["at once", "told before"])
async def test_a_whole_listing_not_shown_is_one_alert(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, before: bool
) -> None:
    """Three sizes were on sale and one was never shown. The listing's own alert speaks for all;
    once the others are back, the one that never came is told again."""
    one, lost = await _hidden(api, amz)
    await _sync(amz.pub, one.made.listing_id)
    _answered_ago(amz, one, 25)
    if before:
        await _sync(amz.pub, one.made.listing_id)
        assert [a[2] for a in _alerts(amz.pub, one.made.listing_id)] == [_told(lost)]
    for sku in one.sizes:
        amz.state.spapi_get[sku] = "gone"
    for _ in range(2):
        await _sync(amz.pub, one.made.listing_id)
        await run_pass(amz.pub, one.made.listing_id)
        told = [a[2] for a in _alerts(amz.pub, one.made.listing_id) if a[1] == "open"]
        assert told == [gone_text()]
    for sku in one.sizes:
        amz.state.spapi_get[sku] = "gone" if sku == lost else "buyable"
    await _sync(amz.pub, one.made.listing_id)
    await run_pass(amz.pub, one.made.listing_id)
    told = [a[2] for a in _alerts(amz.pub, one.made.listing_id) if a[1] == "open"]
    assert told == [_told(lost)]


async def test_beside_a_refused_main_item_each_size_never_shown_is_told_once(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """Both are true: the main item is refused, and the sizes are not there a day later."""
    one = await _new(amz)
    await _press(api, amz, one.made)
    amz.state.spapi_get[one.parent] = "rejected"
    for sku in one.sizes:
        amz.state.spapi_get[sku] = "gone"
    for _ in range(4):
        await _sync(amz.pub, one.made.listing_id)
    listing = amz.pub.listing(one.made.listing_id)
    assert (listing["status"], listing["marketplace_state"]) == ("published", "inactive")
    assert _alerts(amz.pub, one.made.listing_id) == []
    _answered_ago(amz, one, 25)
    for _ in range(2):
        await _sync(amz.pub, one.made.listing_id)
        told = sorted(a[2] for a in _alerts(amz.pub, one.made.listing_id))
        assert told == sorted(_told(sku) for sku in one.sizes)


# ---- a size the marketplace never took ----


async def test_a_refused_size_stays_refused_and_is_not_called_accepted(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = await _new(amz)
    refused = one.sizes[1]
    _refuses(amz, monkeypatch, refused)
    await _press(api, amz, one.made)
    _takes_all(amz)
    assert _states(amz, one)[refused] == "rejected"
    before = amz.pub.listing(one.made.listing_id)
    assert (before["status"], before["status_reason"]) == ("failed", "publish_partial")
    for sku in one.sizes:
        amz.state.spapi_get[sku] = "discoverable"
    _answered_ago(amz, one, 25)
    for _ in range(2):
        await _sync(amz.pub, one.made.listing_id)
    assert _states(amz, one)[refused] == "rejected"
    assert _alerts(amz.pub, one.made.listing_id) == []
    # the listing reads as before, so the refused version is not let out again by it
    after = amz.pub.listing(one.made.listing_id)
    same = ("status", "status_reason", "marketplace_state", "marketplace_state_changed_at")
    assert {k: after[k] for k in same} == {k: before[k] for k in same}
    assert (await publish_one(api, amz.pub, one.made))["http_status"] == 409


async def test_a_size_refused_again_is_never_called_accepted(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Refused in the first send and in the one of the next version, which closed the first."""
    one = await _new(amz)
    refused = one.sizes[1]
    _refuses(amz, monkeypatch, refused)
    await _press(api, amz, one.made)
    one.made = await _new_version(amz.pub, one.made)
    await _press(api, amz, one.made)
    assert line.count() == one.once() | {refused: 2}
    for sku in one.sizes:
        amz.state.spapi_get[sku] = "discoverable"
    _answered_ago(amz, one, 25)
    for _ in range(2):
        await _sync(amz.pub, one.made.listing_id)
    assert _states(amz, one)[refused] == "rejected"
    assert _alerts(amz.pub, one.made.listing_id) == []
