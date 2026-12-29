"""The first refusals of a new seller, through the real Amazon adapter against the fake SP-API and
the committed error map: the task says what this code needs, nothing is sent again by itself, and
once a person has closed the task the same listing can be sent again, once."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from mkos_schemas.codes import ErrorCode

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .preview_support import prev
from .publish_support import PubWorld, approved, publish_and_run, publish_one, run_job
from .review_support import OPERATOR, Made
from .test_publish_identifiers import _new_version, _set_barcode
from .test_resolution_lanes import _error, _previewed, _tasks
from .test_status_sync_not_buyable import _sync

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "prev"]

OWN_WORDS = "Amazon's own words about this item."


def _committed_rows() -> tuple[Any, ...]:
    from app.adapters.error_map import ErrorMapRow
    from app.cli import ERROR_MAP_AMAZON_PATH
    from app.db.platform_loads import load_error_map_file

    names = (
        "match_on", "raw_value", "version", "error_code", "error_class", "retry_class",
        "severity", "auto_fixable", "fix_action", "field_hint", "plain_text", "seller_action",
        "enabled",
    )  # fmt: skip
    return tuple(
        ErrorMapRow(marketplace=r.marketplace.value, **{n: getattr(r, n) for n in names})
        for r in load_error_map_file(ERROR_MAP_AMAZON_PATH)
    )


async def _refused(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, code: str
) -> Made:
    """One approved listing whose first send Amazon refuses whole with `code`; Amazon accepts
    every later send."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made = await approved(amz.pub)
    _refuse_next(amz, made, code)
    await publish_and_run(api, amz.pub, made)
    amz.state.spapi_invalid.clear()
    return made


def _refuse_next(amz: AmzWorld, made: Made, code: str) -> None:
    sku = _sku(amz.pub, made)
    amz.state.spapi_issues[sku] = [
        {"code": code, "message": OWN_WORDS, "severity": "ERROR", "attributeNames": []}
    ]
    amz.state.spapi_invalid.add(sku)


async def _close(api: httpx.AsyncClient, amz: AmzWorld, task_id: Any) -> None:
    closed = await api.post(
        f"/api/v1/tasks/{task_id}/close",
        headers=amz.world.headers("owner@acme.test"),
        json={"resolution": "done"},
    )
    assert closed.status_code == 200, closed.text


def _sku(pw: PubWorld, made: Made) -> str:
    sku = pw.scalar(
        "SELECT p.sku FROM listings l JOIN products p ON p.id = l.product_id WHERE l.id = %s",
        [made.listing_id],
    )
    return str(sku)


def _task(pw: PubWorld, made: Made) -> tuple[Any, ...]:
    (row,) = pw.rows(
        "SELECT t.id, t.kind, t.target_path, t.question || ' ' || t.reason "
        "FROM listing_issues i JOIN human_tasks t ON t.id = i.human_task_id "
        "WHERE i.listing_id = %s AND i.status = 'open'",
        [made.listing_id],
    )
    return row


async def _run_queued(pw: PubWorld, made: Made) -> None:
    for (job_id,) in pw.rows(
        "SELECT id FROM job_runs WHERE listing_id = %s AND status = 'queued'", [made.listing_id]
    ):
        await run_job(job_id)


@pytest.mark.parametrize(
    ("code", "says"),
    [
        ("4005007", "GS1 certificate"),
        ("4005008", "GS1 certificate"),
        ("8571", "Sunday"),
        ("18299", "this item"),
    ],
)
async def test_the_task_says_what_this_code_needs_and_the_listing_can_go_again(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    says: str,
) -> None:
    made = await _refused(api, amz, monkeypatch, code)
    row = amz.pub.listing(made.listing_id)
    assert (row["status"], row["status_reason"]) == ("blocked", "marketplace_action_required")
    task_id, kind, target, words = _task(amz.pub, made)
    assert (kind, target.rsplit(".", 1)[1]) == ("permission_decision", code)
    assert says in words and "category" not in words
    owner = amz.world.headers("owner@acme.test")
    read = (await api.get(f"/api/v1/listings/{made.listing_id}/resolution", headers=owner)).json()
    assert read["state"] == "needs_marketplace"
    assert "category" not in read["next_step"]["text"]

    # nothing goes out by itself, and Send is refused while the task is open
    await _run_queued(amz.pub, made)
    assert amz.writes() == 1
    assert (await publish_one(api, amz.pub, made))["http_status"] == 409

    await _close(api, amz, task_id)
    await _run_queued(amz.pub, made)
    assert amz.writes() == 1  # closing the task sends nothing
    again = await publish_one(api, amz.pub, made)
    assert again["http_status"] == 202, again
    await run_job(uuid.UUID(again["job_id"]))
    assert amz.writes() == 2
    assert amz.pub.listing(made.listing_id)["status"] == "published"


async def test_a_step_at_amazon_on_a_field_is_told_and_the_listing_is_read_on(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later read shows it: the task names the step at Amazon, nothing is sent, and the listing
    is for sale again by itself once Amazon has said yes."""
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
    await _run_queued(amz.pub, made)
    _id, kind, target, words = _task(amz.pub, made)
    assert (kind, target.rsplit(".", 1)[1]) == ("permission_decision", "18299")
    assert "Seller Central" in words
    row = amz.pub.listing(made.listing_id)
    assert row["status"] == "published" and row["next_sync_at"] is not None

    amz.state.spapi_items[key]["issues"] = []
    amz.state.spapi_get[key[1]] = "buyable"
    await _sync(amz.pub, made.listing_id)
    row = amz.pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"]) == ("published", "live")
    assert amz.writes() == 1


@pytest.mark.parametrize("code", ["8571", "4005007", "4005011", "99320"])
async def test_a_second_refusal_asks_again_and_never_leaves_the_seller_stuck(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    """The task was closed too early (before Sunday, or the proof was not accepted): the second
    refusal opens a new task, and closing that one lets the listing go again."""
    made = await _refused(api, amz, monkeypatch, code)
    first = _task(amz.pub, made)[0]
    await _close(api, amz, first)
    _refuse_next(amz, made, code)
    again = await publish_one(api, amz.pub, made)
    await run_job(uuid.UUID(again["job_id"]))
    amz.state.spapi_invalid.clear()
    assert amz.writes() == 2

    second = _task(amz.pub, made)[0]
    assert second != first
    assert amz.pub.scalar("SELECT status FROM human_tasks WHERE id = %s", [second]) == "open"
    assert (await publish_one(api, amz.pub, made))["http_status"] == 409
    await _close(api, amz, second)
    last = await publish_one(api, amz.pub, made)
    assert last["http_status"] == 202, last
    await run_job(uuid.UUID(last["job_id"]))
    assert amz.writes() == 3
    assert amz.pub.listing(made.listing_id)["status"] == "published"


async def test_a_corrected_barcode_goes_out_without_closing_the_task(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = await _refused(api, amz, monkeypatch, "4005008")
    product = amz.pub.listing(made.listing_id)["product_id"]
    _set_barcode(amz.pub, product, "8901234567890")
    fixed = await _new_version(amz.pub, made)
    sent = await publish_one(api, amz.pub, fixed)
    assert sent["http_status"] == 202, sent
    await run_job(uuid.UUID(sent["job_id"]))
    assert amz.writes() == 2
    assert amz.pub.listing(made.listing_id)["status"] == "published"


@pytest.mark.parametrize("code", ["4005007", "4005008"])
async def test_a_barcode_refused_by_the_check_before_approval_gets_the_same_words(
    prev: PubWorld, code: str
) -> None:
    made = await _previewed(
        prev, [_error("listing", ErrorCode.ACCOUNT_PERMISSION_DENIED, code, OWN_WORDS)]
    )
    (task,) = _tasks(prev, made.listing_id)
    assert task["kind"] == "permission_decision"
    assert task["target_path"].endswith(f".{code}")
    assert "barcode" in task["question"] and "category" not in task["question"]


async def test_an_undocumented_code_asks_a_person_and_never_for_category_approval(
    prev: PubWorld,
) -> None:
    made = await _previewed(
        prev, [_error("listing", ErrorCode.MARKETPLACE_UNKNOWN_ERROR, "8541", OWN_WORDS)]
    )
    (task,) = _tasks(prev, made.listing_id)
    assert (task["kind"], task["target_path"]) == (
        "marketplace_error_review",
        "account.error_review",
    )


@pytest.mark.parametrize("code", ["4005011", "4005039"])
async def test_a_catalogue_conflict_on_the_barcode_field_goes_to_a_person(
    prev: PubWorld, code: str
) -> None:
    made = await _previewed(
        prev, [_error("facts.identifier", ErrorCode.IDENTIFIER_DUPLICATE, code, OWN_WORDS)]
    )
    (task,) = _tasks(prev, made.listing_id)
    assert (task["kind"], task["target_path"]) == (
        "marketplace_error_review",
        "account.review.catalog_record",
    )
    assert "barcode" not in task["question"]
    read = await _resolution(prev, made)
    assert read["next_step"]["kind"] != "edit_identifier"


async def _resolution(pw: PubWorld, made: Made) -> dict[str, Any]:
    from app.services.resolution.read import resolution_for

    return await resolution_for(pw.world.principal(OPERATOR), made.listing_id)
