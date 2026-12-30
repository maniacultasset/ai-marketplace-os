"""What a seller reads about a family that is not wholly on the marketplace [DB]: each sentence is
true when it is shown, and the step it names is accepted and brings the whole family there."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_one
from .review_support import Made, edited
from .test_corrected_fact_resend import BARCODE, EAN, _approve, _correct
from .test_family_stop_points import SLOW, WAIT, Family, Line, _down, _last, _new, _older, line
from .test_family_third_send import (
    EDIT,
    _messages,
    _once,
    _press,
    _step,
    _two_throttled,
)
from .test_first_refusals import OWN_WORDS, _committed_rows
from .test_first_send_existing_sku import _outcomes, _seller_has
from .test_publish_identifiers import _family
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "line"]

REFUSED = (
    "Another part of this send was refused. Correct that first, then approve and publish. Kuinn "
    "sends what is missing too."
)
WAITS = (
    "Kuinn does not have an answer for every item of this listing yet. Wait 5 minutes, then press "
    "Publish. Kuinn looks first and sends only what is missing."
)
USED = "This version was sent 3 times, so it cannot be sent again. "
USED_EDIT = (
    f"{USED}Edit the text and save it as a new version, then approve and send it. Kuinn looks "
    "first and adds what is missing."
)
USED_REFUSED = (
    f"{USED}First correct what was refused. Then edit the text and save it as a new version, and "
    "approve and send it."
)


def _stored(amz: AmzWorld, made: Made) -> list[str]:
    """Every sentence the send keeps for an item."""
    return [
        text
        for (text,) in amz.pub.rows(
            "SELECT DISTINCT error_json->>'message' FROM publish_field_results "
            "WHERE listing_id = %s AND status = 'failed'",
            [made.listing_id],
        )
    ]


async def _new_text_goes_on(api: httpx.AsyncClient, amz: AmzWorld, line: Line, one: Family) -> None:
    """A corrected version is approved and sent: every item is there."""
    line.fault = lambda _r: None
    amz.state.spapi_invalid.clear()
    newer = await edited(api, amz.world, one.made)
    assert (await _approve(api, amz, newer))["http_status"] == 200
    await _press(api, amz, newer)
    listing = amz.pub.listing(newer.listing_id)
    assert (listing["status"], listing["published_version_id"]) == ("published", newer.version_id)
    assert {key[1] for key in amz.state.spapi_items} >= set(one.skus)


async def _barcode_refused(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> tuple[Family, dict[str, Any]]:
    """The marketplace takes the family but for the barcode of its second size."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    parent, kids = _family(amz.pub)
    one = Family(await approved(amz.pub, sku=parent), parent, sorted(kids))
    late = one.sizes[1]
    amz.state.spapi_issues[late] = [
        {"code": "100980", "message": OWN_WORDS, "severity": "ERROR", "attributeNames": BARCODE}
    ]
    amz.state.spapi_invalid.add(late)
    await _press(api, amz, one.made)
    assert _outcomes(amz, one.made)[-1][2] == "partially_accepted"
    amz.state.spapi_issues.clear()
    amz.state.spapi_invalid.clear()
    return one, kids


# ---- an item with no answer beside a refused one ----


@pytest.mark.parametrize("why", ["no answer", "a rate limit"])
async def test_beside_a_refused_size_no_sentence_asks_for_the_same_send(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, why: str
) -> None:
    one = await _new(amz)
    amz.state.spapi_invalid.add(one.sizes[0])
    late = one.sizes[1]
    if why == "no answer":
        line.fault = _down(late)
        await _press(api, amz, one.made)
        _older(amz)
        start = f"Amazon did not answer for the SKU {late} and does not show it."
    else:
        line.fault = lambda r: (
            httpx.Response(429, json=SLOW) if r.method == "PUT" and _last(r) == late else None
        )
        left = ", ".join(one.sizes[2:])
        start = f"Not sent, because Amazon stopped answering before them: {left}."
    job_id = await _press(api, amz, one.made)
    assert _outcomes(amz, one.made)[-1][2] == "partially_accepted"
    assert (await publish_one(api, amz.pub, one.made))["http_status"] == 409
    assert f"{start} {REFUSED}" in _messages(amz, job_id)
    words = [*_messages(amz, job_id), *_stored(amz, one.made)]
    assert not [w for w in words if "Press Publish" in w or "Send again" in w]
    await _new_text_goes_on(api, amz, line, one)


async def test_a_new_send_counts_no_item_that_was_never_answered(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """Only the main item was taken when a rate limit ended the send."""
    one = await _new(amz)
    late = one.sizes[0]
    line.fault = _once(late)
    job_id = await _press_until_closed(api, amz, line, one, one.sizes[1])
    assert _outcomes(amz, one.made)[-1][2:] == ("partially_accepted", "RATE_LIMITED"), job_id
    line.fault = lambda _r: None
    again = await _press(api, amz, one.made)
    assert _messages(amz, again) == [f"Amazon did not answer for the SKU {late}. {WAIT}"]
    _older(amz)
    await _press(api, amz, one.made)
    assert amz.pub.listing(one.made.listing_id)["status"] == "published"


async def _press_until_closed(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, one: Family, stop: str
) -> str:
    from .test_first_send_existing_sku import _run, _start

    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    line.fault = lambda r: (
        httpx.Response(429, json=SLOW) if r.method == "PUT" and _last(r) == stop else None
    )
    assert await _run(job_id) == "ended"
    return job_id


async def test_an_older_send_a_newer_one_closes_names_its_own_items_and_no_step(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    late = one.sizes[1]
    line.fault = _down(late)
    await _press(api, amz, one.made)
    _older(amz)
    await _new_text_goes_on(api, amz, line, one)
    assert _stored(amz, one.made) == [
        f"Amazon did not answer for the SKU {late} and does not show it."
    ]


# ---- the next step while a send waits ----


async def test_a_size_added_beside_changes_waits_for_its_answer(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its barcode was refused and is corrected: until the marketplace answers, nothing asks for
    another correction."""
    one, kids = await _barcode_refused(api, amz, monkeypatch)
    late = one.sizes[1]
    assert (await _step(api, amz, one.made))[1] == "edit_identifier"
    fixed = await _correct(api, amz, one.made, product=kids[late], **EAN)
    assert (await _approve(api, amz, fixed))["http_status"] == 200
    line.fault = _down(late)
    await _press(api, amz, fixed)
    assert _outcomes(amz, fixed)[-1][1:3] == ("patch", "pending")
    assert await _step(api, amz, fixed) == ("idle", "none", WAITS)
    _older(amz)
    await _press(api, amz, fixed)  # it is not there: the send ends without it
    assert (await _step(api, amz, fixed))[2] != WAITS
    await _press(api, amz, fixed)
    assert amz.pub.listing(fixed.listing_id)["status"] == "published"


async def test_a_first_send_that_waits_names_its_step(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    line.fault = _down(one.sizes[1])
    await _press(api, amz, one.made)
    assert await _step(api, amz, one.made) == ("idle", "none", WAITS)


async def test_a_sku_that_may_not_be_ours_is_not_waited_for(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """The job names that SKU and the seller's account; five minutes more change nothing."""
    one = await _new(amz)
    foreign = one.sizes[2]
    line.fault = lambda r: (
        httpx.Response(500, json={}) if r.method == "PUT" and _last(r) == one.sizes[1] else None
    )
    from .test_first_send_existing_sku import _run, _start

    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    line.fault = lambda _r: None
    _seller_has(amz, foreign)
    while await _run(job_id) == "retry":
        pass
    assert amz.pub.job(job_id)["error_code"] == "SKU_CONFLICT"
    assert (await _step(api, amz, one.made))[2] == ""


# ---- the third send, closed ----


@pytest.mark.parametrize("refused", [True, False], ids=["a refusal", "a rate limit"])
async def test_a_third_send_that_was_closed_names_a_step_that_goes_on(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, refused: bool
) -> None:
    one = await _new(amz)
    await _two_throttled(api, amz, line, one)
    stop = one.sizes[1]
    line.fault = lambda _r: None
    if refused:
        amz.state.spapi_invalid.add(stop)
    else:
        line.fault = lambda r: (
            httpx.Response(429, json=SLOW) if r.method == "PUT" and _last(r) == stop else None
        )
    job_id = await _press(api, amz, one.made)
    assert _outcomes(amz, one.made)[-1][:3] == (3, "create", "partially_accepted")
    listing = amz.pub.listing(one.made.listing_id)
    assert (listing["status"], listing["status_reason"]) == (
        "blocked",
        "publish_attempts_exhausted",
    )
    assert (await publish_one(api, amz.pub, one.made))["http_status"] == 409
    text = USED_REFUSED if refused else USED_EDIT
    assert await _step(api, amz, one.made) == ("needs_you", "edit_content", text)
    if not refused:
        assert _messages(amz, job_id)[-1].endswith(EDIT)
    await _new_text_goes_on(api, amz, line, one)


async def test_a_barcode_refused_on_the_third_send_is_corrected_and_goes_out(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The step is followed as it is written: the barcode first, then a new text."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    parent, kids = _family(amz.pub)
    one = Family(await approved(amz.pub, sku=parent), parent, sorted(kids))
    late = one.sizes[1]
    await _two_throttled(api, amz, line, one)
    line.fault = lambda _r: None
    amz.state.spapi_issues[late] = [
        {"code": "100980", "message": OWN_WORDS, "severity": "ERROR", "attributeNames": BARCODE}
    ]
    amz.state.spapi_invalid.add(late)
    await _press(api, amz, one.made)
    assert await _step(api, amz, one.made) == ("needs_you", "edit_content", USED_REFUSED)
    amz.state.spapi_issues.clear()
    one.made = await _correct(api, amz, one.made, product=kids[late], **EAN)
    await _new_text_goes_on(api, amz, line, one)
    sent = line.bodies[late][-1]["attributes"]
    assert sent[BARCODE[0]][0]["value"] == EAN["product_identifier"]["value"]


# ---- the barcode error of another size ----


async def test_a_barcode_error_of_another_size_stays_when_one_is_added(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    one, kids = await _barcode_refused(api, amz, monkeypatch)
    late, other = one.sizes[1], one.sizes[0]
    (key,) = [k for k in amz.state.spapi_items if k[1] == other]
    amz.state.spapi_items[key]["issues"] = [
        {"code": "8572", "message": OWN_WORDS, "severity": "ERROR", "attributeNames": BARCODE}
    ]
    await _sync(amz.pub, one.made.listing_id)

    def errors() -> list[tuple[Any, ...]]:
        return amz.pub.rows(
            "SELECT i.marketplace_code, l.seller_sku FROM listing_issues i LEFT JOIN "
            "listing_items l ON l.id = i.listing_item_id WHERE i.listing_id = %s AND "
            "i.severity = 'error' AND i.status = 'open' AND i.field_path = 'facts.identifier' "
            "ORDER BY 1",
            [one.made.listing_id],
        )

    assert errors() == [("100980", None), ("8572", other)]
    fixed = await _correct(api, amz, one.made, product=kids[late], **EAN)
    assert (await _approve(api, amz, fixed))["http_status"] == 200
    await _press(api, amz, fixed)
    assert _outcomes(amz, fixed)[-1][1:3] == ("patch", "accepted")
    assert errors() == [("8572", other)]
