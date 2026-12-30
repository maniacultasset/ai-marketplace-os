"""The first send of a SKU [DB]: Kuinn reads it just before the send, never writes over an item it
did not make, and counts a send with no answer as its own only when the SKU was not there before.

The real `AmazonAdapter` and client on the fake marketplace, with every item of the seller in one
store (`spapi_one_store`): an item is there for a read, a create and a change alike."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_one, run_job
from .review_support import Made, edited
from .test_first_refusals import _committed_rows, _sku
from .test_health_fix_publish import _make_import_rooted
from .test_publish_identifiers import _family, _new_version
from .test_publish_kill_switch import _fresh_settings, _switch
from .test_publish_version_resolution import _apply_tasks

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["_fresh_settings", "amz"]

OLD_TITLE = "A listing the seller made before"
SELLER = "A1S26SELLER"


class Killed(BaseException):
    """The worker process ends here: no handler of the job turns it into an outcome."""


class Wire(httpx.AsyncBaseTransport):
    """The fake marketplace behind a wire that can fail. `fault(request)` answers None (the
    request goes through), a response in its place, or an exception; `lost` drops the answer of
    that many writes after the marketplace has stored them."""

    def __init__(self, app: Any) -> None:
        self.inner = httpx.ASGITransport(app)
        self.fault: Callable[[httpx.Request], Any] = lambda _request: None
        self.lost = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        found = self.fault(request)
        if isinstance(found, BaseException):
            raise found
        if found is not None:
            return found  # type: ignore[no-any-return]
        response = await self.inner.handle_async_request(request)
        if self.lost and request.method in ("PUT", "PATCH"):
            self.lost -= 1
            await response.aclose()
            raise httpx.ReadTimeout("no answer")
        return response


@pytest.fixture
def wire(amz: AmzWorld) -> Wire:
    amz.transport = made = Wire(amz.app)
    amz.state.spapi_one_store = True
    return made


def _seller_has(amz: AmzWorld, *skus: str) -> None:
    """The seller made these items without Kuinn."""
    amz.state.spapi_catalog_listings = {
        "rows": [{"sku": sku, "item_name": OLD_TITLE, "price": "499.00"} for sku in skus]
    }


def _title(amz: AmzWorld, sku: str) -> str | None:
    item = amz.state.spapi_items.get((SELLER, sku))
    return None if item is None else str(item["attributes"]["item_name"][0]["value"])


async def _run(job_id: Any) -> str:
    try:
        await run_job(uuid.UUID(str(job_id)))
    except Killed:
        return "killed"
    except Exception as exc:
        assert type(exc).__name__ == "RetryLater", repr(exc)
        return "retry"
    return "ended"


async def _start(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> str:
    sent = await publish_one(api, amz.pub, made)
    assert sent["http_status"] == 202, sent
    return str(sent["job_id"])


async def _send(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> str:
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "ended"
    return job_id


async def _taken_up_again(amz: AmzWorld, job_id: str) -> str:
    from app.workers.periodic import reap_once

    amz.pub.conn.execute(
        "UPDATE job_runs SET lease_expires_at = now() - interval '1 second' WHERE id = %s",
        [job_id],
    )
    assert uuid.UUID(job_id) in (await reap_once()).requeued
    return await _run(job_id)


def _outcomes(amz: AmzWorld, made: Made) -> list[tuple[Any, ...]]:
    return [
        (s["attempt"], s["operation"], s["outcome"], s["error_code"])
        for s in amz.pub.submissions(made.listing_id)
    ]


def _said(amz: AmzWorld, job_id: str) -> tuple[str, str, str]:
    """(status, code, the words the seller reads) of a job that ended without a send."""
    ((status, code, report),) = amz.pub.rows(
        "SELECT status, error_code, error_report_json FROM job_runs WHERE id = %s", [job_id]
    )
    return status, code, report["errors"][0]["message"]


def _unsure(amz: AmzWorld, job_id: str, sku: str) -> None:
    status, code, words = _said(amz, job_id)
    assert (status, code) == ("failed", "SKU_CONFLICT"), words
    assert sku in words and "did not answer an earlier send" in words, words
    assert "Check it in your Amazon seller account." in words, words


NEVER_SENT = (
    "The SKU {sku} is already on Amazon, so nothing was sent. To list this product from Kuinn, "
    "delete it in Kuinn and add it again with another SKU. Or remove that SKU in your Amazon "
    "seller account, then send again."
)
SENT_BEFORE = (
    "The SKU {sku} is already on Amazon, and Kuinn cannot tell whether it is this product, so "
    "nothing was sent. Change it in your Amazon seller account, or ask Kuinn support."
)


def _stopped(amz: AmzWorld, job_id: str, sku: str, words: str = NEVER_SENT) -> None:
    """`words`: a product with an earlier send can no longer be deleted in Kuinn."""
    assert _said(amz, job_id) == ("failed", "SKU_CONFLICT", words.format(sku=sku))


async def _file(amz: AmzWorld, made: Made) -> tuple[str, dict[str, Any]]:
    from app.adapters.storage import get_storage, submissions_bucket

    key = amz.pub.submissions(made.listing_id)[-1]["payload_storage_key"]
    return key, json.loads(await get_storage().get(submissions_bucket(), key))


async def _without_note(amz: AmzWorld, made: Made) -> None:
    """The open send as a release before the note wrote it."""
    from app.adapters.storage import get_storage, submissions_bucket

    key, body = await _file(amz, made)
    body.pop("not_there", None)
    await get_storage().put(
        submissions_bucket(), key, json.dumps(body).encode(), "application/json"
    )


# ---- a first send ----


async def test_a_first_send_reads_once_then_writes_once(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    made = await approved(amz.pub)
    job_id = await _send(api, amz, made)
    assert amz.pub.job(job_id)["status"] == "succeeded"
    assert [c["method"] for c in amz.state.calls] == ["GET", "PUT"]
    assert _outcomes(amz, made) == [(1, "create", "accepted", None)]
    _key, body = await _file(amz, made)
    assert body["not_there"] == [_sku(amz.pub, made)]


async def test_a_sku_the_seller_already_has_gets_no_write(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    _seller_has(amz, sku)
    for _ in range(2):  # and again when the seller asks again
        job_id = await _send(api, amz, made)
        _stopped(amz, job_id, sku)
        assert amz.writes() == 0
        assert _outcomes(amz, made) == []  # nothing was sent, so no attempt is used
        listing = amz.pub.listing(made.listing_id)
        assert (listing["status"], listing["status_reason"]) == ("failed", "publish_failed")
        assert listing["published_version_id"] is None
    assert _title(amz, sku) == OLD_TITLE


async def test_a_sku_the_seller_already_has_is_not_accepted_when_the_send_gets_no_answer(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    _seller_has(amz, sku)
    wire.fault = lambda r: httpx.ReadTimeout("no answer") if r.method == "PUT" else None
    job_id = await _start(api, amz, made)
    while await _run(job_id) == "retry":
        pass
    assert "accepted" not in {one[2] for one in _outcomes(amz, made)}
    assert amz.pub.listing(made.listing_id)["status"] == "failed"
    assert _title(amz, sku) == OLD_TITLE


async def test_one_old_size_stops_the_whole_family(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    parent, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=parent)
    old = sorted(kids)[1]
    _seller_has(amz, old)
    job_id = await _send(api, amz, made)
    _stopped(amz, job_id, old)
    assert amz.writes() == 0 and _outcomes(amz, made) == []
    assert _title(amz, old) == OLD_TITLE


@pytest.mark.parametrize("sizes", [False, True], ids=["single", "sizes"])
async def test_a_sku_removed_at_the_marketplace_is_sent_by_the_next_publish(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire, sizes: bool
) -> None:
    parent, kids = _family(amz.pub) if sizes else (None, {})
    made = await approved(amz.pub, sku=parent)
    old = sorted(kids)[1] if sizes else _sku(amz.pub, made)
    _seller_has(amz, old)
    _stopped(amz, await _send(api, amz, made), old)
    await amz.control(spapi_deleted=[old])
    await _send(api, amz, made)
    assert _outcomes(amz, made) == [(1, "create", "accepted", None)]
    assert amz.pub.listing(made.listing_id)["status"] == "published"


async def test_a_product_added_again_with_another_sku_is_sent(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    _seller_has(amz, sku)
    _stopped(amz, await _send(api, amz, made), sku)
    headers = amz.world.headers("owner@acme.test")
    url = f"/api/v1/products/{amz.pub.listing(made.listing_id)['product_id']}"
    old = (await api.get(url, headers=headers)).json()
    body = {
        "sku": f"{sku}-B",
        "title": old["title"],
        "category": old["category"],
        "attributes": {"color": "blue", "fabric_type": "cotton", "style": "Straight"},
        "mrp": old["mrp"],
        "selling_price": old["selling_price"],
        "gender": old["gender"],
        "product_identifier": {k: old["product_identifier"][k] for k in ("type", "value")},
    }
    # the barcode belongs to one product, so the old one goes first
    held = await api.post("/api/v1/products", headers=headers, json=body)
    assert held.status_code in (409, 422), held.text
    assert (await api.delete(url, headers=headers)).status_code == 204
    added = await api.post("/api/v1/products", headers=headers, json=body)
    assert added.status_code == 201, added.text
    again = await approved(amz.pub, sku=f"{sku}-B")
    await _send(api, amz, again)
    assert _outcomes(amz, again) == [(1, "create", "accepted", None)]
    assert _title(amz, sku) == OLD_TITLE


async def test_a_style_with_an_old_size_can_be_deleted(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    parent, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=parent)
    _seller_has(amz, sorted(kids)[1])
    _stopped(amz, await _send(api, amz, made), sorted(kids)[1])
    url = f"/api/v1/products/{amz.pub.listing(made.listing_id)['product_id']}"
    gone = await api.delete(url, headers=amz.world.headers("owner@acme.test"))
    assert gone.status_code == 204, gone.text


# ---- a read that fails or cannot be understood ----


def _reply(status: int, **body: Any) -> Callable[[httpx.Request], Any]:
    return lambda r: httpx.Response(status, **body) if r.method == "GET" else None


UNREAD: dict[str, Callable[[httpx.Request], Any]] = {
    "500": _reply(500, json={}),
    "429": _reply(429, json={}),
    "400": _reply(400, json={"errors": [{"code": "InvalidInput", "message": "Invalid input"}]}),
    "not json": _reply(200, content=b"<html>maintenance</html>"),
    "odd shape": _reply(200, json={"sku": "x", "summaries": 3}),
    "a list": _reply(200, json=[]),
    "no answer": lambda r: httpx.ReadTimeout("x") if r.method == "GET" else None,
    "no connection": lambda r: httpx.ConnectError("x") if r.method == "GET" else None,
}


@pytest.mark.parametrize("name", UNREAD)
async def test_an_unread_sku_gets_no_write_and_a_later_try(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire, name: str
) -> None:
    made = await approved(amz.pub)
    wire.fault = UNREAD[name]
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "retry"
    assert amz.pub.job(job_id)["status"] == "queued"
    assert amz.writes() == 0
    assert _outcomes(amz, made) == []  # no attempt is used
    wire.fault = lambda _r: None
    assert await _run(job_id) == "ended"
    assert _outcomes(amz, made) == [(1, "create", "accepted", None)]
    assert amz.writes() == 1


async def test_a_sku_that_stays_unread_is_sent_by_a_later_publish(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    made = await approved(amz.pub)
    wire.fault = UNREAD["500"]
    job_id = await _start(api, amz, made)
    assert [await _run(job_id) for _ in range(3)] == ["retry", "retry", "ended"]
    assert amz.pub.job(job_id)["status"] == "dead_letter"
    assert amz.writes() == 0 and _outcomes(amz, made) == []
    wire.fault = lambda _r: None
    await _send(api, amz, made)
    assert _outcomes(amz, made) == [(1, "create", "accepted", None)]


@pytest.mark.parametrize(
    ("mode", "code"), [("expired", "AUTH_EXPIRED"), ("denied", "ACCOUNT_PERMISSION_DENIED")]
)
async def test_a_refused_account_is_told_as_before_and_nothing_is_written(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire, mode: str, code: str
) -> None:
    made = await approved(amz.pub)
    amz.state.spapi_auth_mode, amz.state.spapi_auth_times = mode, 9
    await _send(api, amz, made)
    assert amz.writes() == 0
    assert _outcomes(amz, made) == [(1, "create", "error", code)]
    listing = amz.pub.listing(made.listing_id)
    assert (listing["status"], listing["status_reason"]) == (
        "blocked",
        "marketplace_action_required",
    )


# ---- a send with no answer ----


async def test_our_own_item_is_counted_once_and_not_sent_twice(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    made = await approved(amz.pub)
    wire.lost = 1
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    assert _outcomes(amz, made) == [(1, "create", "accepted", None)]
    assert amz.writes() == 1
    assert amz.pub.listing(made.listing_id)["status"] == "published"


async def test_a_family_that_arrived_in_part_gets_only_the_rest(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    parent, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=parent)
    wire.lost = 1  # the first item is stored, its answer is lost, the others never go
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    assert _outcomes(amz, made) == [(1, "create", "accepted", None)]
    assert {sku for _seller, sku in amz.state.spapi_items} == {parent, *kids}
    puts = [c["path"].rsplit("/", 1)[1] for c in amz.state.calls if c["method"] == "PUT"]
    assert sorted(puts) == sorted([parent, *kids])  # each once, the first one too


async def test_an_open_send_with_no_note_does_not_claim_the_item(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    wire.lost = 1
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "retry"
    await _without_note(amz, made)
    assert await _run(job_id) == "ended"
    assert _outcomes(amz, made) == [(1, "create", "pending", None)]
    assert amz.writes() == 1
    _unsure(amz, job_id, sku)
    # asked again it answers the same, and still sends nothing
    _unsure(amz, await _send(api, amz, made), sku)
    assert amz.writes() == 1


async def test_an_open_send_with_no_note_and_no_item_is_sent_again(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    made = await approved(amz.pub)
    wire.fault = lambda r: httpx.ReadTimeout("no answer") if r.method == "PUT" else None
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "retry"
    await _without_note(amz, made)
    wire.fault = lambda _r: None
    assert await _run(job_id) == "ended"
    assert _outcomes(amz, made) == [(1, "create", "accepted", None)]
    assert amz.writes() == 1


@pytest.mark.parametrize("noted", [True, False])
async def test_a_newer_version_after_a_send_with_no_answer(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire, noted: bool
) -> None:
    made = await approved(amz.pub)
    wire.lost = 1
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "retry"
    wire.fault = UNREAD["500"]
    assert [await _run(job_id) for _ in range(2)] == ["retry", "ended"]
    wire.fault = lambda _r: None
    if not noted:
        await _without_note(amz, made)
    newer = await _new_version(amz.pub, made)
    sent = await _send(api, amz, newer)
    if noted:  # ours: the newer version goes out as a change of it
        assert [one[1:3] for one in _outcomes(amz, made)] == [
            ("create", "superseded"),
            ("update", "accepted"),
        ]
        assert [c["method"] for c in amz.state.calls if c["method"] != "GET"] == ["PUT", "PATCH"]
    else:
        assert _outcomes(amz, made) == [(1, "create", "error", "SUBMISSION_NOT_APPLIED")]
        _unsure(amz, sent, _sku(amz.pub, made))
        assert amz.writes() == 1


# ---- the kill switch, a rate limit wait and a job that is taken up again ----


@pytest.mark.parametrize("noted", [True, False])
async def test_the_kill_switch_between_a_send_and_its_next_look(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
    noted: bool,
) -> None:
    made = await approved(amz.pub)
    wire.lost = 1
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "retry"
    if not noted:
        await _without_note(amz, made)
    calls = len(amz.state.calls)
    _switch(monkeypatch, False)
    assert await _run(job_id) == "ended"
    assert len(amz.state.calls) == calls  # paused: no read and no write
    _switch(monkeypatch, True)
    again = await _send(api, amz, made)
    assert amz.writes() == 1
    if noted:
        assert _outcomes(amz, made) == [(1, "create", "accepted", None)]
    else:
        assert _outcomes(amz, made) == [(1, "create", "pending", None)]
        _unsure(amz, again, _sku(amz.pub, made))


async def test_an_item_the_seller_made_during_a_rate_limit_wait_gets_no_write(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    wire.fault = lambda r: httpx.Response(429, json={}) if r.method == "PUT" else None
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "retry"
    wire.fault = lambda _r: None
    _seller_has(amz, sku)
    assert await _run(job_id) == "ended"
    assert _outcomes(amz, made) == [(1, "create", "error", "RATE_LIMITED")]
    assert amz.writes() == 0
    assert _title(amz, sku) == OLD_TITLE
    # the last words the seller reads are these, whatever Kuinn tries by itself afterwards
    latest = amz.pub.scalar(
        "SELECT id FROM job_runs WHERE listing_id = %s AND kind = 'listing_publish' "
        "ORDER BY queued_at DESC, id LIMIT 1",
        [made.listing_id],
    )
    while amz.pub.job(latest)["status"] == "queued":
        await _run(latest)
    _stopped(amz, str(latest), sku, SENT_BEFORE)
    product = amz.pub.listing(made.listing_id)["product_id"]
    kept = await api.delete(
        f"/api/v1/products/{product}", headers=amz.world.headers("owner@acme.test")
    )
    assert kept.status_code == 409, kept.text  # so these words do not say to delete it


async def test_a_rate_limit_after_a_lost_answer_keeps_the_item_ours(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    """The answer is lost, the item is not shown yet, the same send is throttled, and then the
    item shows: it is the one Kuinn made."""
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    wire.lost = 1
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "retry"
    amz.state.spapi_get[sku] = "gone"
    wire.fault = lambda r: httpx.Response(429, json={}) if r.method == "PUT" else None
    assert await _run(job_id) == "retry"
    del amz.state.spapi_get[sku]
    wire.fault = lambda _r: None
    assert await _run(job_id) == "ended"
    assert [one[2] for one in _outcomes(amz, made)] == ["error", "accepted"]
    assert amz.pub.listing(made.listing_id)["status"] == "published"


@pytest.mark.parametrize("old", [True, False])
async def test_a_job_lost_just_before_its_send_reads_again(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
    old: bool,
) -> None:
    from app.workers import publish

    async def gone(*_a: Any, **_k: Any) -> None:
        raise Killed

    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    job_id = await _start(api, amz, made)
    with monkeypatch.context() as dying:
        dying.setattr(publish, "_mark_sent", gone)
        assert await _run(job_id) == "killed"
    if old:
        _seller_has(amz, sku)
    assert await _taken_up_again(amz, job_id) == "ended"
    if old:
        _stopped(amz, job_id, sku, SENT_BEFORE)
        assert amz.writes() == 0 and _title(amz, sku) == OLD_TITLE
        assert _outcomes(amz, made) == [(1, "create", "pending", None)]
    else:
        assert amz.writes() == 1
        assert _outcomes(amz, made) == [(1, "create", "accepted", None)]


async def test_a_job_lost_after_its_send_is_counted_once(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import publish

    async def gone(*_a: Any, **_k: Any) -> None:
        raise Killed

    made = await approved(amz.pub)
    job_id = await _start(api, amz, made)
    with monkeypatch.context() as dying:
        dying.setattr(publish, "_with_raw", gone)
        assert await _run(job_id) == "killed"
    assert await _taken_up_again(amz, job_id) == "ended"
    assert amz.writes() == 1
    assert _outcomes(amz, made) == [(1, "create", "accepted", None)]


# ---- later sends ----


@pytest.mark.parametrize("how", ["answered", "found by a read", "refused by a later read"])
async def test_our_own_listing_is_read_once_and_changed(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire, how: str
) -> None:
    """Accepted once is ours for good, however the accept was learned and whatever the item reads
    since then."""
    made = await approved(amz.pub)
    if how == "answered":
        await _send(api, amz, made)
    else:
        wire.lost = 1
        job_id = await _start(api, amz, made)
        assert [await _run(job_id), await _run(job_id)] == ["retry", "ended"]
    if how == "refused by a later read":
        amz.pub.conn.execute(
            "UPDATE listing_submissions SET outcome = 'rejected', error_code = 'PUBLISH_FAILED', "
            "error_report_json = %s, resolved_at = clock_timestamp() WHERE listing_id = %s",
            [json.dumps({"status": "failed", "error_code": "PUBLISH_FAILED"}), made.listing_id],
        )
    calls = len(amz.state.calls)
    newer = await _new_version(amz.pub, made)
    await _send(api, amz, newer)
    assert [c["method"] for c in amz.state.calls[calls:]] == ["GET", "PATCH"]
    first = "rejected" if how == "refused by a later read" else "superseded"
    assert [one[2] for one in _outcomes(amz, made)] == [first, "accepted"]


@pytest.mark.parametrize("old", [True, False])
async def test_a_size_refused_at_first_is_not_taken_from_the_seller_later(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    wire: Wire,
    monkeypatch: pytest.MonkeyPatch,
    old: bool,
) -> None:
    """One size is refused at the first send. If the seller then makes that SKU, a later send
    writes nothing; if not, the later send makes it, and writes no other one: nothing of them
    changed."""
    parent, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=parent)
    refused = sorted(kids)[1]
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    amz.state.spapi_invalid.add(refused)
    amz.state.spapi_issues[refused] = [
        {"code": "19038", "message": "Refused.", "severity": "ERROR", "attributeNames": []}
    ]
    await _send(api, amz, made)
    assert amz.pub.listing(made.listing_id)["status_reason"] == "publish_partial"
    amz.state.spapi_invalid.discard(refused)
    if old:
        _seller_has(amz, refused)
    writes = amz.writes()
    newer = await _new_version(amz.pub, made)
    job_id = await _send(api, amz, newer)
    if old:
        _stopped(amz, job_id, refused, SENT_BEFORE)
        assert amz.writes() == writes
        assert _title(amz, refused) == OLD_TITLE
    else:
        assert _outcomes(amz, made)[-1][1:3] == ("patch", "accepted")
        assert amz.writes() == writes + 1


async def _adopted_edit(api: httpx.AsyncClient, amz: AmzWorld, wire: Wire) -> tuple[Made, str, int]:
    """An approved text edit of a listing that was brought in; the writes so far."""
    from .test_adopted_publish_inert import _approve

    made = await approved(amz.pub)
    await _send(api, amz, made)
    _make_import_rooted(amz.pub, made.listing_id)
    mine = await edited(api, amz.world, made)
    assert (await _approve(amz.pub, mine.listing_id, mine.version_id)).http_status == 200
    return mine, _sku(amz.pub, made), amz.writes()


async def test_a_listing_brought_in_is_changed_as_before(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    made, _brought, writes = await _adopted_edit(api, amz, wire)
    job_id = await _send(api, amz, made)
    assert amz.pub.job(job_id)["status"] == "succeeded"
    assert amz.writes() == writes + 1
    assert amz.state.calls[-1]["method"] == "PATCH"


@pytest.mark.parametrize("answer", ["404", "400", "invalid", "accepted"])
async def test_a_listing_brought_in_that_is_gone_gets_no_write(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire, answer: str
) -> None:
    made, sku, writes = await _adopted_edit(api, amz, wire)
    await amz.control(spapi_deleted=[sku], spapi_unknown_change=answer)
    job_id = await _send(api, amz, made)
    status, _code, words = _said(amz, job_id)
    assert status == "failed"
    assert sku in words and "no longer on Amazon" in words, words
    assert amz.writes() == writes
    assert amz.pub.listing(made.listing_id)["published_version_id"] != made.version_id


@pytest.mark.parametrize(
    ("status", "code", "task"),
    [
        (401, "AUTH_EXPIRED", "reconnect_account"),
        (403, "ACCOUNT_PERMISSION_DENIED", "permission_decision"),
    ],
)
async def test_a_refused_account_after_a_lost_answer_keeps_the_item_ours(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire, status: int, code: str, task: str
) -> None:
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    wire.lost = 1
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "retry"
    amz.state.spapi_get[sku] = "gone"  # not shown yet
    wire.fault = lambda r: httpx.Response(status, json={}) if r.method == "PUT" else None
    assert await _run(job_id) == "ended"
    listing = amz.pub.listing(made.listing_id)
    assert (listing["status"], listing["status_reason"]) == (
        "blocked",
        "marketplace_action_required",
    )
    (sub,) = amz.pub.submissions(made.listing_id)
    assert (sub["outcome"], sub["error_code"]) == ("error", "SUBMISSION_NOT_APPLIED")
    assert sub["error_report_json"]["error_code"] == code  # the reason is kept
    assert amz.pub.job(job_id)["error_code"] == code
    assert amz.pub.rows(
        "SELECT t.kind FROM listing_issues i JOIN human_tasks t ON t.id = i.human_task_id "
        "WHERE i.job_id = %s",
        [job_id],
    ) == [(task,)]
    _apply_tasks(amz.pub, job_id)
    del amz.state.spapi_get[sku]
    wire.fault = lambda _r: None
    again = await _send(api, amz, made)
    assert amz.pub.job(again)["status"] == "succeeded"
