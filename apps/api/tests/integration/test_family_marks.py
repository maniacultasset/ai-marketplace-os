"""One mark per item of a send [DB]: the line a run saves before it writes an item. The database
gives it once, whoever asks: a second worker, or the job of a person who presses Publish. It is
Kuinn's own note, so no answer of the API shows it."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import text

from . import factories as f
from .conftest import LOCAL_HOSTS
from .failure_support import RETRYABLE_CODE, AmzWorld, amz
from .publish_support import approved, retry
from .review_support import Made
from .test_first_send_existing_sku import Wire, _outcomes, _run, _start, wire
from .test_publish_identifiers import _family

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["amz", "wire"]


async def _open_send(api: httpx.AsyncClient, amz: AmzWorld, wire: Wire) -> tuple[Made, str]:
    """A family whose first send had no answer: its row is open."""
    parent, _kids = _family(amz.pub)
    made = await approved(amz.pub, sku=parent)
    wire.fault = lambda r: httpx.ReadTimeout("no answer") if r.method == "PUT" else None
    job_id = await _start(api, amz, made)
    assert await _run(job_id) == "retry"
    assert _outcomes(amz, made) == [(1, "create", "pending", None)]
    return made, job_id


def _uow(amz: AmzWorld) -> Any:
    from app.repositories.uow import tenant_uow

    return tenant_uow(amz.world.tenant("acme"))


async def _mark(uow: Any, send: uuid.UUID, item: uuid.UUID) -> bool:
    return await uow.field_results.add_mark(await uow.submissions.get(send), item)  # type: ignore[no-any-return]


def _marks(amz: AmzWorld, item: uuid.UUID) -> int:
    return amz.pub.scalar(  # type: ignore[no-any-return]
        "SELECT count(*) FROM publish_field_results WHERE listing_item_id = %s "
        "AND field = 'request'",
        [item],
    )


def _last_item(amz: AmzWorld, made: Made) -> uuid.UUID:
    """An item no run has come to yet."""
    return amz.pub.scalar(  # type: ignore[no-any-return]
        "SELECT id FROM listing_items WHERE listing_id = %s ORDER BY seller_sku DESC LIMIT 1",
        [made.listing_id],
    )


@pytest.mark.parametrize("first", ["commits", "rolls back"])
async def test_a_second_worker_waits_and_gets_no_second_mark(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire, first: str
) -> None:
    made, _job = await _open_send(api, amz, wire)
    send = amz.pub.submissions(made.listing_id)[0]["id"]
    item = _last_item(amz, made)
    in_hand, let_go = asyncio.Event(), asyncio.Event()

    async def one() -> bool:
        async with _uow(amz) as uow:
            role = (await uow.session.execute(text("SELECT current_user"))).scalar_one()
            assert role == "app_rw"
            got = await _mark(uow, send, item)
            in_hand.set()
            await let_go.wait()
            if first == "rolls back":
                raise RuntimeError("the worker ends before its commit")
            return got

    async def other() -> bool:
        async with _uow(amz) as uow:
            return await _mark(uow, send, item)

    a = asyncio.create_task(one())
    await asyncio.wait_for(in_hand.wait(), 20)
    b = asyncio.create_task(other())
    await asyncio.sleep(0.5)
    assert not b.done()  # the database makes it wait for the first one's answer
    let_go.set()
    got_a, got_b = await asyncio.gather(a, b, return_exceptions=True)
    if first == "commits":
        assert (got_a, got_b) == (True, False)
    else:
        assert isinstance(got_a, RuntimeError) and got_b is True
    assert _marks(amz, item) == 1


async def test_a_person_who_presses_publish_gets_no_second_mark(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire
) -> None:
    """The job of the press works on the same open send, so its mark has the same key as the one
    of the worker before it."""
    made, job_id = await _open_send(api, amz, wire)
    while await _run(job_id) == "retry":
        pass
    pressed = await _start(api, amz, made)
    assert pressed != job_id
    (row,) = amz.pub.submissions(made.listing_id)
    assert row["outcome"] == "pending"
    item = _last_item(amz, made)

    async def ask() -> bool:
        async with _uow(amz) as uow:
            return await _mark(uow, row["id"], item)

    assert sorted(await asyncio.gather(*(ask() for _ in range(4)))) == [False] * 3 + [True]
    assert _marks(amz, item) == 1


# ---- no API answer shows a mark ----


def _fields(body: Any) -> Iterator[str]:
    """Every value under a key that names fields, at any depth."""
    if isinstance(body, dict):
        for key, value in body.items():
            if key in ("field", "fields", "field_path", "field_paths", "paths", "refused"):
                found = value if isinstance(value, list) else [value]
                yield from (one for one in found if isinstance(one, str))
            yield from _fields(value)
    elif isinstance(body, list):
        for one in body:
            yield from _fields(one)


async def _read_all(amz: AmzWorld, made: Made) -> None:
    """Kuinn's newest read of the listing shows every item as the first send had it."""
    from app.adapters.storage import get_storage, submissions_bucket

    key = amz.pub.submissions(made.listing_id)[0]["payload_storage_key"]
    body = json.loads(await get_storage().get(submissions_bucket(), key))
    amz.pub.conn.execute(
        "UPDATE listings SET marketplace_state = 'live', live_version_id = approved_version_id, "
        "live_confirmed_at = now(), last_synced_at = now() WHERE id = %s",
        [made.listing_id],
    )
    at = datetime.now(UTC) + timedelta(minutes=1)
    for sku, item in body["sent"]["items"].items():
        f.listing_snapshot(
            amz.pub.conn,
            amz.world.tenant("acme"),
            amz.pub.accounts["acme"],
            listing_id=made.listing_id,
            seller_sku=sku,
            product_type="KURTA",
            attributes=item["attributes"],
            created_at=at,
            fetched_at=at,
        )


async def test_no_answer_of_the_api_shows_a_mark(
    api: httpx.AsyncClient, amz: AmzWorld, wire: Wire, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.api.v1.routers.monitoring as routes
    from app.core.config import get_settings
    from app.services.sent_check import refused_fields

    on = {"monitoring_enabled": "on", "listing_health_enabled": "on"}
    settings = get_settings().model_copy(update=on)
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    parent, kids = _family(amz.pub)
    made = await approved(amz.pub, sku=parent)
    amz.state.spapi_issues[sorted(kids)[1]] = [
        {"code": RETRYABLE_CODE, "message": "Slow.", "severity": "ERROR"}
        | {"attributeNames": ["item_name"]}
    ]
    await _run(await _start(api, amz, made))
    count = "SELECT count(*) FROM publish_field_results WHERE listing_id = %s AND field = 'request'"
    assert amz.pub.scalar(count, [made.listing_id]) == 1 + len(kids)
    assert amz.pub.listing(made.listing_id)["status_reason"] == "publish_partial"

    headers = amz.world.headers("owner@acme.test")
    urls = [
        f"/api/v1/listings/{made.listing_id}",
        f"/api/v1/listings/{made.listing_id}/submissions",
        f"/api/v1/listings/{made.listing_id}/resolution",
        f"/api/v1/monitoring/listings/{made.listing_id}/sent",
    ]

    async def look() -> dict[str, set[str]]:
        seen = {}
        for url in urls:
            got = await api.get(url, headers=headers)
            assert got.status_code == 200, (url, got.text)
            seen[url] = set(_fields(got.json()))
        return seen

    async with _uow(amz) as uow:
        sends = (await uow.submissions.sends_of([made.listing_id]))[made.listing_id]
        refused = await refused_fields(uow, sends)
    told = {one for fields in refused.values() for one in fields}
    assert "content.title" in told and "request" not in told
    seen = await look()
    assert "content.title" in seen[urls[1]]
    assert not [url for url, fields in seen.items() if "request" in fields]

    # "retry the refused fields" takes the refused field, and nothing of the marks
    again = await retry(api, amz.pub, made)
    assert again.status_code == 202, again.text
    amz.state.spapi_issues.clear()
    await _run(again.json()["job_id"])
    assert amz.pub.submissions(made.listing_id)[-1]["field_paths"] == ["content.title"]

    # both sends beside a read of every item: the comparison is there, with no mark in it
    await _read_all(amz, made)
    seen = await look()
    assert not [url for url, fields in seen.items() if "request" in fields]
    sent = (await api.get(urls[3], headers=headers)).json()
    assert sent["state"] == "compared" and len(sent["items"]) == len(kids)
    assert "content.title" in seen[urls[3]]
