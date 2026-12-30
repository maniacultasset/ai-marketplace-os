"""Amazon refuses an item, or a part of it, and names no field. A person's Send again carries the
approved item again, once; nothing goes out by itself, and nothing without the approval."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest

from . import failure_support
from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .publish_support import approved, publish_and_run, publish_one, retry, run_job
from .review_support import Made
from .test_first_refusals import OWN_WORDS, _committed_rows, _run_queued, _sku
from .test_publish_identifiers import _family

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz"]


def _loose(amz: AmzWorld, sku: str, code: str = "77777") -> None:
    amz.state.spapi_issues[sku] = [
        {"code": code, "message": OWN_WORDS, "severity": "ERROR", "attributeNames": []}
    ]


def _bodies(amz: AmzWorld, method: str) -> list[tuple[str, dict[str, Any]]]:
    return [
        (c["path"].rsplit("/", 1)[1], json.loads(c["body"]))
        for c in amz.state.calls
        if c["method"] == method
    ]


async def _close_tasks(api: httpx.AsyncClient, amz: AmzWorld, made: Made) -> None:
    """A person closes what Kuinn asked about the refusal."""
    for (task_id,) in amz.pub.rows(
        "SELECT DISTINCT t.id FROM listing_issues i JOIN human_tasks t ON t.id = i.human_task_id "
        "WHERE i.listing_id = %s AND t.status = 'open'",
        [made.listing_id],
    ):
        closed = await api.post(
            f"/api/v1/tasks/{task_id}/close",
            headers=amz.world.headers("owner@acme.test"),
            json={"resolution": "done"},
        )
        assert closed.status_code == 200, closed.text


async def _again(
    api: httpx.AsyncClient, amz: AmzWorld, made: Made, button: str
) -> tuple[int, dict[str, Any]]:
    if button == "retry":
        response = await retry(api, amz.pub, made)
        assert response.status_code == 202, response.text
        job_id = response.json()["job_id"]
    else:
        sent = await publish_one(api, amz.pub, made)
        assert sent["http_status"] == 202, sent
        job_id = sent["job_id"]
    before = amz.writes()
    await run_job(uuid.UUID(job_id))
    return amz.writes() - before, amz.pub.job(job_id)


@pytest.mark.parametrize(
    ("button", "code", "status"), [("send", "77777", "blocked"), ("retry", "8560", "failed")]
)
async def test_an_item_taken_with_an_error_on_no_field_goes_again_whole(
    api: httpx.AsyncClient,
    amz: AmzWorld,
    monkeypatch: pytest.MonkeyPatch,
    button: str,
    code: str,
    status: str,
) -> None:
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    _loose(amz, sku, code)
    await publish_and_run(api, amz.pub, made)
    assert amz.pub.listing(made.listing_id)["status"] == status
    await _run_queued(amz.pub, made)
    assert amz.writes() == 1  # nothing by itself

    await _close_tasks(api, amz, made)
    await _run_queued(amz.pub, made)
    assert amz.writes() == 1
    writes, job = await _again(api, amz, made, button)
    assert (writes, job["status"]) == (1, "succeeded")
    ((name, body),) = _bodies(amz, "PATCH")
    ((_, first),) = _bodies(amz, "PUT")
    sent = {p["path"].removeprefix("/attributes/"): p["value"] for p in body["patches"]}
    assert name == sku and {"item_name", "bullet_point", "purchasable_offer"} <= set(sent)
    assert all(first["attributes"][k] == v for k, v in sent.items())  # the approved values
    assert amz.pub.listing(made.listing_id)["status"] == "published"
    assert (await publish_one(api, amz.pub, made))["http_status"] == 409
    assert amz.writes() == 2


@pytest.mark.parametrize("made_it", [True, False], ids=["the size is there", "never made"])
async def test_one_size_refused_on_no_field_goes_again_alone(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch, made_it: bool
) -> None:
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    sku, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=sku)
    refused = sorted(kids)[1]
    _loose(amz, refused)
    if not made_it:
        amz.state.spapi_invalid.add(refused)
    await publish_and_run(api, amz.pub, made)
    amz.state.spapi_invalid.discard(refused)
    assert amz.pub.listing(made.listing_id)["status"] == "blocked"
    await _close_tasks(api, amz, made)
    puts = len(_bodies(amz, "PUT"))
    writes, job = await _again(api, amz, made, "send")
    row = amz.pub.listing(made.listing_id)
    assert (writes, job["status"], row["status"]) == (1, "succeeded", "published")
    changed = [name for name, _ in _bodies(amz, "PATCH")]
    added = [name for name, _ in _bodies(amz, "PUT")[puts:]]
    # one the marketplace has gets a change; one it never made goes as a new item
    assert (changed, added) == (([refused], []) if made_it else ([], [refused]))


async def test_a_size_that_was_added_is_not_sent_again_for_its_old_refusal(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two sizes are refused on no field, then one of them again: only that one goes once more."""
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    sku, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=sku)
    first, second = sorted(kids)[1:3]
    for one in (first, second):
        _loose(amz, one)
        amz.state.spapi_invalid.add(one)
    await publish_and_run(api, amz.pub, made)
    for still in (second, None):
        amz.state.spapi_invalid.clear()
        amz.state.spapi_issues.clear()
        if still is not None:
            _loose(amz, still)
            amz.state.spapi_invalid.add(still)
        await _close_tasks(api, amz, made)
        before = amz.writes()
        await _again(api, amz, made, "send")
        writes = [c for c in amz.state.calls if c["method"] in ("PUT", "PATCH")][before:]
        sent = [(c["method"], c["path"].rsplit("/", 1)[1]) for c in writes]
        assert sent == [("PUT", one) for one in ((first, second) if still else (second,))]
    assert amz.pub.listing(made.listing_id)["status"] == "published"


async def test_an_item_never_taken_goes_again_as_a_new_item(
    api: httpx.AsyncClient, amz: AmzWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(failure_support, "ERROR_MAP", _committed_rows())
    made = await approved(amz.pub)
    sku = _sku(amz.pub, made)
    _loose(amz, sku, "8560")
    amz.state.spapi_invalid.add(sku)
    await publish_and_run(api, amz.pub, made)
    amz.state.spapi_invalid.discard(sku)
    await _close_tasks(api, amz, made)
    writes, job = await _again(api, amz, made, "retry")
    assert (writes, job["status"]) == (1, "succeeded")
    assert len(_bodies(amz, "PUT")) == 2 and not _bodies(amz, "PATCH")
    assert amz.pub.listing(made.listing_id)["status"] == "published"
