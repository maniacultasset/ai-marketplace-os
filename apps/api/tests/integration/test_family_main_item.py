"""A family of which the marketplace refuses only the main item [DB]: the error is told at once, the
listing says so after an hour of reads, and nothing changes while a size is on sale."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .test_family_stop_points import Line, _new, line
from .test_family_third_send import _press, _step
from .test_first_refusals import _committed_rows
from .test_status_sync_job import _hours_to_next_read
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "line"]

ERROR = {"code": "90220", "message": "Refused.", "severity": "ERROR"}


@pytest.mark.parametrize("named", [False, True], ids=["as a whole", "on one field"])
async def test_a_refused_main_item_is_told_at_the_fourth_read(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, named: bool
) -> None:
    one = await _new(amz)
    await _press(api, amz, one.made)
    (key,) = [k for k in amz.state.spapi_items if k[1] == one.parent]
    names = {"attributeNames": ["item_name"]} if named else {}
    amz.state.spapi_items[key]["issues"] = [{**ERROR, **names}]
    for sku in one.sizes:
        amz.state.spapi_get[sku] = "no_asin"
    for read in range(4):
        listing = amz.pub.listing(one.made.listing_id)
        assert (listing["status"], listing["sync_poll_count"]) == ("published", read)
        await _sync(amz.pub, one.made.listing_id)
        errors = amz.pub.rows(
            "SELECT count(*) FROM listing_issues WHERE listing_id = %s AND severity = 'error' "
            "AND status = 'open' AND source = 'amazon_adapter'",
            [one.made.listing_id],
        )
        assert errors == [(1,)]  # told from the first read on
    listing = amz.pub.listing(one.made.listing_id)
    assert (listing["status"], listing["status_reason"]) == ("failed", "marketplace_rejected")
    assert amz.pub.submissions(one.made.listing_id)[-1]["outcome"] == "rejected"
    # as for a family whose sizes are refused: the open error says what is wrong
    assert await _step(api, amz, one.made) == ("idle", "none", "")
    jobs = amz.pub.rows(
        "SELECT kind, status FROM job_runs WHERE listing_id = %s AND status IN ('queued', "
        "'running')",
        [one.made.listing_id],
    )
    assert jobs == [] and line.count() == one.once() and line.count("PATCH") == {}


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
) -> Any:
    """The error of the main item comes with the very read that ends the wait for its sizes."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    one = await _new(amz)
    await _press(api, amz, one.made)
    for sku in one.sizes:
        amz.state.spapi_get[sku] = "no_asin"
    for _ in range(3):
        await _sync(amz.pub, one.made.listing_id)
    (key,) = [k for k in amz.state.spapi_items if k[1] == one.parent]
    amz.state.spapi_items[key]["issues"] = [{**ERROR, **error}]
    await _sync(amz.pub, one.made.listing_id)
    listing = amz.pub.listing(one.made.listing_id)
    assert (listing["status"], listing["status_reason"]) == ("failed", "marketplace_rejected")
    return one


async def test_an_error_that_comes_late_still_reaches_a_person(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = await _refused_late(api, amz, monkeypatch, {"code": "NEW-ONE"})
    tasks = amz.pub.rows(
        "SELECT t.kind, t.status FROM listing_issues i JOIN human_tasks t ON t.id = "
        "i.human_task_id WHERE i.listing_id = %s AND i.status = 'open'",
        [one.made.listing_id],
    )
    assert tasks == [("marketplace_error_review", "open")]


async def test_a_value_kuinn_can_correct_starts_no_send_by_itself(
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
