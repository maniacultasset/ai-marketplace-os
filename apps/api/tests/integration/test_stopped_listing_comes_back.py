"""The marketplace stops a listing that was on sale, with an error on the whole listing [DB]: Kuinn
goes on reading it, the page names a step that works, and the read that finds it on sale again brings
it back. A send that is refused before it was on sale ends as it always did."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_one
from .review_support import OWNER, Made
from .test_corrected_fact_resend import _open_errors
from .test_family_stop_points import Family, Line, _new, line
from .test_family_third_send import _step
from .test_first_refusals import OWN_WORDS, _close, _committed_rows, _sku
from .test_first_send_existing_sku import _outcomes, _send
from .test_question_closes_with_refusal import _asked, _closed
from .test_status_sync_not_buyable import _sync
from .test_status_sync_update import _shows, _title
from .test_update_keeps_outside_changes import (
    _carried,
    _family_on_sale,
    _next,
    _on_sale,
    _start_and_end,
    _write,
)

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "line"]

NEW_VERSION = (
    "If Amazon stopped a listing that was on sale, send nothing until the stop is over. If this "
    "version cannot be sent again, edit the text and save it as a new version, then approve and "
    "send it."
)
START = "Amazon does not sell this listing now because of a problem. "
BACK = " The listing then comes back by itself when Amazon sells it again."
OPEN = (
    f"{START}First open the problem. If the text is the cause, edit it and save it as a new version, "
    f"then approve and send it. If not, send nothing and solve it in Seller Central.{BACK}"
)
TASK = f"{START}First do what the open task says. Send nothing until the stop is over.{BACK}"


def _stop(amz: AmzWorld, sku: str, code: str = "90220") -> None:
    (key,) = [k for k in amz.state.spapi_items if k[1] == sku]
    amz.state.spapi_items[key]["issues"] = [
        {"code": code, "message": OWN_WORDS, "severity": "ERROR", "attributeNames": []}
    ]
    amz.state.spapi_get.pop(sku, None)


def _restore(amz: AmzWorld, sku: str) -> None:
    (key,) = [k for k in amz.state.spapi_items if k[1] == sku]
    amz.state.spapi_items[key]["issues"] = []
    amz.state.spapi_get[sku] = "buyable"


def _is(amz: AmzWorld, listing: uuid.UUID) -> tuple[Any, ...]:
    row = amz.pub.listing(listing)
    return row["status"], row["status_reason"], row["marketplace_state"]


CODES = ["90220", "18299", "5995"]
WHAT = ["an error", "an item approval", "a category approval"]
STOPPED = ("published", None, "inactive")
LIVE = ("published", None, "live")


@pytest.mark.parametrize("code", CODES, ids=WHAT)
async def test_a_stopped_listing_is_read_on_and_comes_back(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    line: Line,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
) -> None:
    """Also when only the marketplace can lift the stop: its task opens, and ends with the stop."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made, sku = await _on_sale(api, amz)
    first = amz.pub.listing(made.listing_id)
    _stop(amz, sku, code)
    for _ in range(3):
        await _sync(amz.pub, made.listing_id)
        row = amz.pub.listing(made.listing_id)
        assert _is(amz, made.listing_id) == STOPPED
        assert row["next_sync_at"] is not None
        assert row["live_confirmed_at"] == first["live_confirmed_at"]
    assert len(_open_errors(amz, made)) == 1
    (task,) = await _asked(api, amz)
    text = OPEN if code == "90220" else TASK
    assert await _step(api, amz, made) == ("live", "none", text)
    assert _outcomes(amz, made) == [(1, "create", "live", None)]

    _restore(amz, sku)
    await _sync(amz.pub, made.listing_id)
    assert _is(amz, made.listing_id) == LIVE
    assert _open_errors(amz, made) == [] and _closed(amz, task) == ("cancelled", "issues_closed")
    assert await _step(api, amz, made) == ("live", "none", "")
    assert len(line.asked) == 1  # nothing was sent for it


@pytest.mark.parametrize("code", CODES, ids=WHAT)
async def test_the_step_for_a_stopped_listing_sends_a_new_text(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    line: Line,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
) -> None:
    """The version that was on sale is never sent again as it is, before the task or after it."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made, sku = await _on_sale(api, amz)
    _stop(amz, sku, code)
    await _sync(amz.pub, made.listing_id)
    assert (await publish_one(api, amz.pub, made))["http_status"] == 409
    (task,) = await _asked(api, amz)
    question = amz.pub.scalar("SELECT question FROM human_tasks WHERE id = %s", [task])
    if code != "90220":  # the task names this step too
        assert question.endswith(NEW_VERSION)
    await _close(api, amz, task)
    assert (await publish_one(api, amz.pub, made))["http_status"] == 409
    assert await _step(api, amz, made) == ("live", "none", OPEN)

    newer = await _write(api, amz, made, description="Other words for it.")
    await _send(api, amz, newer)
    assert set(_carried(line, sku)) == {"product_description"}
    _restore(amz, sku)
    await _sync(amz.pub, made.listing_id)
    assert _is(amz, made.listing_id) == LIVE and _open_errors(amz, made) == []


async def test_a_family_that_is_stopped_comes_back(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one: Family = await _family_on_sale(api, amz)
    listing = one.made.listing_id
    for sku in one.sizes:
        _stop(amz, sku)
    for _ in range(3):
        await _sync(amz.pub, listing)
        assert _is(amz, listing) == STOPPED
    # not the sentence for a refused main item
    assert await _step(api, amz, one.made) == ("live", "none", OPEN)
    _restore(amz, one.sizes[0])
    await _sync(amz.pub, listing)
    assert _is(amz, listing) == ("published", None, "partially_live")
    for sku in one.sizes[1:]:
        _restore(amz, sku)
    await _sync(amz.pub, listing)
    assert _is(amz, listing) == LIVE and _open_errors(amz, one.made) == []


async def _with_a_size_out_of_stock(
    api: httpx.AsyncClient, amz: AmzWorld, how: str
) -> tuple[Made, Family]:
    """Partly on sale, with a send that no read has settled: the last size has no stock."""
    if how == "first send":
        one = await _new(amz)
        await _start_and_end(api, amz, one.made)
        made = one.made
        for sku in one.sizes[:-1]:
            amz.state.spapi_get[sku], amz.state.spapi_stock[sku] = "buyable", [5]
        amz.state.spapi_get[one.sizes[-1]] = "inactive"
    else:
        one = await _family_on_sale(api, amz)
        amz.state.spapi_get[one.sizes[-1]] = "inactive"
        await _sync(amz.pub, one.made.listing_id)
        old = _title(amz, one.sizes[0])
        made = await _next(api, amz, one.made)
        await _start_and_end(api, amz, made)
        if how == "an update that waits":
            await _shows(amz, one.sizes[0], old)
    await _sync(amz.pub, made.listing_id)
    assert _is(amz, made.listing_id) == ("published", None, "partially_live")
    assert _outcomes(amz, made)[-1][2] == "accepted"
    return made, one


@pytest.mark.parametrize("how", ["first send", "an update that is shown", "an update that waits"])
async def test_a_family_with_a_size_out_of_stock_comes_back(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, how: str
) -> None:
    made, one = await _with_a_size_out_of_stock(api, amz, how)
    listing = made.listing_id
    for sku in one.sizes:
        _stop(amz, sku)
    for _ in range(3):
        await _sync(amz.pub, listing)
        assert _is(amz, listing) == STOPPED and _outcomes(amz, made)[-1][2] == "accepted"
    assert await _step(api, amz, made) == ("live", "none", OPEN)
    for sku in one.sizes:
        _restore(amz, sku)
    await _sync(amz.pub, listing)
    assert _is(amz, listing) == LIVE and _open_errors(amz, made) == []


@pytest.mark.parametrize("how", ["first send", "an update that is shown"])
async def test_sizes_that_are_stopped_one_after_the_other_come_back(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, how: str
) -> None:
    made, one = await _with_a_size_out_of_stock(api, amz, how)
    listing = made.listing_id
    for sku in one.sizes:
        _stop(amz, sku)
        await _sync(amz.pub, listing)
    assert _is(amz, listing) == STOPPED
    for sku in one.sizes:
        _restore(amz, sku)
    await _sync(amz.pub, listing)
    assert _is(amz, listing) == LIVE and _open_errors(amz, made) == []


# ---- a stopped listing that is not found ----


async def _home(api: httpx.AsyncClient, amz: AmzWorld) -> dict[str, int]:
    out = {}
    for bucket in ("live", "in_progress", "problem", "inactive"):
        read = await api.get(f"/api/v1/listings?bucket={bucket}", headers=amz.world.headers(OWNER))
        assert read.status_code == 200, read.text
        out[bucket] = len(read.json()["data"])
    return {name: count for name, count in out.items() if count}


async def test_a_stopped_listing_that_is_not_found_stays_a_problem(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    made, sku = await _on_sale(api, amz)
    listing = made.listing_id
    _stop(amz, sku)
    await _sync(amz.pub, listing)
    amz.state.spapi_get[sku] = "gone"
    for _ in range(11):  # more than all the counted reads
        await _sync(amz.pub, listing)
        assert _is(amz, listing) == STOPPED
        assert await _home(api, amz) == {"problem": 1}
        assert await _step(api, amz, made) == ("live", "none", OPEN)
    _restore(amz, sku)
    await _sync(amz.pub, listing)
    assert _is(amz, listing) == LIVE and await _home(api, amz) == {"live": 1}


async def test_a_stopped_family_that_is_not_found_stays_a_problem(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """Also with a size that only had no stock when the others were stopped."""
    one = await _family_on_sale(api, amz)
    listing = one.made.listing_id
    for sku in one.sizes[:-1]:
        _stop(amz, sku)
    amz.state.spapi_get[one.sizes[-1]] = "inactive"
    await _sync(amz.pub, listing)
    assert _is(amz, listing) == STOPPED
    for sku in one.sizes:
        amz.state.spapi_get[sku] = "gone"
        await _sync(amz.pub, listing)
        assert _is(amz, listing) == STOPPED
        assert await _home(api, amz) == {"problem": 1}


# ---- a send that is refused before it was on sale ----


@pytest.mark.parametrize("before", ["inactive", "no_asin"])
async def test_a_first_send_refused_before_it_was_on_sale_ends_as_refused(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, before: str
) -> None:
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    await _send(api, amz, made)
    amz.state.spapi_get[sku] = before
    await _sync(amz.pub, made.listing_id)
    assert amz.pub.listing(made.listing_id)["status"] == "published"
    _stop(amz, sku)
    await _sync(amz.pub, made.listing_id)
    assert _is(amz, made.listing_id) == ("failed", "marketplace_rejected", "rejected")
    assert _outcomes(amz, made)[-1][2] == "rejected"


async def test_a_new_text_sent_while_the_stop_stands_is_answered_by_it(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """The rule of every first look. It is why the step says to send only when the text is wrong."""
    made, sku = await _on_sale(api, amz)
    _stop(amz, sku)
    await _sync(amz.pub, made.listing_id)
    assert await _step(api, amz, made) == ("live", "none", OPEN)
    newer = await _write(api, amz, made, description="Other words for it.")
    await _send(api, amz, newer)
    _stop(amz, sku)
    await _sync(amz.pub, made.listing_id)
    assert _is(amz, made.listing_id) == ("failed", "marketplace_rejected", "rejected")
    assert _outcomes(amz, made)[-1][2] == "rejected"


@pytest.mark.parametrize("code", CODES[1:], ids=WHAT[1:])
async def test_an_update_refused_at_its_first_look_keeps_its_ways(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    line: Line,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
) -> None:
    """The refusal answers the update: once its task is closed the same version goes out again."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made, sku = await _on_sale(api, amz)
    newer: Made = await _next(api, amz, made)
    await _send(api, amz, newer)
    _stop(amz, sku, code)
    await _sync(amz.pub, made.listing_id)
    assert _is(amz, made.listing_id) == ("blocked", "marketplace_action_required", "rejected")
    assert _outcomes(amz, made)[-1][2] == "rejected"
    (task,) = await _asked(api, amz)
    await _close(api, amz, task)
    await _send(api, amz, newer)
    assert _outcomes(amz, made)[-1][:3] == (2, "update", "accepted")
