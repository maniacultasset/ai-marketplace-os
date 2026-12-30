"""Amazon accepts a send and shows the error on a later read [DB]: a price, an MRP or a country of
origin corrected on the product gives the listing a new version with the same text, a teammate
approves it and it goes out once with the new value. Nothing goes out before that. A barcode of
an item Amazon holds is not sent again."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from app.repositories.uow import tenant_uow
from app.services.issue_questions import close_settled_questions
from app.services.issues import resolution_for

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_and_run, publish_one
from .review_support import OWNER, Made, edited
from .test_corrected_fact_resend import (
    BARCODE,
    EAN,
    OFFER,
    ORIGIN,
    _approve,
    _correct,
    _open_errors,
    _send,
    _state,
    _version,
    _writer_jobs,
)
from .test_first_refusals import OWN_WORDS, _committed_rows, _sku
from .test_publish_identifiers import _family
from .test_question_closes_with_refusal import _asked, _closed
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]


async def _refused_later(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    *errors: tuple[str, list[str]],
    buyable: bool = False,
    partly: bool = False,
) -> Made:
    """One listing Amazon accepted (`partly`: but for its colour), whose next read shows `errors`:
    a code and the attributes it names. The fake drops them at the next accepted write."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made = await approved(amz.pub)
    if partly:
        amz.state.spapi_reject["color"] = ("99022", OWN_WORDS)
    await publish_and_run(api, amz.pub, made)
    amz.state.spapi_reject.clear()
    assert amz.pub.listing(made.listing_id)["status"] == ("failed" if partly else "published")
    (key,) = [k for k in amz.state.spapi_items if k[1] == _sku(amz.pub, made)]
    amz.state.spapi_items[key]["issues"] = [
        {"code": code, "message": OWN_WORDS, "severity": "ERROR", "attributeNames": names}
        for code, names in errors
    ]
    if buyable:
        amz.state.spapi_get[key[1]] = "buyable"
    await _sync(amz.pub, made.listing_id)
    assert _open_errors(amz, made)
    return made


def _patched(amz: AmzWorld) -> dict[str, Any]:
    """What the last write put on Amazon, by attribute."""
    write = [c for c in amz.state.calls if c["method"] in ("PUT", "PATCH")][-1]
    assert write["method"] == "PATCH"
    return {p["path"].rsplit("/", 1)[-1]: p["value"] for p in json.loads(write["body"])["patches"]}


PRICE = ({"selling_price": "899.00"}, "facts.selling_price", OFFER[0], "899")
MRP = ({"mrp": "1999.00"}, "facts.mrp", OFFER[0], "1999")
COUNTRY = ({"country_of_origin": "BD"}, "facts.country_of_origin", ORIGIN[0], "BD")
APPROVAL: tuple[str, list[str]] = ("18299", [])  # the item needs an approval at Amazon
NOT_FOR_SALE = ("published", None, "inactive")
PARTLY = ("failed", "publish_partial", "processing")
STOPPED = ("blocked", "marketplace_action_required", "rejected")


@pytest.mark.parametrize(
    ("errors", "state", "correction"),
    [
        ([("90193", OFFER)], NOT_FOR_SALE, PRICE),
        ([("90193", OFFER)], NOT_FOR_SALE, MRP),
        ([("8105", ORIGIN)], NOT_FOR_SALE, COUNTRY),
        ([("8105", ORIGIN)], PARTLY, COUNTRY),
        ([APPROVAL, ("90193", OFFER)], STOPPED, PRICE),
        ([APPROVAL, ("8105", ORIGIN)], STOPPED, COUNTRY),
    ],
    ids=[
        "not for sale-price",
        "not for sale-mrp",
        "not for sale-country",
        "partly-country",
        "stopped-price",
        "stopped-country",
    ],
)
async def test_a_value_refused_on_a_later_read_is_corrected_and_sent(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    errors: list[tuple[str, list[str]]],
    state: tuple[Any, ...],
    correction: tuple[dict[str, Any], str, str, str],
) -> None:
    patch, path, attribute, value = correction
    made = await _refused_later(api, amz, monkeypatch, *errors, partly=state == PARTLY)
    row = amz.pub.listing(made.listing_id)
    assert (row["status"], row["status_reason"], row["marketplace_state"]) == state
    before, writers = amz.writes(), _writer_jobs(amz, made)

    fixed = await _correct(api, amz, made, **patch)
    assert fixed.version_id != made.version_id
    old, new = _version(amz, made.version_id), _version(amz, fixed.version_id)
    assert (new["origin"], new["paths"]) == ("edit", [path])
    assert new["text"] == old["text"]
    assert (await _state(api, amz, fixed))["can_approve"] is True
    assert amz.writes() == before  # nothing goes out by itself

    # a teammate approves it, and a person sends it
    assert (await _approve(api, amz, fixed))["http_status"] == 200
    assert amz.writes() == before
    await _send(api, amz, fixed)

    assert amz.writes() == before + 1
    assert value in json.dumps(_patched(amz)[attribute])
    row = amz.pub.listing(made.listing_id)
    assert (row["status"], row["published_version_id"]) == ("published", fixed.version_id)
    await _sync(amz.pub, made.listing_id)
    assert _open_errors(amz, made) == []
    assert _writer_jobs(amz, made) == writers


@pytest.mark.parametrize(
    ("error", "status", "says"),
    [
        (("100980", BARCODE), "published", True),
        (("100980", []), "failed", True),
        (("8560", []), "failed", False),  # its own task says what to do
    ],
)
async def test_a_barcode_refused_on_a_later_read_is_changed_in_seller_central(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    error: tuple[str, list[str]],
    status: str,
    says: bool,
) -> None:
    """An update never carries a barcode: no version is made, nothing is sent, and the step says
    where the change is made."""
    made = await _refused_later(api, amz, monkeypatch, error)
    assert amz.pub.listing(made.listing_id)["status"] == status
    before = amz.writes()
    for _ in range(2):  # before the seller changes it in Kuinn, and after
        assert ("Seller Central" in (await _step(api, amz, made))["text"]) is says
        same = await _correct(api, amz, made, **EAN)
        assert same.version_id == made.version_id
    assert says or len(await _asked(api, amz)) == 1
    assert amz.writes() == before


async def test_a_listing_on_sale_keeps_its_version(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = await _refused_later(api, amz, monkeypatch, ("90193", OFFER), buyable=True)
    assert amz.pub.listing(made.listing_id)["marketplace_state"] in ("live", "partially_live")
    before = amz.writes()
    same = await _correct(api, amz, made, selling_price="899.00")
    assert (same.version_id, amz.writes()) == (made.version_id, before)


async def _step(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> dict[str, Any]:
    read = await api.get(
        f"/api/v1/listings/{made.listing_id}/resolution", headers=amz.world.headers(OWNER)
    )
    return read.json()["next_step"]  # type: ignore[no-any-return]


def _done_at_amazon(amz: AmzWorld, made: Made, *, buyable: bool = True) -> None:
    """The seller did the step in Seller Central: Amazon shows the item with no error."""
    (key,) = [k for k in amz.state.spapi_items if k[1] == _sku(amz.pub, made)]
    amz.state.spapi_items[key]["issues"] = []
    if buyable:
        amz.state.spapi_get[key[1]] = "buyable"


@pytest.mark.parametrize("buyable", [True, False])
async def test_a_barcode_changed_in_seller_central_ends_the_step(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, buyable: bool
) -> None:
    made = await _refused_later(api, amz, monkeypatch, ("100980", BARCODE))
    await _sync(amz.pub, made.listing_id)  # Amazon still shows it
    assert [path for path, _code in _open_errors(amz, made)] == ["facts.identifier"]
    assert "Seller Central" in (await _step(api, amz, made))["text"]

    _done_at_amazon(amz, made, buyable=buyable)
    await _sync(amz.pub, made.listing_id)
    assert _open_errors(amz, made) == []
    assert (await _step(api, amz, made))["text"] == ""


async def test_a_listing_stopped_for_its_barcode_goes_on_with_a_new_text(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refusal names no attribute, so it stops the listing and no read follows: the step says
    how it goes on."""
    made = await _refused_later(api, amz, monkeypatch, ("100980", []))
    assert amz.pub.listing(made.listing_id)["status"] == "failed"
    text = (await _step(api, amz, made))["text"]
    assert "Change the barcode in Seller Central. Then edit the text" in text

    _done_at_amazon(amz, made)
    before = amz.writes()
    newer = await edited(api, amz.world, made)
    step = await _step(api, amz, newer)
    assert (step["kind"], "Seller Central" in step["text"]) == ("approve", False)
    assert (await _approve(api, amz, newer))["http_status"] == 200
    assert (await _step(api, amz, newer))["text"] == ""
    await _send(api, amz, newer)
    assert amz.writes() == before + 1
    assert BARCODE[0] not in _patched(amz)
    await _sync(amz.pub, made.listing_id)
    assert amz.pub.listing(made.listing_id)["marketplace_state"] == "live"
    assert _open_errors(amz, made) == []
    assert (await _step(api, amz, made))["text"] == ""


@pytest.mark.parametrize("code", ["18299", "4005007", "4005008", "8560"])
async def test_a_step_done_at_amazon_after_a_later_read_lets_the_version_go_out(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """The task says: close it and send the listing again. Until a person closes it, nothing goes
    out; then the same approved version goes out once, and a second refusal gets its own task."""
    made = await _refused_later(api, amz, monkeypatch, (code, []))
    before = amz.writes()
    asked = []
    for _ in range(2):
        refused = await publish_one(api, amz.pub, made)
        assert refused["error"]["error_code"] == "DUPLICATE_SUBMISSION_BLOCKED"
        (task,) = await _asked(api, amz)
        assert task not in asked
        asked.append(task)
        closed = await api.post(
            f"/api/v1/tasks/{task}/close",
            headers={**amz.world.headers(OWNER), "Idempotency-Key": str(uuid.uuid4())},
            json={"resolution": "done"},
        )
        assert closed.status_code == 200, closed.text
        assert amz.writes() == before  # closing it sends nothing by itself
        if len(asked) == 2:
            _done_at_amazon(amz, made)
        (key,) = [k for k in amz.state.spapi_items if k[1] == _sku(amz.pub, made)]
        still = list(amz.state.spapi_items[key]["issues"])
        await _send(api, amz, made)
        before += 1
        assert amz.writes() == before
        assert BARCODE[0] not in _patched(amz)
        amz.state.spapi_items[key]["issues"] = still
        await _sync(amz.pub, made.listing_id)
    assert amz.pub.listing(made.listing_id)["marketplace_state"] == "live"
    assert [s["retry_justification"] for s in amz.pub.submissions(made.listing_id)] == [
        None,
        "human_resolution",
        "human_resolution",
    ]
    assert _open_errors(amz, made) == []
    assert await _asked(api, amz) == []


@pytest.mark.parametrize("same", [True, False], ids=["one reason", "two reasons"])
async def test_a_family_refused_size_by_size_goes_out_again_after_its_task(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, same: bool
) -> None:
    """One read shows the refusal of a size while the others wait, the next one that of the
    others: the task behind it, closed by a person, lets the version go out again."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    sku, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=sku)
    await publish_and_run(api, amz.pub, made)
    held = {k[1]: k for k in amz.state.spapi_items}
    assert set(held) == {sku, *kids}
    first, *others = sorted(kids)

    def shows(size: str, code: str) -> None:
        amz.state.spapi_get.pop(size, None)
        amz.state.spapi_items[held[size]]["issues"] = [
            {"code": code, "message": OWN_WORDS, "severity": "ERROR", "attributeNames": []}
        ]

    for size in others:
        amz.state.spapi_get[size] = "no_asin"
    shows(first, "18299")
    await _sync(amz.pub, made.listing_id)
    row = amz.pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"]) == ("published", "processing")
    for size in others:
        shows(size, "18299" if same else "4005007")
    await _sync(amz.pub, made.listing_id)
    assert amz.pub.listing(made.listing_id)["marketplace_state"] == "rejected"

    before = amz.writes()
    refused = await publish_one(api, amz.pub, made)
    assert refused["error"]["error_code"] == "DUPLICATE_SUBMISSION_BLOCKED"
    task = await _task_of(amz, made, "18299")
    closed = await api.post(
        f"/api/v1/tasks/{task}/close",
        headers={**amz.world.headers(OWNER), "Idempotency-Key": str(uuid.uuid4())},
        json={"resolution": "done"},
    )
    assert closed.status_code == 200, closed.text
    assert amz.writes() == before
    await _send(api, amz, made)
    assert amz.writes() == before + 1 + len(kids)
    assert amz.pub.listing(made.listing_id)["status"] == "published"


async def _task_of(amz: AmzWorld, made: Made, code: str) -> uuid.UUID:
    ((task,),) = amz.pub.rows(
        "SELECT DISTINCT human_task_id FROM listing_issues WHERE listing_id = %s "
        "AND marketplace_code = %s AND status = 'open'",
        [made.listing_id, code],
    )
    assert task is not None
    return task  # type: ignore[no-any-return]


async def test_a_task_that_closes_by_itself_lets_nothing_go_out(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a person's close is a reason to send the same version again."""
    made = await _refused_later(api, amz, monkeypatch, APPROVAL)
    (task,) = await _asked(api, amz)
    before = amz.writes()
    tenant = amz.pub.scalar("SELECT tenant_id FROM listings WHERE id = %s", [made.listing_id])
    async with tenant_uow(tenant) as uow:
        for row in await uow.listing_issues.open_errors(
            made.listing_id, ["amazon_adapter"], channel="live"
        ):
            await uow.listing_issues.close_open(row.id, resolution_for("status_sync"))
        assert await close_settled_questions(uow, made.listing_id) == 1
    assert await _asked(api, amz) == []
    assert _closed(amz, task) == ("cancelled", "issues_closed")
    refused = await publish_one(api, amz.pub, made)
    assert refused["error"]["error_code"] == "DUPLICATE_SUBMISSION_BLOCKED"
    assert amz.writes() == before
