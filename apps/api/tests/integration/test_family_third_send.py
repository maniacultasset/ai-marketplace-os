"""The third and last send of a version of a family that ends with an item missing [DB]: the seller
reads a step that works, and following it brings the whole family to the marketplace.

A version is sent 3 times at most (`publish_gate`), so from here only a new version goes on."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import publish_one
from .review_support import OWNER, Made, edited
from .test_corrected_fact_resend import _approve
from .test_family_stop_points import SLOW, WAIT, Family, Line, _last, _new, _older, _waits, line
from .test_first_send_existing_sku import _outcomes, _run, _start

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "line"]

EDIT = (
    "This version was sent 3 times, so it cannot be sent again. Edit the text and save it as a new "
    "version, then approve and publish it."
)
STEP = (
    "Kuinn does not have an answer for every item of this listing, and this version was sent 3 "
    "times, so it cannot be sent again. Edit the text and save it as a new version, then approve "
    "and send it. Kuinn looks first and adds what is missing."
)


def _once(sku: str) -> Callable[[httpx.Request], httpx.Response | None]:
    """One write of `sku` gets no usable answer."""
    left = [httpx.Response(503, json={})]
    return lambda r: left.pop() if left and r.method == "PUT" and _last(r) == sku else None


async def _press(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> str:
    """One press of Publish and every run of its job."""
    job_id = await _start(api, amz, made)
    while await _run(job_id) == "retry":
        pass
    return job_id


async def _two_throttled(api: httpx.AsyncClient, amz: AmzWorld, line: Line, one: Family) -> None:
    """Two sends of the version are used up and nothing was taken."""
    line.fault = lambda r: httpx.Response(429, json=SLOW) if r.method == "PUT" else None
    job_id = await _start(api, amz, one.made)
    assert [await _run(job_id), await _run(job_id)] == ["retry", "retry"]
    line.fault = lambda r: httpx.Response(500, json={}) if r.method == "GET" else None
    assert await _run(job_id) == "ended"
    assert [row[2:] for row in _outcomes(amz, one.made)] == [("error", "RATE_LIMITED")] * 2


async def _two_without(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, one: Family, late: str
) -> None:
    """Two sends of the version are used up and every item but `late` was taken."""
    for _ in range(2):
        line.fault = _once(late)
        await _press(api, amz, one.made)
        _older(amz)
        await _press(api, amz, one.made)
    assert [row[1:3] for row in _outcomes(amz, one.made)] == [
        ("create", "partially_accepted"),
        ("patch", "rejected"),
    ]


def _messages(amz: AmzWorld, job_id: str) -> list[str]:
    report = amz.pub.job(job_id)["error_report_json"]
    return [e["message"] for e in report["errors"]]


async def _step(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> tuple[str, str, str]:
    url = f"/api/v1/listings/{made.listing_id}/resolution"
    read = (await api.get(url, headers=amz.world.headers(OWNER))).json()
    return read["state"], read["next_step"]["kind"], read["next_step"].get("text", "")


async def _edit_goes_on(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, one: Family, missing: str, taken: list[str]
) -> None:
    """The step the seller reads: the text is edited, approved and sent. The first press is too
    soon for the item with no answer, the second one ends with every item there."""
    line.fault = lambda _r: None
    newer = await edited(api, amz.world, one.made)
    assert STEP not in await _step(api, amz, newer)
    assert (await _approve(api, amz, newer))["http_status"] == 200
    line.asked.clear()
    soon = await _press(api, amz, newer)
    assert _messages(amz, soon)[0].endswith(WAIT) and line.asked == []
    _older(amz)
    await _press(api, amz, newer)
    listing = amz.pub.listing(newer.listing_id)
    assert (listing["status"], listing["published_version_id"]) == ("published", newer.version_id)
    assert {key[1] for key in amz.state.spapi_items} >= set(one.skus)
    assert line.count() == {sku: 1 for sku in one.skus if sku not in taken}
    assert line.count()[missing] == 1 and line.count("PATCH") == dict.fromkeys(taken, 1)


@pytest.mark.parametrize("which", ["a size", "a size beside taken ones", "the main item"])
async def test_the_last_send_names_a_step_that_adds_the_missing_item(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, which: str
) -> None:
    one = await _new(amz)
    late = one.parent if which == "the main item" else one.sizes[1]
    if which == "a size beside taken ones":
        await _two_without(api, amz, line, one, late)
        operation, answered, of = "patch", 0, 1
    else:
        await _two_throttled(api, amz, line, one)
        operation, answered, of = "create", 4, 5
    line.fault = _once(late)
    job_id = await _press(api, amz, one.made)
    assert _outcomes(amz, one.made)[-1] == (3, operation, "pending", None)
    start = f"Amazon did not answer for the SKU {late}. {answered} of {of} items have an answer."
    if late == one.parent:
        start = (
            f"Amazon did not answer for {late}, the main item of this product, so the rest was "
            "not sent yet."
        )
    assert _messages(amz, job_id) == [f"{start} {EDIT}"]
    for _ in range(2):  # the same after the five minutes
        assert await _step(api, amz, one.made) == ("needs_you", "edit_content", STEP)
        assert (await publish_one(api, amz.pub, one.made))["http_status"] == 409
        _older(amz)
    amz.pub.conn.execute(
        "UPDATE publish_field_results SET created_at = now() WHERE field = 'request'"
    )
    taken = [] if late == one.parent else [sku for sku in one.skus if sku != late]
    await _edit_goes_on(api, amz, line, one, late, taken)


async def test_the_last_send_that_ends_early_asks_for_no_other_send(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """A size has no answer yet when a rate limit ends the third send in front of the later ones."""
    one = await _new(amz)
    await _two_throttled(api, amz, line, one)
    late, stop = one.sizes[0], one.sizes[1]
    line.fault = _once(late)
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    line.fault = lambda r: (
        httpx.Response(429, json=SLOW) if r.method == "PUT" and _last(r) == stop else None
    )
    assert await _run(job_id) == "ended"
    assert _outcomes(amz, one.made)[-1] == (3, "create", "partially_accepted", "RATE_LIMITED")
    words = " ".join(_messages(amz, job_id))
    assert EDIT in words
    assert "Press Publish" not in words and "Send again" not in words
    stored: Any = amz.pub.rows(
        "SELECT DISTINCT error_json->>'message' FROM publish_field_results "
        "WHERE listing_id = %s AND status = 'failed'",
        [one.made.listing_id],
    )
    assert not [m for (m,) in stored if "Press Publish" in m or "Send again" in m]
    await _edit_goes_on(api, amz, line, one, late, [one.parent])


async def test_an_earlier_send_still_asks_for_publish(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    late = one.sizes[1]
    line.fault = _once(late)
    job_id = await _press(api, amz, one.made)
    _waits(amz, job_id, one, late, answered=4)
    assert (await _step(api, amz, one.made))[2] != STEP
