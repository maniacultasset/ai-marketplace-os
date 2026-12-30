"""`AmazonAdapter.send_family` over the in-process fake SP-API: one write per item, `Steps` asked in
front of each and told after it, and what stops one item, the later items or the whole send."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import unquote

import httpx
import pytest
from app.adapters.base import (
    ListingNotFound,
    MarketplaceAmbiguous,
    MarketplaceUnavailable,
    RateLimited,
)
from mkos_schemas.codes import ErrorCode
from tests.adapters.amazon_support import amazon_adapter, amazon_family
from tests.support.fake_marketplace import build_fake

SLOW = {"errors": [{"code": "QuotaExceeded", "message": "slow down"}]}


class Steps:
    """What a job keeps, in memory. `known`: the answer of `before` by SKU."""

    def __init__(self, answered: Mapping[str, Any] | None = None, later: Any = ()) -> None:
        self.answered: dict[str, Any] = dict(answered or {})
        self.later = set(later)
        self.started = bool(self.answered or self.later)
        self.known: dict[str, Any] = {}
        self.tries = 0
        self.told: list[tuple[str, str]] = []

    async def before(self, sku: str) -> Any:
        self.told.append(("before", sku))
        return self.known.get(sku, "write")

    async def again(self, sku: str, tries: int) -> bool:
        self.told.append(("again", sku))
        return tries <= self.tries

    async def after(self, item: Any) -> None:
        self.told.append(("after", item.seller_sku))


class Faults(httpx.AsyncBaseTransport):
    """`by_sku[sku](request)`: a response or an exception in the place of the fake's answer."""

    def __init__(self, app: Any) -> None:
        self.inner = httpx.ASGITransport(app)
        self.by_sku: dict[str, Callable[[], Any]] = {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        made = self.by_sku.get(unquote(request.url.path).rsplit("/", 1)[-1])
        found = made() if made is not None else None
        if isinstance(found, Exception):
            raise found
        if found is not None:
            return found  # type: ignore[no-any-return]
        return await self.inner.handle_async_request(request)


class World:
    def __init__(self, **over: Any) -> None:
        self.app = build_fake()
        self.fake = self.app.state.fake
        self.wire = Faults(self.app)
        self.adapter = amazon_adapter(self.app, transport=self.wire)
        self.item = amazon_family(**over)
        self.skus = [u.seller_sku for u in self.item.units()]

    @property
    def whole(self) -> dict[str, Any]:
        return dict.fromkeys(self.skus)

    def change(self, *paths: str) -> dict[str, Any]:
        return {sku: list(paths) for sku in self.skus}

    def writes(self) -> list[tuple[str, str]]:
        return [
            (c["method"], unquote(c["path"]).rsplit("/", 1)[-1])
            for c in self.fake.calls
            if c["method"] in ("PUT", "PATCH")
        ]


def _states(result: Any) -> dict[str, set[str]]:
    return {i.seller_sku: {f.status for f in i.fields} for i in result.items}


def _words(result: Any) -> list[str]:
    return [e.message for e in result.error.errors if e.field == "listing"]


# ---- the same calls as the two sends it stands for ----


async def test_a_new_family_makes_the_calls_and_the_result_of_a_create() -> None:
    one, two = World(), World()
    two.item = one.item
    steps = Steps()
    made = await one.adapter.send_family(one.item, one.whole, steps)
    plain = await two.adapter.create_listing(two.item)
    assert [(c["method"], c["path"], c["body"]) for c in one.fake.calls] == [
        (c["method"], c["path"], c["body"]) for c in two.fake.calls
    ]
    assert made.model_dump(exclude={"submission_ref", "raw_response_digest"}) == plain.model_dump(
        exclude={"submission_ref", "raw_response_digest"}
    )
    assert steps.told == [(what, sku) for sku in one.skus for what in ("before", "after")]


async def test_a_change_makes_the_calls_and_the_result_of_an_update() -> None:
    one, two = World(), World()
    two.item = one.item
    plan = one.change("content.title", "content.description")
    for world in (one, two):
        await world.adapter.create_listing(world.item)
        world.fake.calls.clear()
    made = await one.adapter.send_family(one.item, plan, Steps())
    plain = await two.adapter.update_listing(two.item, fields=plan)
    assert [(c["method"], c["path"], c["body"]) for c in one.fake.calls] == [
        (c["method"], c["path"], c["body"]) for c in two.fake.calls
    ]
    assert made.model_dump(exclude={"submission_ref", "raw_response_digest"}) == plain.model_dump(
        exclude={"submission_ref", "raw_response_digest"}
    )


# ---- a send that goes on ----


async def test_an_answered_item_is_neither_asked_for_nor_written() -> None:
    first = World()
    done = await first.adapter.create_listing(first.item)
    answered = {i.seller_sku: i for i in done.items[:3]}
    world = World()
    world.item, world.skus = first.item, first.skus
    steps = Steps(answered)
    result = await world.adapter.send_family(world.item, world.whole, steps)
    assert world.writes() == [("PUT", sku) for sku in world.skus[3:]]
    assert {sku for _what, sku in steps.told} == set(world.skus[3:])
    assert result.status == "published"
    assert [i.seller_sku for i in result.items] == world.skus


async def test_an_item_with_no_answer_comes_after_the_ones_never_sent() -> None:
    world = World()
    parent, waiting, *rest = world.skus
    steps = Steps(later=[waiting])
    steps.known[waiting] = "not_shown"
    result = await world.adapter.send_family(world.item, world.whole, steps)
    assert world.writes() == [("PUT", sku) for sku in (parent, *rest)]
    assert steps.told[-1] == ("before", waiting)
    assert result.status == "partially_published"
    assert _states(result)[waiting] == {"failed"}
    assert _words(result) == [
        f"Amazon did not answer for the SKU {waiting} and does not show it. Press Publish to "
        "send it again."
    ]


async def test_a_refused_parent_answered_earlier_sends_no_size() -> None:
    first = World()
    first.fake.spapi_invalid.add(first.skus[0])
    refused = await first.adapter.create_listing(first.item)
    world = World()
    world.item, world.skus = first.item, first.skus
    result = await world.adapter.send_family(
        world.item, world.whole, Steps({world.skus[0]: refused.items[0]})
    )
    assert world.writes() == []
    assert result.status == "failed"
    assert [_states(result)[sku] for sku in world.skus[1:]] == [{"skipped"}] * 4


# ---- what a wrong item stops ----


async def test_a_wrong_item_stops_a_new_family_before_any_call() -> None:
    world = World(children=[{"size": "S", "color": "navy blue"}, {"size": "M", "color": ""}])
    steps = Steps()
    result = await world.adapter.send_family(world.item, world.whole, steps)
    assert world.writes() == [] and steps.told == []
    assert result.status == "failed"


async def test_a_wrong_item_found_after_a_part_went_out_stops_only_itself() -> None:
    world = World(children=[{"size": "S", "color": "navy blue"}, {"size": "M", "color": ""}])
    good = World(children=[{"size": "S", "color": "navy blue"}, {"size": "M", "color": "maroon"}])
    parent, small, wrong = world.skus
    done = await good.adapter.create_listing(good.item)
    earlier = done.items[0].model_copy(update={"seller_sku": parent})
    result = await world.adapter.send_family(world.item, world.whole, Steps({parent: earlier}))
    assert world.writes() == [("PUT", small)]
    states = _states(result)
    assert "succeeded" in states[small] and "failed" in states[wrong]
    assert "succeeded" not in states[wrong]


async def test_an_unmapped_category_stops_every_kind_of_send() -> None:
    world = World(template=None)
    for plan in (world.whole, world.change("content.title")):
        result = await world.adapter.send_family(world.item, plan, Steps())
        assert result.status == "failed" and world.writes() == []


# ---- not found ----


async def test_a_size_that_is_not_found_does_not_stop_the_others() -> None:
    world = World()
    await world.adapter.create_listing(world.item)
    world.fake.calls.clear()
    lost = world.skus[1:3]
    await _gone(world, *lost)
    steps = Steps()
    result = await world.adapter.send_family(world.item, world.change("content.title"), steps)
    assert world.writes() == [("PATCH", sku) for sku in world.skus]
    assert [sku for what, sku in steps.told if what == "after"] == world.skus
    states = _states(result)
    assert [states[sku] for sku in lost] == [{"failed"}] * 2
    assert all(states[sku] == {"succeeded"} for sku in world.skus if sku not in lost)
    assert result.status == "partially_published"
    codes = {f.error.error_code for i in result.items for f in i.fields if f.error is not None}
    assert codes == {ErrorCode.SUBMISSION_NOT_APPLIED}
    assert _words(result) == [
        f"Amazon does not find {lost[0]}, {lost[1]}, so their change was not made. Check them in "
        "your Amazon seller account."
    ]


async def _gone(world: World, *skus: str) -> None:
    for key in [k for k in world.fake.spapi_items if k[1] in skus]:
        del world.fake.spapi_items[key]


async def test_a_family_that_is_not_there_at_all_is_not_found() -> None:
    world = World()
    with pytest.raises(ListingNotFound):
        await world.adapter.send_family(world.item, world.change("content.title"), Steps())
    assert len(world.writes()) == 5


# ---- new items beside changes ----


async def _with_missing(*missing: int) -> tuple[World, list[str]]:
    """A family of which the fake holds everything but some sizes, by place."""
    world = World()
    await world.adapter.create_listing(world.item)
    skus = [world.skus[n] for n in missing]
    await _gone(world, *skus)
    world.fake.calls.clear()
    return world, skus


async def test_a_missing_size_goes_whole_beside_the_changes_of_the_others() -> None:
    world, (late,) = await _with_missing(2)
    result = await world.adapter.send_family(
        world.item, {**world.change("content.title"), late: None}, Steps()
    )
    assert world.writes() == [("PUT" if sku == late else "PATCH", sku) for sku in world.skus]
    assert result.status == "published"


@pytest.mark.parametrize("earlier", [False, True], ids=["in this run", "in an earlier run"])
async def test_no_size_is_added_to_a_parent_that_is_not_found(earlier: bool) -> None:
    world, (late, last) = await _with_missing(2, 4)
    parent = world.skus[0]
    await _gone(world, parent)
    plan = {**world.change("content.title"), late: None, last: None}
    steps = Steps()
    result = await world.adapter.send_family(world.item, plan, steps)
    if earlier:
        world.fake.calls.clear()
        steps = Steps({parent: result.items[0]})
        result = await world.adapter.send_family(world.item, plan, steps)
    changed = [sku for sku in world.skus if sku not in (late, last)]
    assert world.writes() == [("PATCH", sku) for sku in changed[int(earlier) :]]
    states = _states(result)
    assert {sku for sku in world.skus if states[sku] == {"failed"}} == {parent, late, last}
    for item in result.items:
        if item.seller_sku in (late, last):
            assert [f.field for f in item.fields] == ["listing"]
    assert result.status == "partially_published"
    assert _words(result) == [
        f"Amazon does not find {parent}, so their change was not made. Check them in your Amazon "
        "seller account."
    ]


async def test_a_parent_that_is_not_found_with_only_new_sizes_says_which_one() -> None:
    world, _all = await _with_missing(0, 1, 2, 3, 4)
    parent, *sizes = world.skus
    plan = {parent: ["content.title"], **dict.fromkeys(sizes)}
    result = await world.adapter.send_family(world.item, plan, Steps())
    assert world.writes() == [("PATCH", parent)]
    assert result.status == "failed"
    (text,) = _words(result)
    assert text.startswith(f"Amazon does not find {parent}, so")


# ---- a rate limit, a refused account, no answer ----


@pytest.mark.parametrize("status", [429, 401, 403])
async def test_a_send_that_is_stopped_keeps_the_later_items_for_the_next_one(status: int) -> None:
    world = World()
    await world.adapter.create_listing(world.item)
    world.fake.calls.clear()
    stop = world.skus[2]
    world.wire.by_sku[stop] = lambda: httpx.Response(status, json=SLOW)
    plan = world.change("content.title", "content.description")
    result = await world.adapter.send_family(world.item, plan, Steps())
    assert world.writes() == [("PATCH", sku) for sku in world.skus[:2]]
    for item in result.items[2:]:
        assert {f.field: f.status for f in item.fields} == {
            "content.title": "failed",
            "content.description": "failed",
        }
    assert result.status == "partially_published"
    first, note = _words(result)
    names = ", ".join(world.skus[3:])
    assert note == (
        f"Not sent yet, because Amazon stopped answering before them: {names}. Send again to add "
        "them."
    )
    assert first != note


async def test_a_long_list_of_sizes_is_named_in_short() -> None:
    world = World(children=[{"size": s, "color": "navy blue"} for s in ("S", "M", "L", "XL", "XXL", "3XL")])  # fmt: skip
    world.wire.by_sku[world.skus[1]] = lambda: httpx.Response(429, json=SLOW)
    result = await world.adapter.send_family(world.item, world.whole, Steps())
    assert f"before them: {', '.join(world.skus[2:5])} and 2 more. Send" in _words(result)[1]


async def test_a_send_with_nothing_taken_raises_as_before() -> None:
    world = World()
    world.wire.by_sku[world.skus[0]] = lambda: httpx.Response(429, json=SLOW)
    with pytest.raises(RateLimited):
        await world.adapter.send_family(world.item, world.whole, Steps())
    assert world.writes() == []


async def test_a_part_taken_by_an_earlier_run_counts() -> None:
    world = World()
    done = await world.adapter.create_listing(world.item)
    world.fake.calls.clear()
    world.wire.by_sku[world.skus[1]] = lambda: httpx.Response(429, json=SLOW)
    steps = Steps({world.skus[0]: done.items[0]})
    result = await world.adapter.send_family(world.item, world.whole, steps)
    assert result.status == "partially_published" and world.writes() == []


async def test_no_answer_stops_the_send_and_is_not_told_as_one() -> None:
    world = World()
    world.wire.by_sku[world.skus[2]] = lambda: httpx.ReadTimeout("no answer")
    steps = Steps()
    with pytest.raises(MarketplaceAmbiguous):
        await world.adapter.send_family(world.item, world.whole, steps)
    assert world.writes() == [("PUT", sku) for sku in world.skus[:2]]
    assert steps.told[-1] == ("before", world.skus[2])


@pytest.mark.parametrize("tries", [0, 2])
async def test_no_connection_is_tried_again_as_often_as_the_job_allows(tries: int) -> None:
    world = World()
    left = iter([httpx.ConnectError("x")] * 2)
    world.wire.by_sku[world.skus[1]] = lambda: next(left, None)
    steps = Steps()
    steps.tries = tries
    if tries:
        result = await world.adapter.send_family(world.item, world.whole, steps)
        assert result.status == "published"
        assert world.writes() == [("PUT", sku) for sku in world.skus]
        assert steps.told.count(("before", world.skus[1])) == 1
    else:
        with pytest.raises(MarketplaceUnavailable):
            await world.adapter.send_family(world.item, world.whole, steps)
        assert world.writes() == [("PUT", world.skus[0])]


async def test_only_amazon_sends_a_family_item_by_item() -> None:
    from app.adapters.amazon.adapter import AmazonAdapter
    from app.adapters.fake import FakeAdapter
    from app.adapters.flipkart.adapter import FlipkartAdapter

    assert AmazonAdapter.one_by_one is True
    assert FlipkartAdapter.one_by_one is False and FakeAdapter.one_by_one is False
    with pytest.raises(NotImplementedError):
        await FlipkartAdapter.send_family(object(), amazon_family(), {}, Steps())  # type: ignore[arg-type]
