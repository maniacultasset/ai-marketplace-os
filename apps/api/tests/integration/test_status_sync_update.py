"""An update of a listing on sale is confirmed when the marketplace shows what it carried [DB].

The real `AmazonAdapter` and client on the fake marketplace, with the stored reads on. A buyable
item alone says nothing of an update: it was buyable before. Until the new values are shown the
listing stays live, its send stays accepted, the version last confirmed stays the old one, and Kuinn
reads again soon, then once a day."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from app.adapters.storage import ObjectStorage, StorageUnavailable, get_storage, submissions_bucket
from app.repositories.uow import tenant_uow

from .auth_support import PREFIX
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import publish_one, run_job
from .review_support import OPERATOR, Made
from .test_corrected_fact_resend import _approve, _correct
from .test_family_stop_points import Line, line
from .test_first_send_existing_sku import _outcomes, _send
from .test_publish_identifiers import _new_version, _stored
from .test_sent_check_api import _on, _view
from .test_sent_keep_api import keep
from .test_status_sync_not_buyable import _gap, _sync
from .test_update_keeps_outside_changes import (
    _amounts,
    _carried,
    _family_on_sale,
    _next,
    _on_sale,
    _start_and_end,
    _write,
)

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["_on", "amz", "line"]

WAITING = (1, "update", "accepted", None)
CONFIRMED = (1, "update", "live", None)


@pytest.fixture(autouse=True)
def stored_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.status_sync as worker
    from app.core.config import get_settings

    on = get_settings().model_copy(update={"listing_health_enabled": "on"})
    monkeypatch.setattr(worker, "get_settings", lambda: on)


def _title(amz: AmzWorld, sku: str) -> str:
    return str(_stored(amz, sku)["item_name"][0]["value"])


async def _shows(amz: AmzWorld, sku: str, title: str) -> None:
    await amz.control(spapi_edit={sku: {"item_name": title}})


def _proof(amz: AmzWorld, listing: uuid.UUID) -> tuple[Any, Any]:
    """(the version last confirmed, when)"""
    row = amz.pub.listing(listing)
    return row["live_version_id"], row["live_confirmed_at"]


def _items(amz: AmzWorld, listing: uuid.UUID) -> dict[str, tuple[Any, ...]]:
    rows = amz.pub.rows(
        "SELECT seller_sku, marketplace_state, live_version_id, live_confirmed_at "
        "FROM listing_items WHERE listing_id = %s",
        [listing],
    )
    return {row[0]: tuple(row[1:]) for row in rows}


def _is_live(amz: AmzWorld, listing: uuid.UUID) -> bool:
    row = amz.pub.listing(listing)
    return (row["status"], row["marketplace_state"]) == ("published", "live")


async def _alerts(amz: AmzWorld) -> int:
    """What the daily pass opens for it."""
    from app.services.sent_alerts import check_account

    out = await check_account(
        lambda: tenant_uow(amz.world.tenant("acme")),
        account_id=amz.pub.accounts["acme"],
        marketplace="amazon",
        job_id=amz.pub.scalar("SELECT id FROM job_runs ORDER BY queued_at LIMIT 1"),
    )
    return int(out["sent_opened"])


def _sent_ago(amz: AmzWorld, listing: uuid.UUID, hours: int) -> None:
    """The newest send and its answer, moved back in time."""
    amz.pub.conn.execute("SET session_replication_role = replica")
    amz.pub.conn.execute(
        "UPDATE listing_submissions SET sent_at = sent_at - %(ago)s, "
        "responded_at = responded_at - %(ago)s WHERE id = (SELECT id FROM listing_submissions "
        "WHERE listing_id = %(id)s ORDER BY created_at DESC, attempt DESC LIMIT 1)",
        {"ago": timedelta(hours=hours), "id": listing},
    )
    amz.pub.conn.execute("SET session_replication_role = origin")


async def _title_update(api: httpx.AsyncClient, amz: AmzWorld) -> tuple[Made, str, str, str]:
    """A new title was sent, and the marketplace still shows the old one."""
    made, sku = await _on_sale(api, amz)
    old = _title(amz, sku)
    newer = await _next(api, amz, made)
    await _send(api, amz, newer)
    new = _title(amz, sku)
    assert new != old
    await _shows(amz, sku, old)
    return newer, sku, old, new


async def test_an_update_is_confirmed_by_the_read_that_shows_it(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku, _old, new = await _title_update(api, amz)
    listing = made.listing_id
    before, item = _proof(amz, listing), _items(amz, listing)[sku]
    assert before[0] not in (None, made.version_id)
    for gap in (timedelta(minutes=8), timedelta(minutes=20)):
        await _sync(amz.pub, listing)
        assert _is_live(amz, listing) and _outcomes(amz, made)[-1] == WAITING
        assert _proof(amz, listing) == before
        assert _items(amz, listing)[sku] == ("live", *item[1:])
        assert gap - timedelta(minutes=1) < _gap(amz.pub, listing) <= gap
        assert await _alerts(amz) == 0
    await _shows(amz, sku, new)
    await _sync(amz.pub, listing)
    assert _is_live(amz, listing) and _outcomes(amz, made)[-1] == CONFIRMED
    version, at = _proof(amz, listing)
    assert version == made.version_id and at > before[1]
    state, version, at = _items(amz, listing)[sku]
    assert (state, version) == ("live", made.version_id) and at > item[2]
    assert _gap(amz.pub, listing) > timedelta(hours=23)


async def test_it_is_read_once_a_day_in_the_end(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """However long it takes the listing stays live, and no read is planned further than a day."""
    made, *_rest = await _title_update(api, amz)
    for _ in range(12):
        await _sync(amz.pub, made.listing_id)
        assert _is_live(amz, made.listing_id) and _outcomes(amz, made)[-1] == WAITING
        assert timedelta(0) < _gap(amz.pub, made.listing_id) <= timedelta(hours=25)
    assert _gap(amz.pub, made.listing_id) > timedelta(hours=23)


async def test_a_failed_read_is_tried_again_soon(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    from app.workers.errors import RetryableJobError
    from app.workers.periodic import schedule_status_sync

    made, *_rest = await _title_update(api, amz)
    listing = made.listing_id
    await _sync(amz.pub, listing)
    amz.pub.conn.execute(
        "UPDATE listings SET next_sync_at = now() - interval '1 second' WHERE id = %s", [listing]
    )
    assert await schedule_status_sync() >= 1
    job = amz.pub.scalar(
        "SELECT id FROM job_runs WHERE listing_id = %s AND kind = 'listing_status_sync' "
        "AND status = 'queued'",
        [listing],
    )
    line.fault = lambda _r: httpx.Response(500, json={})
    while amz.pub.scalar("SELECT status FROM job_runs WHERE id = %s", [job]) == "queued":
        try:
            await run_job(job)
        except Exception as exc:
            assert type(exc).__name__ in ("RetryLater", RetryableJobError.__name__), repr(exc)
    line.fault = lambda _r: None
    assert timedelta(0) < _gap(amz.pub, listing) <= timedelta(minutes=20)
    assert _is_live(amz, listing) and _outcomes(amz, made)[-1] == WAITING


async def test_a_patch_is_not_confirmed_early(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """The seller sends one field again: that send waits for its own value too."""
    made, sku = await _on_sale(api, amz)
    listing, title = made.listing_id, _title(amz, sku)
    await _shows(amz, sku, "Their own title")
    await _sync(amz.pub, listing)
    view = await _view(api, amz.pub, listing)
    (asked,) = [f for f in view["items"][0]["fields"] if f["field"] == "content.title"]
    got = await api.post(
        f"{PREFIX}/monitoring/listings/{listing}/sent/resend",
        headers=amz.world.headers(OPERATOR),
        json={
            "listing_version_id": str(made.version_id),
            "difference_ids": [asked["difference_id"]],
        },
    )
    assert got.status_code == 200, got.text
    copy = Made(listing, uuid.UUID(got.json()["listing_version_id"]), made.job_id)
    assert (await _approve(api, amz, copy))["http_status"] == 200
    await _send(api, amz, copy)
    await _shows(amz, sku, "Their own title")
    await _sync(amz.pub, listing)
    assert _outcomes(amz, copy)[-1] == (1, "patch", "accepted", None)
    assert _is_live(amz, listing) and _proof(amz, listing)[0] == made.version_id
    await _shows(amz, sku, title)
    await _sync(amz.pub, listing)
    assert _outcomes(amz, copy)[-1] == (1, "patch", "live", None)
    assert _proof(amz, listing)[0] == copy.version_id


async def test_a_reshaped_field_does_not_hold_the_send(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """The marketplace writes some fields in its own way for ever, and no alert tells them."""
    made, sku = await _on_sale(api, amz)
    await _correct(api, amz, made, style_number="ST-2042")
    await _send(api, amz, await _new_version(amz.pub, made))
    named = {"model_number", "part_number"} & set(_carried(line, sku))
    assert named and named == set(_carried(line, sku))
    await amz.control(spapi_edit={sku: dict.fromkeys(named, "written in its own way")})
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, made)[-1] == CONFIRMED


async def test_a_price_settles_after_72_hours(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """No alert tells a price and nobody can keep one, so it is waited for only that long."""
    made, sku = await _on_sale(api, amz)
    price, _mrp = _amounts(amz, sku)
    await _correct(api, amz, made, selling_price=f"{price - 50:.2f}")
    again = await _new_version(amz.pub, made)
    await _send(api, amz, again)
    assert _amounts(amz, sku)[0] == price - 50
    await amz.control(spapi_price={sku: {"our_price": str(price)}})
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, again)[-1] == WAITING and _is_live(amz, made.listing_id)
    _sent_ago(amz, made.listing_id, 71)
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, again)[-1] == WAITING
    _sent_ago(amz, made.listing_id, 2)
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, again)[-1] == CONFIRMED
    assert _proof(amz, made.listing_id)[0] == again.version_id


async def test_a_text_is_waited_for_longer_than_a_price(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, *_rest = await _title_update(api, amz)
    _sent_ago(amz, made.listing_id, 100)
    amz.pub.conn.execute("DELETE FROM listing_snapshots")
    await _sync(amz.pub, made.listing_id)
    amz.pub.conn.execute("SET session_replication_role = replica")
    amz.pub.conn.execute(
        "UPDATE listing_snapshots SET created_at = created_at - interval '30 hours', "
        "fetched_at = fetched_at - interval '30 hours'"
    )
    amz.pub.conn.execute("SET session_replication_role = origin")
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, made)[-1] == WAITING and _is_live(amz, made.listing_id)
    assert await _alerts(amz) == 1  # its next step


async def test_a_value_the_update_left_as_it_is_there_does_not_hold_it(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku = await _on_sale(api, amz)
    await amz.control(
        spapi_price={sku: {"our_price": "399"}}, spapi_edit={sku: {"item_name": "Their own title"}}
    )
    newer = await _write(api, amz, made, description="Other words for it.")
    await _send(api, amz, newer)
    assert set(_carried(line, sku)) == {"product_description"}
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, newer)[-1] == CONFIRMED
    assert _proof(amz, made.listing_id)[0] == newer.version_id


async def test_each_size_keeps_its_old_live_version_until_then(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _family_on_sale(api, amz)
    listing, slow = one.made.listing_id, one.sizes[1]
    old = _title(amz, slow)
    before = _items(amz, listing)
    newer = await _next(api, amz, one.made)
    await _start_and_end(api, amz, newer)
    new = _title(amz, slow)
    assert new != old
    await _shows(amz, slow, old)
    for _ in range(2):
        await _sync(amz.pub, listing)
        assert _is_live(amz, listing) and _outcomes(amz, newer)[-1] == WAITING
        for sku in one.sizes:
            assert _items(amz, listing)[sku] == ("live", *before[sku][1:])
        assert _proof(amz, listing)[0] == one.made.version_id
    await _shows(amz, slow, new)
    await _sync(amz.pub, listing)
    assert _outcomes(amz, newer)[-1] == CONFIRMED
    assert {_items(amz, listing)[sku][1] for sku in one.sizes} == {newer.version_id}
    assert _proof(amz, listing)[0] == newer.version_id


async def test_a_difference_the_seller_keeps_ends_the_wait(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, *_rest = await _title_update(api, amz)
    await _sync(amz.pub, made.listing_id)
    view = await _view(api, amz.pub, made.listing_id)
    (one,) = [f for f in view["items"][0]["fields"] if f["field"] == "content.title"]
    kept = await keep(api, amz.pub, made.listing_id, [one["difference_id"]])
    assert kept.status_code == 200, kept.text
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, made)[-1] == CONFIRMED


async def test_a_newer_send_takes_its_place(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku, *_rest = await _title_update(api, amz)
    await _sync(amz.pub, made.listing_id)
    assert (await publish_one(api, amz.pub, made))["http_status"] == 409  # it is on its way
    newer = await _next(api, amz, made)
    await _send(api, amz, newer)
    assert [o[2] for o in _outcomes(amz, newer)] == ["live", "superseded", "accepted"]
    assert "item_name" in _carried(line, sku)
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, newer)[-1] == CONFIRMED


async def test_a_new_text_beside_an_update_that_waits_is_not_sent_again(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """Kuinn's own resend of the older version still waits: it says nothing of the seller's edit."""
    from .review_support import edited
    from .test_family_third_send import _step

    made, *_rest = await _title_update(api, amz)
    amz.pub.conn.execute("SET session_replication_role = replica")
    amz.pub.conn.execute(
        "UPDATE listing_submissions s SET actor_type = 'system', attempt = 2, "
        "retry_justification = 'changed_input', previous_submission_id = (SELECT o.id FROM "
        "listing_submissions o WHERE o.listing_id = s.listing_id AND o.operation = 'create') "
        "WHERE s.listing_id = %s AND s.operation = 'update'",
        [made.listing_id],
    )
    amz.pub.conn.execute("SET session_replication_role = origin")
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, made)[-1] == (2, "update", "accepted", None)
    newer = await edited(api, amz.world, made)
    assert (await _step(api, amz, newer))[0] == "idle"


@pytest.mark.parametrize("record", ["the store is down", "gone"])
async def test_an_update_with_no_record_to_look_at(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    line: Line,
    monkeypatch: pytest.MonkeyPatch,
    record: str,
) -> None:
    """A store that is down is asked again at the next read; with no record nothing can be compared,
    and the read confirms the send as it always did."""
    made, sku, _old, new = await _title_update(api, amz)
    if record == "gone":
        key = amz.pub.submissions(made.listing_id)[-1]["payload_storage_key"]
        await get_storage().delete(submissions_bucket(), key)
        await _sync(amz.pub, made.listing_id)
        assert _outcomes(amz, made)[-1] == CONFIRMED
        return
    await _shows(amz, sku, new)
    real = ObjectStorage.get

    async def get(self: Any, bucket: str, key: str, **kw: Any) -> bytes:
        if key.endswith("/payload.json"):
            raise StorageUnavailable("down")
        return await real(self, bucket, key, **kw)

    with monkeypatch.context() as down:
        down.setattr(ObjectStorage, "get", get)
        await _sync(amz.pub, made.listing_id)
    assert _is_live(amz, made.listing_id) and _outcomes(amz, made)[-1] == WAITING
    assert timedelta(0) < _gap(amz.pub, made.listing_id) < timedelta(hours=1)
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, made)[-1] == CONFIRMED


async def test_a_first_send_is_confirmed_as_it_always_was(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    from .publish_support import approved
    from .test_first_refusals import _sku

    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    await _send(api, amz, made)
    amz.state.spapi_get[sku], amz.state.spapi_stock[sku] = "buyable", [5]
    await _shows(amz, sku, "Written another way")
    await _sync(amz.pub, made.listing_id)
    assert _outcomes(amz, made) == [(1, "create", "live", None)]
    version, at = _proof(amz, made.listing_id)
    assert version == made.version_id and isinstance(at, datetime)


async def test_a_waiting_update_that_is_stopped_comes_back(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """The listing was on sale after the update went, so the stop is no answer to it."""
    from .test_stopped_listing_comes_back import LIVE, STOPPED, _is, _restore, _stop

    made, sku, _old, new = await _title_update(api, amz)
    listing = made.listing_id
    await _sync(amz.pub, listing)
    before = _proof(amz, listing)
    _stop(amz, sku)
    for _ in range(3):
        await _sync(amz.pub, listing)
        assert _is(amz, listing) == STOPPED and _outcomes(amz, made)[-1] == WAITING
    _restore(amz, sku)
    await _sync(amz.pub, listing)
    assert _is(amz, listing) == LIVE and _outcomes(amz, made)[-1] == WAITING
    assert _proof(amz, listing) == before
    await _shows(amz, sku, new)
    await _sync(amz.pub, listing)
    assert _outcomes(amz, made)[-1] == CONFIRMED
