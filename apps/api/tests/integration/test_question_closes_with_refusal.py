"""The question behind a refusal closes with it [DB]: once every issue a question stands behind is
closed, in every listing, the Inbox no longer asks it. While one of them is open it stays."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_and_run, publish_one, run_job
from .review_support import OWNER, Made
from .test_corrected_fact_resend import (
    EAN,
    OFFER,
    _accept,
    _approve,
    _correct,
    _refuse,
    _refused,
    _send,
)
from .test_first_refusals import OWN_WORDS, _committed_rows, _sku
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]


async def _asked(api: httpx.AsyncClient, amz: AmzWorld) -> list[str]:
    """The questions the Inbox lists."""
    read = await api.get("/api/v1/tasks", headers=amz.world.headers(OWNER))
    assert read.status_code == 200, read.text
    return [t["id"] for t in read.json()["data"]]


def _question(amz: AmzWorld, made: Made) -> tuple[Any, ...]:
    """The one question behind the listing's open refusals: its id, kind and target."""
    (row,) = amz.pub.rows(
        "SELECT DISTINCT t.id, t.kind, t.target_path FROM listing_issues i "
        "JOIN human_tasks t ON t.id = i.human_task_id "
        "WHERE i.listing_id = %s AND i.status = 'open'",
        [made.listing_id],
    )
    return row


def _closed(amz: AmzWorld, task_id: Any) -> tuple[Any, ...]:
    ((status, why),) = amz.pub.rows(
        "SELECT status, cancelled_reason FROM human_tasks WHERE id = %s", [task_id]
    )
    return status, why


@pytest.mark.parametrize(
    ("code", "names", "status", "patch"),
    [
        ("90193", OFFER, "failed", {"selling_price": "899.00"}),
        ("4005008", [], "blocked", EAN),
    ],
    ids=["a review", "a step at Amazon"],
)
async def test_an_accepted_correction_closes_the_question(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    names: list[str],
    status: str,
    patch: dict[str, Any],
) -> None:
    made = await _refused(api, amz, monkeypatch, code, names, status)
    task_id = _question(amz, made)[0]
    assert await _asked(api, amz) == [str(task_id)]
    fixed = await _correct(api, amz, made, **patch)
    assert await _asked(api, amz) == [str(task_id)]  # the refusal stands until Amazon answers
    assert (await _approve(api, amz, fixed))["http_status"] == 200
    await _send(api, amz, fixed)
    assert amz.pub.listing(made.listing_id)["status"] == "published"
    assert await _asked(api, amz) == []
    assert _closed(amz, task_id) == ("cancelled", "issues_closed")


async def test_a_read_that_shows_no_error_closes_the_question(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made = await approved(amz.pub)
    await publish_and_run(api, amz.pub, made)
    (key,) = [k for k in amz.state.spapi_items if k[1] == _sku(amz.pub, made)]
    amz.state.spapi_items[key]["issues"] = [
        {
            "code": "18299",
            "message": OWN_WORDS,
            "severity": "ERROR",
            "attributeNames": ["item_name"],
        }
    ]
    await _sync(amz.pub, made.listing_id)
    task_id = _question(amz, made)[0]
    await _sync(amz.pub, made.listing_id)
    assert await _asked(api, amz) == [str(task_id)]  # Amazon still shows it

    amz.state.spapi_items[key]["issues"] = []
    amz.state.spapi_get[key[1]] = "buyable"
    await _sync(amz.pub, made.listing_id)
    assert await _asked(api, amz) == []
    assert _closed(amz, task_id) == ("cancelled", "issues_closed")


async def _two_refused(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> tuple[list[Made], Any]:
    """Two listings of one account refused for the same reason: one question for both."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    both = [await approved(amz.pub), await approved(amz.pub)]
    for made in both:
        _refuse(amz, made, "90193", OFFER)
        await publish_and_run(api, amz.pub, made)
    asked = {_question(amz, made)[0] for made in both}
    assert len(asked) == 1
    fixed = []
    for made in both:
        one = await _correct(api, amz, made, selling_price="899.00")
        assert (await _approve(api, amz, one))["http_status"] == 200
        fixed.append(one)
    return fixed, asked.pop()


async def test_a_question_of_two_listings_stays_until_both_are_fine(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    (first, second), task_id = await _two_refused(api, amz, monkeypatch)
    _accept(amz, first)
    await _send(api, amz, first)
    assert amz.pub.listing(first.listing_id)["status"] == "published"
    assert await _asked(api, amz) == [str(task_id)]
    _accept(amz, second)
    await _send(api, amz, second)
    assert await _asked(api, amz) == []


@pytest.mark.parametrize("second", ["accepted", "refused"])
async def test_two_workers_at_one_question_leave_no_refusal_without_one(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, second: str
) -> None:
    """Two sends end at the same time, behind one question. Both jobs end, and every refusal that
    is still open has a question the Inbox shows."""
    both, _task_id = await _two_refused(api, amz, monkeypatch)
    _accept(amz, both[0])
    if second == "accepted":
        _accept(amz, both[1])
    jobs = []
    for made in both:
        sent = await publish_one(api, amz.pub, made)
        assert sent["http_status"] == 202, sent
        jobs.append(uuid.UUID(sent["job_id"]))
    await asyncio.wait_for(asyncio.gather(*(run_job(j) for j in jobs)), timeout=60)

    ends = [amz.pub.listing(made.listing_id)["status"] == "published" for made in both]
    assert ends == [True, second == "accepted"]
    behind = amz.pub.rows(
        "SELECT DISTINCT t.status FROM listing_issues i LEFT JOIN human_tasks t ON t.id = i.human_task_id "
        "WHERE i.status = 'open' AND i.severity = 'error'"
    )
    assert behind == ([] if second == "accepted" else [("open",)])
    # a question one worker passed by because the other held it is closed at the next read
    await _sync(amz.pub, both[0].listing_id)
    assert len(await _asked(api, amz)) == (1 if second == "refused" else 0)


async def test_a_question_taken_for_a_new_refusal_is_not_closed_before_it_is_linked(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One worker takes the live question for a new refusal and has not linked it yet; another
    ends a send that closed the old one. It does not wait, and the question stays open."""
    from app.repositories.uow import tenant_uow
    from app.services.issue_questions import close_settled_questions

    made = await _refused(api, amz, monkeypatch, "90193", OFFER)
    task_id, kind, target = _question(amz, made)
    amz.pub.conn.execute(
        "UPDATE listing_issues SET status = 'resolved', resolution = 'regenerated', "
        "resolved_at = now() WHERE listing_id = %s AND status = 'open'",
        [made.listing_id],
    )
    account = amz.pub.listing(made.listing_id)["marketplace_account_id"]
    tenant = amz.world.tenant("acme")
    async with tenant_uow(tenant) as opener:
        found = await opener.human_tasks.open_account_task(
            kind, account, target, "Question?", "Reason.", {"kind": "acknowledge"}
        )
        assert found == task_id
        async with tenant_uow(tenant) as closer:
            await closer.session.execute(text("SET LOCAL lock_timeout = '2s'"))
            assert await close_settled_questions(closer, made.listing_id) == 0
    assert _closed(amz, task_id) == ("open", None)
    async with tenant_uow(tenant) as closer:  # nothing was linked: the next end closes it
        assert await close_settled_questions(closer, made.listing_id) == 1
    assert _closed(amz, task_id) == ("cancelled", "issues_closed")
