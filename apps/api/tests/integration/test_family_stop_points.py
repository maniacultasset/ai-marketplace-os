"""A family's send that stops at any point [DB]: what the next run does, and how many times each SKU
was asked for at the marketplace. One case for each place a run can end.

The real `AmazonAdapter` on the fake marketplace, with every item of the seller in one store. A
run that ends is an exception in the step before or after an item (`_ends`); `Line` counts every
PUT and PATCH by its exact SKU, also one the marketplace never got to answer."""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import Callable
from typing import Any
from urllib.parse import unquote

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved
from .review_support import Made, edited
from .test_corrected_fact_resend import _approve
from .test_first_refusals import _sku
from .test_first_send_existing_sku import (
    Killed,
    Wire,
    _outcomes,
    _run,
    _said,
    _seller_has,
    _start,
    _taken_up_again,
    _unsure,
)
from .test_publish_identifiers import _family, _new_version
from .test_publish_lost_lease import _lose_lease

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]

SLOW = {"errors": [{"code": "QuotaExceeded", "message": "slow down"}]}


class Line(Wire):
    """`Wire` with a count of the writes asked for, and answers lost for chosen SKUs."""

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.asked: list[tuple[str, str]] = []
        self.bodies: dict[str, list[Any]] = {}
        self.drop: set[str] = set()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        sku = _last(request)
        write = request.method in ("PUT", "PATCH")
        if write:
            self.asked.append((request.method, sku))
            self.bodies.setdefault(sku, []).append(json.loads(await request.aread()))
        response = await super().handle_async_request(request)
        if write and sku in self.drop:
            self.drop.discard(sku)
            raise httpx.ReadTimeout("no answer")
        return response

    def count(self, method: str = "PUT") -> Counter[str]:
        return Counter(sku for how, sku in self.asked if how == method)


def _last(request: httpx.Request) -> str:
    return unquote(request.url.path).rsplit("/", 1)[-1]


@pytest.fixture
def line(amz: AmzWorld) -> Line:
    amz.transport = made = Line(amz.app)
    amz.state.spapi_one_store = True
    return made


class Family:
    def __init__(self, made: Made, parent: str, sizes: list[str]) -> None:
        self.made, self.parent, self.sizes = made, parent, sizes
        self.skus = [parent, *sizes]

    def once(self, *but: str) -> dict[str, int]:
        return {sku: 1 for sku in self.skus if sku not in but}


async def _new(amz: AmzWorld) -> Family:
    parent, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=parent)
    order = [
        row[0]
        for row in amz.pub.rows(
            "SELECT c.sku FROM products c JOIN products p ON p.id = c.parent_product_id "
            "WHERE p.sku = %s ORDER BY c.sku",
            [parent],
        )
    ]
    assert sorted(order) == sorted(kids)
    return Family(made, parent, order)


async def _new_words(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> Made:
    """The seller's next version, approved: a new title, which every item of a family shows."""
    current = amz.pub.listing(made.listing_id)["current_version_id"]
    newer = await edited(api, amz.world, Made(made.listing_id, current, made.job_id))
    assert (await _approve(api, amz, newer))["http_status"] == 200
    return newer


def _ends(
    patch: pytest.MonkeyPatch, step: str, sku: str, *, done: bool, how: type[BaseException] = Killed
) -> None:
    """The run ends at `step` of `sku`: after the step itself when `done`, else instead of it."""
    from app.workers.publish_family import FamilySteps

    real: Callable[..., Any] = getattr(FamilySteps, step)

    async def ending(self: Any, arg: Any) -> Any:
        at = arg if isinstance(arg, str) else arg.seller_sku
        if at != sku:
            return await real(self, arg)
        if done:
            await real(self, arg)
        raise how

    patch.setattr(FamilySteps, step, ending)


async def _killed(
    api: httpx.AsyncClient, amz: AmzWorld, one: Family, step: str, sku: str, *, done: bool
) -> str:
    job_id = await _start(api, amz, one.made)
    with pytest.MonkeyPatch.context() as dying:
        _ends(dying, step, sku, done=done)
        assert await _run(job_id) == "killed"
    return job_id


def _older(amz: AmzWorld) -> None:
    """The five minutes of every mark are over."""
    amz.pub.conn.execute(
        "UPDATE publish_field_results SET created_at = created_at - interval '6 minutes' "
        "WHERE field = 'request'"
    )


def _refused_paths(amz: AmzWorld, one: Family) -> dict[str, set[str]]:
    """What the newest send keeps for the next one, by SKU."""
    out: dict[str, set[str]] = {}
    for sku, field in amz.pub.rows(
        "SELECT i.seller_sku, r.field FROM publish_field_results r JOIN listing_items i "
        "ON i.id = r.listing_item_id WHERE r.status = 'failed' AND r.submission_id = "
        "(SELECT id FROM listing_submissions WHERE listing_id = %s ORDER BY created_at DESC, id "
        "LIMIT 1)",
        [one.made.listing_id],
    ):
        out.setdefault(sku, set()).add(field)
    return out


def _published(amz: AmzWorld, one: Family) -> None:
    listing = amz.pub.listing(one.made.listing_id)
    assert (listing["status"], listing["published_version_id"]) == (
        "published",
        one.made.version_id,
    )


ACCEPTED = [(1, "create", "accepted", None)]
OPEN = [(1, "create", "pending", None)]
CLOSED = [(1, "create", "partially_accepted", "API_REJECTED_PARTIAL")]
WAIT = "Wait 5 minutes, then press Publish. Kuinn looks first and sends only what is missing."


def _waits(amz: AmzWorld, job_id: str, one: Family, sku: str, answered: int) -> None:
    text = f"Amazon did not answer for the SKU {sku}. {answered} of 5 items have an answer. {WAIT}"
    if sku == one.parent:
        text = (
            f"Amazon did not answer for {sku}, the main item of this product, so the rest was not "
            f"sent yet. {WAIT}"
        )
    assert _said(amz, job_id) == ("failed", "SUBMISSION_NOT_APPLIED", text)


# ---- before and after a mark ----


async def test_before_the_first_mark(api: httpx.AsyncClient, amz: AmzWorld, line: Line) -> None:
    one = await _new(amz)
    job_id = await _killed(api, amz, one, "before", one.parent, done=False)
    assert line.asked == []
    assert await _taken_up_again(amz, job_id) == "ended"
    assert line.count() == one.once() and _outcomes(amz, one.made) == ACCEPTED
    _published(amz, one)


async def test_after_a_sizes_mark_before_its_write(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    late = one.sizes[1]
    job_id = await _killed(api, amz, one, "before", late, done=True)
    assert line.count() == {one.parent: 1, one.sizes[0]: 1}
    assert await _taken_up_again(amz, job_id) == "ended"
    # the others go, this one is looked for and waits
    assert line.count() == one.once(late) and _outcomes(amz, one.made) == OPEN
    _waits(amz, job_id, one, late, answered=4)
    # asked again too soon: it looks and still writes nothing
    again = await _start(api, amz, one.made)
    assert await _run(again) == "ended"
    _waits(amz, again, one, late, answered=4)
    assert line.count() == one.once(late)
    await _closes_without(api, amz, line, one, late, asked=0)


async def _closes_without(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, one: Family, late: str, *, asked: int
) -> None:
    """The time of `late` is over: the send closes, and the next one has every path of it."""
    _older(amz)
    assert await _run(await _start(api, amz, one.made)) == "ended"
    want = one.once(late) | ({late: asked} if asked else {})
    assert line.count() == want  # a new write of it needs a send with a new number
    assert _outcomes(amz, one.made) == CLOSED
    kept = _refused_paths(amz, one)
    assert set(kept) == {late}
    assert {"content.title", "facts.selling_price"} <= kept[late]
    text = (
        f"Amazon did not answer for the SKU {late} and does not show it. Press Publish to send it "
        "again."
    )
    issues = amz.pub.rows(
        "SELECT message FROM listing_issues WHERE listing_id = %s AND field_path = 'listing' "
        "AND status = 'open'",
        [one.made.listing_id],
    )
    assert issues == [(text,)]


async def test_after_the_parents_mark_before_its_write(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    job_id = await _killed(api, amz, one, "before", one.parent, done=True)
    assert await _taken_up_again(amz, job_id) == "ended"
    assert line.asked == [] and _outcomes(amz, one.made) == OPEN
    _waits(amz, job_id, one, one.parent, answered=0)
    _older(amz)
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count() == one.once()
    assert _outcomes(amz, one.made) == [
        (1, "create", "error", "SUBMISSION_NOT_APPLIED"),
        (2, "create", "accepted", None),
    ]
    _published(amz, one)


# ---- a write with no answer ----


@pytest.mark.parametrize("which", [0, 2, 4])
async def test_after_a_write_the_marketplace_took(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, which: int
) -> None:
    one = await _new(amz)
    line.drop.add(one.skus[which])
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    assert line.count() == one.once() and _outcomes(amz, one.made) == ACCEPTED
    _published(amz, one)


def _down(sku: str) -> Callable[[httpx.Request], Any]:
    left = [httpx.Response(503, json={})]
    return lambda r: left.pop() if left and r.method == "PUT" and _last(r) == sku else None


async def test_after_a_write_the_marketplace_did_not_take(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    late = one.sizes[1]
    line.fault = _down(late)
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    _waits(amz, job_id, one, late, answered=4)
    await _closes_without(api, amz, line, one, late, asked=1)


async def test_after_a_parent_the_marketplace_did_not_take(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    line.fault = _down(one.parent)
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    _waits(amz, job_id, one, one.parent, answered=0)
    assert line.count() == {one.parent: 1}
    _older(amz)
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count() == {**one.once(), one.parent: 2}  # only the second was taken
    assert _outcomes(amz, one.made)[-1] == (2, "create", "accepted", None)


# ---- an answer that was not stored ----


async def test_after_an_answer_before_its_commit(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    job_id = await _killed(api, amz, one, "after", one.sizes[1], done=False)
    assert await _taken_up_again(amz, job_id) == "ended"
    assert line.count() == one.once() and _outcomes(amz, one.made) == ACCEPTED


async def test_after_a_refusal_before_its_commit(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    amz.state.spapi_invalid.add(one.parent)
    job_id = await _killed(api, amz, one, "after", one.parent, done=False)
    assert await _taken_up_again(amz, job_id) == "ended"
    _waits(amz, job_id, one, one.parent, answered=0)
    amz.state.spapi_invalid.clear()
    _older(amz)
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count() == {**one.once(), one.parent: 2}  # refused, then taken
    assert _outcomes(amz, one.made)[-1] == (2, "create", "accepted", None)


# ---- between two items ----


@pytest.mark.parametrize("which", [0, 1, 3])
async def test_between_two_items(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, which: int
) -> None:
    """Also after the parent alone: a taken parent gets all its sizes."""
    one = await _new(amz)
    job_id = await _killed(api, amz, one, "after", one.skus[which], done=True)
    assert line.count() == dict.fromkeys(one.skus[: which + 1], 1)
    assert await _taken_up_again(amz, job_id) == "ended"
    assert line.count() == one.once() and _outcomes(amz, one.made) == ACCEPTED
    _published(amz, one)


async def test_after_a_refused_parent_no_size_goes(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    amz.state.spapi_invalid.add(one.parent)
    job_id = await _killed(api, amz, one, "after", one.parent, done=True)
    assert await _taken_up_again(amz, job_id) == "ended"
    assert line.count() == {one.parent: 1}
    assert [o[2] for o in _outcomes(amz, one.made)] == ["rejected"]
    assert set(_refused_paths(amz, one)) == {one.parent}


async def test_after_the_last_answer_nothing_is_asked(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import publish

    async def gone(*_a: Any, **_k: Any) -> None:
        raise Killed

    one = await _new(amz)
    job_id = await _start(api, amz, one.made)
    with monkeypatch.context() as dying:
        dying.setattr(publish, "_with_raw", gone)
        assert await _run(job_id) == "killed"
    calls = len(amz.state.calls)
    assert await _taken_up_again(amz, job_id) == "ended"
    assert len(amz.state.calls) == calls
    assert line.count() == one.once() and _outcomes(amz, one.made) == ACCEPTED
    _published(amz, one)


# ---- shown late ----


async def test_a_parent_shown_late_gets_the_same_content_again(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    line.drop.add(one.parent)
    amz.state.spapi_get[one.parent] = "gone"
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    _older(amz)
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count() == {**one.once(), one.parent: 2}
    first, second = line.bodies[one.parent]
    assert first == second


async def test_a_size_shown_after_its_send_was_closed_is_ours(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    late = one.sizes[2]
    line.drop.add(late)
    amz.state.spapi_get[late] = "gone"
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    await _closes_without(api, amz, line, one, late, asked=1)
    del amz.state.spapi_get[late]
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count() == one.once() and line.count("PATCH") == {late: 1}
    assert _outcomes(amz, one.made)[-1] == (2, "patch", "accepted", None)
    _published(amz, one)


async def test_a_parent_shown_between_two_sends_stays_ours(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """The first send noted that it was not there, so it is Kuinn's for the second one too."""
    one = await _new(amz)
    line.drop.add(one.parent)
    amz.state.spapi_get[one.parent] = "gone"
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    _older(amz)
    size = one.sizes[0]
    line.fault = lambda r: (
        httpx.Response(500, json={}) if r.method == "GET" and _last(r) == size else None
    )
    again = await _start(api, amz, one.made)
    assert await _run(again) == "retry"  # the first send is closed, the second not begun
    line.fault = lambda _r: None
    del amz.state.spapi_get[one.parent]
    line.drop.add(one.parent)
    assert await _run(again) == "retry"
    assert await _run(again) == "ended"
    assert line.count() == {**one.once(), one.parent: 2}
    assert _outcomes(amz, one.made)[-1] == (2, "create", "accepted", None)


async def test_a_size_that_was_never_made_goes_whole_in_the_next_send(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """The step the seller reads ("Press Publish to send it again") does it: that size as a new
    item, and nothing else is touched."""
    one = await _new(amz)
    late = one.sizes[1]
    line.fault = _down(late)
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    await _closes_without(api, amz, line, one, late, asked=1)
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count() == {**one.once(), late: 2} and line.count("PATCH") == {}
    first, second = line.bodies[late]
    assert first == second
    assert _outcomes(amz, one.made)[-1] == (2, "patch", "accepted", None)
    _published(amz, one)


# ---- a send with new items and changes ----


async def _one_size_missing(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> tuple[Family, str, str]:
    """A family the marketplace took but for one size, and the job of its next version."""
    one = await _new(amz)
    late = one.sizes[1]
    amz.state.spapi_invalid.add(late)
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert _outcomes(amz, one.made)[-1][2] == "partially_accepted"
    amz.state.spapi_invalid.clear()
    one.made = await _new_words(api, amz, one.made)
    line.asked.clear()
    line.bodies.clear()
    return one, late, await _start(api, amz, one.made)


async def test_a_missing_size_goes_whole_and_the_others_as_a_change(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one, late, job_id = await _one_size_missing(api, amz, line)
    assert await _run(job_id) == "ended"
    assert line.count() == {late: 1} and line.count("PATCH") == one.once(late)
    assert _outcomes(amz, one.made)[-1] == (1, "patch", "accepted", None)
    assert "listing" in amz.pub.submissions(one.made.listing_id)[-1]["field_paths"]
    _published(amz, one)
    # it is there now: the next version is a change of every item
    one.made = await _new_words(api, amz, one.made)
    line.asked.clear()
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count() == {} and line.count("PATCH") == one.once()
    assert _outcomes(amz, one.made)[-1][1:3] == ("update", "accepted")


async def test_the_sizes_that_never_went_are_added_by_the_next_send(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    stop = one.sizes[1]
    line.fault = lambda r: (
        httpx.Response(429, json=SLOW) if r.method == "PUT" and _last(r) == stop else None
    )
    assert await _run(await _start(api, amz, one.made)) == "ended"
    report = json.dumps(amz.pub.submissions(one.made.listing_id)[-1]["error_report_json"])
    left = ", ".join(one.sizes[2:])
    assert (
        f"Not sent yet, because Amazon stopped answering before them: {left}. Send again to add "
        "them." in report
    )
    line.fault = lambda _r: None
    line.asked.clear()
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count() == dict.fromkeys(one.sizes[1:], 1) and line.count("PATCH") == {}
    _published(amz, one)


@pytest.mark.parametrize("taken", [True, False], ids=["taken", "not taken"])
async def test_a_missing_size_with_no_answer_is_looked_for_like_a_first_one(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, taken: bool
) -> None:
    one, late, job_id = await _one_size_missing(api, amz, line)
    if taken:
        line.drop.add(late)
    else:
        line.fault = _down(late)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    assert line.count() == {late: 1} and line.count("PATCH") == one.once(late)
    if taken:
        assert _outcomes(amz, one.made)[-1] == (1, "patch", "accepted", None)
        _published(amz, one)
        return
    _waits(amz, job_id, one, late, answered=4)
    _older(amz)
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count() == {late: 1}
    assert _outcomes(amz, one.made)[-1][1:3] == ("patch", "partially_accepted")
    line.asked.clear()
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.asked == [("PUT", late)]
    _published(amz, one)


async def test_no_size_is_added_to_a_parent_that_is_not_there(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one, late, job_id = await _one_size_missing(api, amz, line)
    await amz.control(spapi_deleted=[one.parent])
    assert await _run(job_id) == "ended"
    assert line.count() == {} and line.count("PATCH") == one.once(late, one.parent)
    assert _outcomes(amz, one.made)[-1][1:3] == ("patch", "partially_accepted")
    assert _refused_paths(amz, one) == {one.parent: {"listing"}, late: {"listing"}}
    report = amz.pub.submissions(one.made.listing_id)[-1]["error_report_json"]
    assert [e["message"] for e in report["errors"]] == [
        f"Amazon does not find {one.parent}, so their change was not made. Check them in your "
        "Amazon seller account."
    ]


# ---- a rate limit ----


async def test_a_rate_limit_before_anything_was_taken(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    line.fault = lambda r: httpx.Response(429, json=SLOW) if r.method == "PUT" else None
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    line.fault = lambda _r: None
    line.asked.clear()
    assert await _run(job_id) == "ended"
    assert line.count() == one.once()
    assert _outcomes(amz, one.made) == [
        (1, "create", "error", "RATE_LIMITED"),
        (2, "create", "accepted", None),
    ]


async def _published_then_changed(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> tuple[Family, str]:
    """An accepted family and the job of its next version."""
    one = await _new(amz)
    assert await _run(await _start(api, amz, one.made)) == "ended"
    one.made = await _new_words(api, amz, one.made)
    line.asked.clear()
    line.bodies.clear()
    return one, await _start(api, amz, one.made)


async def test_a_rate_limit_after_a_refused_change_keeps_every_other_change(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one, job_id = await _published_then_changed(api, amz, line)
    amz.state.spapi_invalid.add(one.parent)
    second = one.sizes[0]
    line.fault = lambda r: (
        httpx.Response(429, json=SLOW) if r.method == "PATCH" and _last(r) == second else None
    )
    assert await _run(job_id) == "retry"
    kept = _refused_paths(amz, one)
    assert set(kept) == set(one.skus)
    assert "content.title" in kept[one.sizes[-1]]
    assert "facts.selling_price" not in kept[one.sizes[-1]]  # it did not change
    line.fault = lambda _r: None
    amz.state.spapi_invalid.clear()
    line.asked.clear()
    assert await _run(job_id) == "ended"
    assert line.count("PATCH") == one.once()
    assert _outcomes(amz, one.made)[-1][2] == "accepted"


async def test_a_retry_takes_the_sizes_that_never_went(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one, job_id = await _published_then_changed(api, amz, line)
    stop = one.sizes[1]
    line.fault = lambda r: (
        httpx.Response(429, json=SLOW) if r.method == "PATCH" and _last(r) == stop else None
    )
    assert await _run(job_id) == "ended"
    assert _outcomes(amz, one.made)[-1][2:] == ("partially_accepted", "RATE_LIMITED")
    line.fault = lambda _r: None
    line.asked.clear()
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count("PATCH") == dict.fromkeys(one.sizes[1:], 1)
    _published(amz, one)


@pytest.mark.parametrize(
    ("status", "code"), [(401, "AUTH_EXPIRED"), (403, "ACCOUNT_PERMISSION_DENIED")]
)
async def test_an_account_refused_after_a_part_was_taken(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, status: int, code: str
) -> None:
    """The next run is refused from its first read: the send still says what was taken."""
    one = await _new(amz)
    job_id = await _killed(api, amz, one, "after", one.sizes[0], done=True)
    line.fault = lambda _r: httpx.Response(status, json={})
    assert await _taken_up_again(amz, job_id) == "ended"
    assert _outcomes(amz, one.made) == [(1, "create", "partially_accepted", code)]
    assert line.count() == dict.fromkeys(one.skus[:2], 1)
    assert set(_refused_paths(amz, one)) == set(one.sizes[1:])


async def test_a_new_send_waits_for_an_item_with_no_answer(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    """A rate limit closed the send while one size had no answer yet: the next send looks for that
    size and keeps its five minutes too."""
    one = await _new(amz)
    late = one.sizes[0]
    line.fault = _down(late)
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    line.fault = lambda r: (
        httpx.Response(429, json=SLOW) if r.method == "PUT" and _last(r) == one.sizes[1] else None
    )
    assert await _run(job_id) == "ended"
    assert _outcomes(amz, one.made) == [(1, "create", "partially_accepted", "RATE_LIMITED")]
    assert set(_refused_paths(amz, one)) == set(one.sizes)
    line.fault = lambda _r: None
    asked = list(line.asked)
    again = await _start(api, amz, one.made)
    assert await _run(again) == "ended"
    text = f"Amazon did not answer for the SKU {late}. {WAIT}"
    assert _said(amz, again) == ("failed", "SUBMISSION_NOT_APPLIED", text)
    assert line.asked == asked and len(_outcomes(amz, one.made)) == 1


# ---- the tries of a job ----


async def test_after_the_third_try_a_person_goes_on_with_the_same_send(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    job_id = await _killed(api, amz, one, "after", one.sizes[0], done=True)
    line.fault = lambda r: httpx.Response(500, json={}) if r.method == "GET" else None
    assert await _taken_up_again(amz, job_id) == "retry"
    assert await _run(job_id) == "ended"
    assert amz.pub.listing(one.made.listing_id)["status"] == "failed"
    assert _outcomes(amz, one.made) == OPEN
    line.fault = lambda _r: None
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count() == one.once() and _outcomes(amz, one.made) == ACCEPTED
    _published(amz, one)


async def test_a_run_that_is_out_of_time_stops_in_front_of_a_write(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import publish_family

    now = [0.0]
    monkeypatch.setattr(publish_family, "clock", lambda: now[0])
    one = await _new(amz)
    job_id = await _start(api, amz, one.made)
    third = one.sizes[1]

    def slow(request: httpx.Request) -> None:
        if request.method == "PUT" and _last(request) == third:
            now[0] += publish_family.TIME_STOP_S + 1

    line.fault = slow
    assert await _run(job_id) == "retry"
    assert line.count() == dict.fromkeys(one.skus[:3], 1)
    assert await _run(job_id) == "ended"
    assert line.count() == one.once() and _outcomes(amz, one.made) == ACCEPTED


async def test_no_connection_is_tried_again_in_the_same_run(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import publish_family

    waited: list[float] = []

    async def pause(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(publish_family, "pause", pause)
    one = await _new(amz)
    left = [httpx.ConnectError("x"), httpx.ConnectError("x")]
    line.fault = lambda r: (
        left.pop() if left and r.method == "PUT" and _last(r) == one.sizes[1] else None
    )
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert waited == [2.0, 5.0] and _outcomes(amz, one.made) == ACCEPTED
    assert Counter(c["path"].rsplit("/", 1)[-1] for c in amz.state.calls if c["method"] == "PUT") == one.once()  # fmt: skip


# ---- two workers ----


async def test_a_second_worker_writes_no_item_the_first_one_has(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first one is held between its mark and its write. It writes that item once, later, its
    answer counts, and it writes nothing more."""
    from app.workers.publish_family import FamilySteps

    one = await _new(amz)
    held = one.sizes[1]
    job_id = await _start(api, amz, one.made)
    reached, go_on = asyncio.Event(), asyncio.Event()
    real = FamilySteps.before

    async def slow(self: Any, sku: str) -> Any:
        step = await real(self, sku)
        if sku == held and not reached.is_set():
            reached.set()
            await go_on.wait()
        return step

    monkeypatch.setattr(FamilySteps, "before", slow)
    first = asyncio.create_task(_run(job_id))
    await asyncio.wait_for(reached.wait(), 20)
    await _lose_lease(amz, job_id)
    assert await _run(job_id) == "ended"
    assert line.count() == one.once(held)
    _waits(amz, job_id, one, held, answered=4)
    go_on.set()
    await first
    assert line.count() == one.once()
    assert await _run(await _start(api, amz, one.made)) == "ended"
    assert line.count() == one.once() and _outcomes(amz, one.made) == ACCEPTED


async def test_a_run_does_not_write_an_item_that_got_its_mark_meanwhile(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    from app.repositories.uow import tenant_uow
    from app.workers.publish_family import FamilySteps

    one = await _new(amz)
    taken = one.sizes[1]
    job_id = await _start(api, amz, one.made)
    real = FamilySteps.before

    async def late(self: Any, sku: str) -> Any:
        if sku == taken:
            async with tenant_uow(amz.world.tenant("acme")) as uow:
                send = await uow.submissions.latest(one.made.listing_id)
                assert send is not None
                items = await uow.listing_items.for_listing(one.made.listing_id)
                assert await uow.field_results.add_mark(
                    send, next(i.id for i in items if i.seller_sku == sku)
                )
        return await real(self, sku)

    with pytest.MonkeyPatch.context() as other:
        other.setattr(FamilySteps, "before", late)
        assert await _run(job_id) == "retry"
    assert line.count() == dict.fromkeys(one.skus[:2], 1) and _outcomes(amz, one.made) == OPEN
    assert await _run(job_id) == "ended"
    assert line.count() == one.once(taken)
    _waits(amz, job_id, one, taken, answered=4)


# ---- a change with no answer ----


async def test_a_change_with_no_answer_goes_once_more_for_that_item_only(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one, job_id = await _published_then_changed(api, amz, line)
    lost = one.sizes[1]
    line.drop.add(lost)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    assert line.count("PATCH") == {**one.once(), lost: 2} and line.count() == {}
    first, second = line.bodies[lost]
    assert first == second
    assert _outcomes(amz, one.made)[-1][1:3] == ("update", "accepted")


async def test_a_size_the_marketplace_does_not_find_does_not_stop_the_others(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one, job_id = await _published_then_changed(api, amz, line)
    lost = one.sizes[1]
    await amz.control(spapi_deleted=[lost])
    assert await _run(job_id) == "ended"
    assert line.count("PATCH") == one.once(lost) and line.count() == {}
    assert _outcomes(amz, one.made)[-1][2] == "partially_accepted"
    assert _refused_paths(amz, one) == {lost: {"listing"}}
    report = json.dumps(amz.pub.submissions(one.made.listing_id)[-1]["error_report_json"])
    assert f"Amazon does not find {lost}, so their change was not made." in report


async def test_a_family_that_is_not_there_at_all_gets_no_change(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one, job_id = await _published_then_changed(api, amz, line)
    await amz.control(spapi_deleted=one.skus)
    assert await _run(job_id) == "ended"
    assert line.asked == [] and len(_outcomes(amz, one.made)) == 1
    assert _said(amz, job_id)[1] == "SUBMISSION_NOT_APPLIED"


# ---- a look by itself ----


@pytest.mark.parametrize("shown", [True, False])
async def test_a_look_settles_a_send_only_when_every_item_is_there(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, shown: bool
) -> None:
    one = await _new(amz)
    last = one.sizes[-1]
    line.drop.add(last)
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    if not shown:
        amz.state.spapi_get[last] = "gone"
    asked = list(line.asked)
    amz.pub.conn.execute(
        """UPDATE job_runs SET payload_json = payload_json || '{"trigger": "read"}' """
        "WHERE id = %s",
        [job_id],
    )
    assert await _run(job_id) == "ended"
    assert line.asked == asked  # a look writes nothing
    assert _outcomes(amz, one.made) == (ACCEPTED if shown else OPEN)


# ---- whose item it is ----


async def test_a_size_the_seller_made_meanwhile_gets_no_write(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    job_id = await _killed(api, amz, one, "after", one.sizes[0], done=True)
    _seller_has(amz, one.sizes[2])
    assert await _taken_up_again(amz, job_id) == "ended"
    assert _said(amz, job_id)[1] == "SKU_CONFLICT"
    assert line.count() == dict.fromkeys(one.skus[:3], 1)
    assert _outcomes(amz, one.made) == OPEN


async def test_a_send_whose_plan_cannot_be_read_is_not_gone_on_with(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    from app.adapters.storage import get_storage, submissions_bucket

    one = await _new(amz)
    job_id = await _killed(api, amz, one, "after", one.sizes[0], done=True)
    asked = list(line.asked)
    key = amz.pub.submissions(one.made.listing_id)[0]["payload_storage_key"]
    await get_storage().delete(submissions_bucket(), key)
    assert await _taken_up_again(amz, job_id) == "ended"
    _unsure(amz, job_id, sorted(asked)[0][1])
    assert line.asked == asked


async def test_a_newer_version_closes_the_older_send_from_its_items(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    job_id = await _killed(api, amz, one, "after", one.sizes[0], done=True)
    line.fault = lambda r: httpx.Response(500, json={}) if r.method == "GET" else None
    assert await _taken_up_again(amz, job_id) == "retry"
    assert await _run(job_id) == "ended"
    line.fault = lambda _r: None
    newer = await _new_words(api, amz, one.made)
    assert await _run(await _start(api, amz, newer)) == "ended"
    assert _outcomes(amz, newer)[0] == (1, "create", "partially_accepted", "API_REJECTED_PARTIAL")
    assert line.count() == one.once()
    assert _outcomes(amz, newer)[1] == (1, "patch", "accepted", None)
    # what the older one made gets the new text, the rest is made with it
    assert line.count("PATCH") == dict.fromkeys(one.skus[:2], 1)


@pytest.mark.parametrize("there", [True, False])
async def test_a_newer_version_waits_for_an_older_item_with_no_answer(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, there: bool
) -> None:
    one = await _new(amz)
    line.drop.add(one.parent)
    amz.state.spapi_get[one.parent] = "gone"
    job_id = await _start(api, amz, one.made)
    assert await _run(job_id) == "retry"
    assert await _run(job_id) == "ended"
    newer = await _new_version(amz.pub, one.made)
    sent = await _start(api, amz, newer)
    assert await _run(sent) == "ended"
    _waits(amz, sent, one, one.parent, answered=0)
    assert line.count() == {one.parent: 1}
    if there:
        del amz.state.spapi_get[one.parent]
    _older(amz)
    assert await _run(await _start(api, amz, newer)) == "ended"
    older = ("partially_accepted", "API_REJECTED_PARTIAL")
    assert _outcomes(amz, newer)[0][2:] == (older if there else ("error", "SUBMISSION_NOT_APPLIED"))
    if not there:
        assert _outcomes(amz, newer)[1] == (1, "create", "accepted", None)


# ---- a single product ----


async def test_a_single_product_keeps_its_calls_and_its_rows(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    from app.adapters.storage import get_storage, submissions_bucket

    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    assert await _run(await _start(api, amz, made)) == "ended"
    assert [c["method"] for c in amz.state.calls] == ["GET", "PUT"]
    assert line.asked == [("PUT", sku)]
    rows = amz.pub.rows(
        "SELECT count(*) FROM publish_field_results WHERE listing_id = %s AND field = 'request'",
        [made.listing_id],
    )
    assert rows == [(0,)]
    key = amz.pub.submissions(made.listing_id)[0]["payload_storage_key"]
    body = json.loads(await get_storage().get(submissions_bucket(), key))
    assert not {"steps", "whole"} & set(body)
