"""A family whose send waits for an item [DB]: 5 and 15 minutes later Kuinn reads the marketplace by
itself. When every item with no answer is there, the send ends with what each item has, and nobody
presses anything. These looks write nothing on the marketplace."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from app.core.config import get_settings

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .test_family_long_path import _add_size, _refuses
from .test_family_stop_points import Family, Line, _last, _new, _older, _published, line
from .test_family_third_send import STEP, _press, _step, _two_throttled
from .test_first_send_existing_sku import _outcomes
from .test_publish_identifiers import _new_version
from .test_status_sync_not_buyable import _sync
from .test_unanswered_send_reads import READER, WRITER, _gap, _later, _near, _state

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "line"]


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> None:
    """A listing that was on sale is read every day, so a look finds its place there."""
    _health(monkeypatch, "on")


def _health(monkeypatch: pytest.MonkeyPatch, switch: str) -> None:
    import app.services.status_sync_outcome as outcome
    import app.workers.periodic as periodic
    import app.workers.status_sync as worker

    settings = get_settings().model_copy(update={"listing_health_enabled": switch})
    for module in (outcome, periodic, worker):
        monkeypatch.setattr(module, "get_settings", lambda: settings)


async def _lost(api: httpx.AsyncClient, amz: AmzWorld, line: Line, one: Family, sku: str) -> None:
    """The marketplace takes `sku`, its answer is lost, and no read shows it yet."""
    line.drop.add(sku)
    amz.state.spapi_get[sku] = "gone"
    await _press(api, amz, one.made)
    assert _state(amz.pub, one.made)[:2] == ("failed", "publish_failed")
    assert _outcomes(amz, one.made)[-1][2] == "pending"
    line.asked.clear()


async def _added_late(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, *, sold: bool
) -> tuple[Family, str]:
    """A size is added beside changes of the others, and its answer is lost. `sold`: the family was
    on sale before, and the size is new; else it is one the first send was refused for."""
    one = await _new(amz)
    if not sold:
        late = one.sizes[1]
        amz.state.spapi_invalid.add(late)
    await _press(api, amz, one.made)
    amz.state.spapi_invalid.clear()
    if sold:
        for sku in one.sizes:
            amz.state.spapi_get[sku] = "buyable"
        await _sync(amz.pub, one.made.listing_id)
        assert amz.pub.listing(one.made.listing_id)["live_confirmed_at"] is not None
        late = await _add_size(api, amz, one)
    one.made = await _new_version(amz.pub, one.made)
    await _lost(api, amz, line, one, late)
    assert _outcomes(amz, one.made)[-1][1:3] == ("patch", "pending")
    return one, late


async def test_a_refused_size_does_not_keep_the_send_open(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = await _new(amz)
    refused, late = one.sizes[0], one.sizes[1]
    _refuses(amz, monkeypatch, refused)
    await _lost(api, amz, line, one, late)
    assert _near(_gap(amz.pub, one.made), 5)
    del amz.state.spapi_get[late]
    assert (await _later(amz.pub, one.made))[:2] == [READER, WRITER]
    assert _state(amz.pub, one.made) == ("failed", "publish_partial", ["partially_accepted"])
    assert line.asked == []
    assert "Correct what it refused" in (await _step(api, amz, one.made))[2]


@pytest.mark.parametrize("sold", [False, True], ids=["never on sale", "on sale before"])
async def test_an_added_size_that_shows_later_ends_its_send(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, sold: bool
) -> None:
    one, late = await _added_late(api, amz, line, sold=sold)
    assert _near(_gap(amz.pub, one.made), 5)
    assert await _later(amz.pub, one.made) == [READER]
    assert _near(_gap(amz.pub, one.made), 10)
    assert _state(amz.pub, one.made)[2][-1] == "pending"
    del amz.state.spapi_get[late]
    assert await _later(amz.pub, one.made) == [READER, WRITER]
    _published(amz, one)
    assert _outcomes(amz, one.made)[-1] == (1, "patch", "accepted", None)
    assert line.asked == []


@pytest.mark.parametrize("sold", [False, True], ids=["never on sale", "on sale before"])
async def test_an_added_size_that_never_shows_waits_for_a_person(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, sold: bool
) -> None:
    one, late = await _added_late(api, amz, line, sold=sold)
    for _ in range(2):
        assert await _later(amz.pub, one.made) == [READER]
    assert _state(amz.pub, one.made)[2][-1] == "pending" and line.asked == []
    gap = _gap(amz.pub, one.made)
    if sold:  # what is on sale is still read once a day
        assert gap is not None and gap > timedelta(hours=20)
    else:
        assert gap is None
    _older(amz)
    await _press(api, amz, one.made)  # closed without it
    await _press(api, amz, one.made)  # and sent again
    _published(amz, one)
    assert line.asked == [("PUT", late)]


async def test_with_no_daily_read_a_person_goes_on_with_the_send(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daily read is off, so a family that was on sale gets no look. Publish works as told."""
    one, late = await _added_late(api, amz, line, sold=True)
    _health(monkeypatch, "off")
    del amz.state.spapi_get[late]
    assert WRITER not in await _later(amz.pub, one.made)
    assert _state(amz.pub, one.made)[2][-1] == "pending" and line.asked == []
    await _press(api, amz, one.made)
    _published(amz, one)
    assert line.asked == []


async def test_a_look_that_fails_counts_and_the_next_one_is_made(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one, late = await _added_late(api, amz, line, sold=True)
    del amz.state.spapi_get[late]
    line.fault = lambda r: httpx.Response(500, json={}) if r.method == "GET" else None
    assert set(await _later(amz.pub, one.made)) == {READER}
    assert _near(_gap(amz.pub, one.made), 10)
    line.fault = lambda _r: None
    assert await _later(amz.pub, one.made) == [READER, WRITER]
    _published(amz, one)


async def test_a_change_with_no_answer_is_not_looked_for(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """The item was there before, so finding it says nothing about the change."""
    one = await _new(amz)
    await _press(api, amz, one.made)
    one.made = await _new_version(amz.pub, one.made)
    amz.pub.conn.execute(
        "UPDATE listings SET next_sync_at = NULL WHERE id = %s", [one.made.listing_id]
    )
    lost = one.sizes[1]
    line.fault = lambda r: (
        httpx.Response(503, json={}) if r.method == "PATCH" and _last(r) == lost else None
    )
    await _press(api, amz, one.made)
    assert _outcomes(amz, one.made)[-1][1:3] == ("update", "pending")
    assert _gap(amz.pub, one.made) is None


async def test_a_look_leaves_an_item_that_was_never_sent_to_a_person(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """The added size is there; the change of another one has no answer and the last one was not
    tried."""
    one, late = await _added_late(api, amz, line, sold=False)
    amz.pub.conn.execute(
        "UPDATE listings SET next_sync_at = NULL WHERE id = %s", [one.made.listing_id]
    )
    one.made = await _new_version(amz.pub, one.made)
    _older(amz)
    later = one.sizes[2]
    line.drop.add(late)
    line.fault = lambda r: (
        httpx.Response(503, json={}) if r.method == "PATCH" and _last(r) == later else None
    )
    await _press(api, amz, one.made)
    assert _outcomes(amz, one.made)[-1][1:3] == ("patch", "pending")
    line.fault = lambda _r: None
    del amz.state.spapi_get[late]
    line.asked.clear()
    assert await _later(amz.pub, one.made) == [READER]
    assert _state(amz.pub, one.made)[2][-1] == "pending" and line.asked == []
    await _press(api, amz, one.made)
    _published(amz, one)
    assert line.asked == [("PATCH", later), ("PATCH", one.sizes[3])]


async def test_a_look_after_the_last_send_changes_nothing_for_the_seller(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    await _two_throttled(api, amz, line, one)
    line.fault = lambda _r: None
    late = one.sizes[1]
    await _lost(api, amz, line, one, late)
    del amz.state.spapi_get[late]
    assert await _later(amz.pub, one.made) == [READER]
    assert _state(amz.pub, one.made) == (
        "failed",
        "publish_failed",
        ["error", "error", "pending"],
    )
    assert line.asked == []
    assert await _step(api, amz, one.made) == ("needs_you", "edit_content", STEP)
