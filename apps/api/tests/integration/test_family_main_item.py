"""A family of which the marketplace refuses only the main item [DB]: the error is told at once, the
listing asks for a person after an hour of reads, the reads go on, and nothing changes while a size
is on sale."""

from __future__ import annotations

import uuid
from dataclasses import replace
from typing import Any

import httpx
import pytest

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .imports_support import run_job
from .review_support import OWNER
from .test_corrected_fact_resend import _approve
from .test_family_long_path import _next
from .test_family_stop_points import Family, Line, _new, line
from .test_family_third_send import _press, _step
from .test_first_refusals import _close, _committed_rows
from .test_question_closes_with_refusal import _asked
from .test_status_sync_job import _hours_to_next_read
from .test_status_sync_not_buyable import _sync
from .test_unanswered_send_reads import _later

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "line"]

ERROR = {"code": "90220", "message": "Refused.", "severity": "ERROR"}
START = "Amazon refused the main item of this listing, and no size is on sale now. "
SEND = "edit the text and save it as a new version, and approve and send it. Kuinn keeps looking."
MAIN = f"{START}First open the problem to see what is wrong. Then {SEND}"
MAIN_TASK = f"{START}First do what the open task says. Then {SEND}"
MAIN_QUESTION = f"{START}First answer the open question. Then {SEND}"
MAIN_FIX = f"{START}Kuinn has a fix ready. To send it, {SEND}"


def _refuse_main(amz: AmzWorld, one: Family, error: dict[str, Any]) -> None:
    (key,) = [k for k in amz.state.spapi_items if k[1] == one.parent]
    amz.state.spapi_items[key]["issues"] = [{**ERROR, **error}]


def _sizes_are(amz: AmzWorld, one: Family, mode: str) -> None:
    for sku in one.sizes:
        amz.state.spapi_get[sku] = mode


def _is(amz: AmzWorld, one: Family) -> tuple[Any, ...]:
    row = amz.pub.listing(one.made.listing_id)
    return row["status"], row["status_reason"], row["marketplace_state"]


async def _shown_as(api: httpx.AsyncClient, amz: AmzWorld, one: Family) -> tuple[str, int]:
    url = f"/api/v1/listings/{one.made.listing_id}"
    read = (await api.get(url, headers=amz.world.headers(OWNER))).json()
    return read["display_state"], read["needs_you_count"]


@pytest.mark.parametrize("named", [False, True], ids=["as a whole", "on one field"])
async def test_a_refused_main_item_is_told_at_the_fourth_read(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, named: bool
) -> None:
    one = await _new(amz)
    await _press(api, amz, one.made)
    _refuse_main(amz, one, {"attributeNames": ["item_name"]} if named else {})
    _sizes_are(amz, one, "no_asin")
    for read in range(4):
        assert _is(amz, one) == ("published", None, "processing")
        assert amz.pub.listing(one.made.listing_id)["sync_poll_count"] == read
        await _sync(amz.pub, one.made.listing_id)
        errors = amz.pub.rows(
            "SELECT count(*) FROM listing_issues WHERE listing_id = %s AND severity = 'error' "
            "AND status = 'open' AND source = 'amazon_adapter'",
            [one.made.listing_id],
        )
        assert errors == [(1,)]  # told from the first read on
    assert _is(amz, one) == ("published", None, "inactive")
    assert await _shown_as(api, amz, one) == ("needs_you", 1)
    assert await _step(api, amz, one.made) == ("live", "none", MAIN)
    assert amz.pub.submissions(one.made.listing_id)[-1]["outcome"] == "accepted"
    assert line.count() == one.once() and line.count("PATCH") == {}


@pytest.mark.parametrize("named", [False, True], ids=["as a whole", "on one field"])
async def test_sizes_that_go_on_sale_later_bring_the_listing_back(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, named: bool
) -> None:
    """However long they take: the reads the scheduler starts go on, a day apart at the end."""
    one = await _new(amz)
    await _press(api, amz, one.made)
    _refuse_main(amz, one, {"attributeNames": ["item_name"]} if named else {})
    _sizes_are(amz, one, "no_asin")
    for _ in range(11):
        assert await _later(amz.pub, one.made) == ["listing_status_sync"]
    assert _is(amz, one) == ("published", None, "inactive")
    assert 20 < _hours_to_next_read(amz.pub, one.made.listing_id) <= 25
    _sizes_are(amz, one, "buyable")
    assert await _later(amz.pub, one.made) == ["listing_status_sync"]
    assert _is(amz, one) == ("published", None, "live")
    assert await _step(api, amz, one.made) == ("live", "none", "")
    assert amz.pub.submissions(one.made.listing_id)[-1]["outcome"] == "live"


async def test_a_person_can_look_now_and_the_refusal_stays_told(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    await _press(api, amz, one.made)
    _refuse_main(amz, one, {})
    _sizes_are(amz, one, "no_asin")
    for _ in range(4):
        await _sync(amz.pub, one.made.listing_id)
    look = await api.post(
        f"/api/v1/listings/{one.made.listing_id}/refresh-status",
        headers={**amz.world.headers(OWNER), "Idempotency-Key": str(uuid.uuid4())},
    )
    assert look.status_code == 202, look.text
    assert amz.pub.listing(one.made.listing_id)["sync_poll_count"] == 0  # the reads start again
    await run_job(uuid.UUID(look.json()["job_id"]))
    assert _is(amz, one) == ("published", None, "inactive")
    assert await _step(api, amz, one.made) == ("live", "none", MAIN)


async def test_the_step_it_names_sends_the_family_again(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    await _press(api, amz, one.made)
    _refuse_main(amz, one, {})
    _sizes_are(amz, one, "no_asin")
    for _ in range(4):
        await _sync(amz.pub, one.made.listing_id)
    assert await _step(api, amz, one.made) == ("live", "none", MAIN)
    await _next(api, amz, one)
    line.asked.clear()
    await _press(api, amz, one.made)
    assert line.count("PATCH") == one.once() and line.count() == {}
    assert _is(amz, one) == ("published", None, "processing")


async def test_a_refused_main_item_changes_nothing_while_a_size_is_on_sale(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line
) -> None:
    one = await _new(amz)
    await _press(api, amz, one.made)
    amz.state.spapi_get[one.parent] = "rejected"
    amz.state.spapi_get[one.sizes[0]] = "buyable"
    for sku in one.sizes[1:]:
        amz.state.spapi_get[sku] = "no_asin"
    for _ in range(6):
        await _sync(amz.pub, one.made.listing_id)
    listing = amz.pub.listing(one.made.listing_id)
    assert (listing["status"], listing["marketplace_state"]) == ("published", "partially_live")
    assert _hours_to_next_read(amz.pub, one.made.listing_id) > 20  # the daily read


async def _refused_late(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, error: dict[str, Any]
) -> Family:
    """The error of the main item comes with the very read that ends the wait for its sizes."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    one = await _new(amz)
    await _press(api, amz, one.made)
    _sizes_are(amz, one, "no_asin")
    for _ in range(3):
        await _sync(amz.pub, one.made.listing_id)
    _refuse_main(amz, one, error)
    await _sync(amz.pub, one.made.listing_id)
    assert _is(amz, one) == ("published", None, "inactive")
    return one


def _tasks(amz: AmzWorld, one: Family) -> list[tuple[Any, ...]]:
    return amz.pub.rows(
        "SELECT t.kind, t.status FROM listing_issues i JOIN human_tasks t ON t.id = "
        "i.human_task_id WHERE i.listing_id = %s AND i.status = 'open'",
        [one.made.listing_id],
    )


async def test_an_error_that_comes_late_still_reaches_a_person(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = await _refused_late(api, amz, monkeypatch, {"code": "NEW-ONE"})
    assert _tasks(amz, one) == [("marketplace_error_review", "open")]
    # the step works while the task is still open
    assert await _step(api, amz, one.made) == ("live", "none", MAIN)
    await _next(api, amz, one)
    line.asked.clear()
    await _press(api, amz, one.made)
    assert line.count("PATCH") == one.once() and line.count() == {}


async def test_an_approval_the_marketplace_asks_for_opens_its_task_and_the_reads_go_on(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = await _refused_late(api, amz, monkeypatch, {"code": "18299"})
    assert _tasks(amz, one) == [("permission_decision", "open")]
    assert await _step(api, amz, one.made) == ("live", "none", MAIN_TASK)
    _sizes_are(amz, one, "buyable")
    assert await _later(amz.pub, one.made) == ["listing_status_sync"]
    assert _is(amz, one) == ("published", None, "live")


async def test_after_its_task_the_step_sends_the_family_again(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = await _refused_late(api, amz, monkeypatch, {"code": "18299"})
    assert await _step(api, amz, one.made) == ("live", "none", MAIN_TASK)
    (task,) = await _asked(api, amz)
    await _close(api, amz, task)
    assert await _step(api, amz, one.made) == ("live", "none", MAIN)
    await _next(api, amz, one)
    line.asked.clear()
    await _press(api, amz, one.made)
    assert line.count("PATCH") == one.once() and line.count() == {}


async def test_a_question_about_the_main_item_goes_out_with_its_answer(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The answer makes the new version, so the page goes on with that one."""
    one = await _refused_late(
        api, amz, monkeypatch, {"code": "90220", "attributeNames": ["department"]}
    )
    assert _tasks(amz, one) == [("missing_fact", "open")]
    assert await _step(api, amz, one.made) == ("live", "none", MAIN_QUESTION)
    (task,) = await _asked(api, amz)
    got = await api.post(
        f"/api/v1/tasks/{task}/answer",
        headers={**amz.world.headers(OWNER), "Idempotency-Key": str(uuid.uuid4())},
        json={"value": "men"},
    )
    assert got.status_code == 200, got.text
    row = amz.pub.listing(one.made.listing_id)
    assert row["status"] == "validated" and row["current_version_id"] != one.made.version_id
    one.made = replace(one.made, version_id=row["current_version_id"])
    assert (await _approve(api, amz, one.made))["http_status"] == 200
    line.asked.clear()
    await _press(api, amz, one.made)
    assert line.count("PATCH") == one.once() and line.count() == {}


async def test_a_value_kuinn_can_correct_goes_out_with_the_version_a_person_sends(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The correction is kept for the next send, and a person starts that one."""
    from app.services.resolution import run

    async def enums(uow: Any, source: Any, module: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        return {"department": ("WOMEN",)}, {}

    monkeypatch.setattr(run, "_enums", enums)
    one = await _refused_late(
        api, amz, monkeypatch, {"code": "90244", "attributeNames": ["department"]}
    )
    repairs = amz.pub.rows(
        "SELECT rule, attribute FROM listing_repairs WHERE listing_id = %s", [one.made.listing_id]
    )
    assert repairs == [("enum_fold", "department")]
    sends = amz.pub.rows(
        "SELECT status FROM job_runs WHERE listing_id = %s AND kind = 'listing_publish'",
        [one.made.listing_id],
    )
    assert sends == [("succeeded",)] and line.count() == one.once()
    assert await _step(api, amz, one.made) == ("live", "none", MAIN_FIX)
    await _next(api, amz, one)
    line.bodies.clear()
    await _press(api, amz, one.made)
    (body,) = line.bodies[one.parent]
    (sent,) = [p["value"] for p in body["patches"] if p["path"] == "/attributes/department"]
    assert [v["value"] for v in sent] == ["WOMEN"]
