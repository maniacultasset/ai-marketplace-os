"""V2 week 2 T60, T61: what was sent beside the newest stored read, over a real publish of the
fake marketplace and the stored file of the send."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from app.core.config import get_settings

from . import factories as f
from .auth_support import PREFIX
from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, approved, pub, publish_and_run, retry, run_job
from .review_support import OPERATOR
from .test_publish_flow import RL
from .test_status_sync_not_buyable import _sku, _sync

__all__ = ["pub"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    import app.api.v1.routers.monitoring as routes

    settings = get_settings().model_copy(
        update={"monitoring_enabled": "on", "listing_health_enabled": "on"}
    )
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    yield


async def _view(api: httpx.AsyncClient, pub: PubWorld, listing: uuid.UUID) -> dict[str, Any]:
    got = await api.get(
        f"{PREFIX}/monitoring/listings/{listing}/sent", headers=pub.world.headers(OPERATOR)
    )
    assert got.status_code == 200, got.text
    body: dict[str, Any] = got.json()
    return body


async def _record(pub: PubWorld, listing: uuid.UUID) -> dict[str, Any]:
    """What the newest send of the listing recorded of its one item."""
    from app.adapters.storage import get_storage, submissions_bucket

    key = pub.submissions(listing)[-1]["payload_storage_key"]
    body = json.loads(await get_storage().get(submissions_bucket(), key))
    (item,) = body["sent"]["items"].values()
    found: dict[str, Any] = item
    return found


def _read(pub: PubWorld, listing: uuid.UUID, attributes: dict[str, Any], **kw: Any) -> None:
    at = datetime.now(UTC) + timedelta(minutes=1)
    f.listing_snapshot(
        pub.conn,
        pub.world.tenant("acme"),
        pub.accounts["acme"],
        listing_id=listing,
        seller_sku=_sku(pub, listing),
        product_type="KURTA",
        attributes=attributes,
        **{"created_at": at, "fetched_at": at, **kw},
    )


def _results(view: dict[str, Any]) -> dict[str, str]:
    assert view["state"] == "compared", view
    (item,) = view["items"]
    return {one["field"]: one["result"] for one in item["fields"]}


@pytest.mark.endpoint("monitoring_listing_sent", case="success")
async def test_the_fabric_amazon_dropped_after_the_send(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await approved(pub)
    listing = made.listing_id
    before = await _view(api, pub, listing)
    assert (before["state"], before["items"], before["alert_after"]) == ("not_sent", [], None)

    await publish_and_run(api, pub, made)
    waiting = await _view(api, pub, listing)
    assert (waiting["state"], waiting["items"]) == ("waiting", [])
    sent_at = datetime.fromisoformat(waiting["sent_at"])
    assert datetime.fromisoformat(waiting["alert_after"]) - sent_at == timedelta(hours=72)

    await _sync(pub, listing)
    sent = await _record(pub, listing)
    assert {"item_name", "material"} <= set(sent["attributes"])
    echo = dict(sent["attributes"])
    _read(pub, listing, echo)
    same = _results(await _view(api, pub, listing))
    assert {same[k] for k in ("content.title", "content.bullets", "attributes.material")} == {
        "same"
    }
    for name in ("material", "fabric_type"):
        echo.pop(name, None)
    later = datetime.now(UTC) + timedelta(minutes=2)
    _read(pub, listing, echo, created_at=later, fetched_at=later)
    view = await _view(api, pub, listing)
    assert _results(view)["attributes.material"] == "missing_on_amazon"
    assert _results(view)["content.title"] == "same"
    (fabric,) = [x for x in view["items"][0]["fields"] if x["field"] == "attributes.material"]
    assert fabric["sent"]["state"] == "known" and fabric["sent"]["texts"]
    assert fabric["amazon"]["state"] == "none"
    assert view["unsent_edits"] is False


async def test_a_partly_taken_send_waits_for_the_corrected_one(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await approved(pub)
    pub.fake.set_fail_fields({"content.title": RL})
    await publish_and_run(api, pub, made)
    assert (await _view(api, pub, made.listing_id))["state"] == "last_send_unfinished"
    full = await _record(pub, made.listing_id)
    pub.fake.set_fail_fields({})
    again = await retry(api, pub, made)
    await run_job(uuid.UUID(again.json()["job_id"]))
    assert [s["operation"] for s in pub.submissions(made.listing_id)] == ["create", "patch"]
    await _sync(pub, made.listing_id)
    echo = {**full["attributes"], "item_name": [{"value": "Another title"}]}
    _read(pub, made.listing_id, echo)
    found = _results(await _view(api, pub, made.listing_id))
    assert found["content.title"] == "different"  # sent again, and taken
    assert found["content.bullets"] == "same"  # taken with the first send


async def test_a_send_from_before_the_record_is_not_compared(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    from app.adapters.storage import get_storage, submissions_bucket

    made = await approved(pub)
    await publish_and_run(api, pub, made)
    await _sync(pub, made.listing_id)
    sent = await _record(pub, made.listing_id)
    _read(pub, made.listing_id, sent["attributes"])
    key = pub.submissions(made.listing_id)[-1]["payload_storage_key"]
    body = json.loads(await get_storage().get(submissions_bucket(), key))
    del body["sent"]
    await get_storage().put(
        submissions_bucket(), key, json.dumps(body).encode(), "application/json"
    )
    view = await _view(api, pub, made.listing_id)
    assert (view["state"], view["items"]) == ("not_recorded", [])


def _sent_hours_ago(pub: PubWorld, listing: uuid.UUID, hours: int) -> datetime:
    """The send moved back in time and no read since; the time it is now."""
    now = datetime.now(UTC)
    pub.conn.execute("DELETE FROM listing_snapshots WHERE listing_id = %s", [listing])
    pub.conn.execute("SET session_replication_role = replica")
    pub.conn.execute(
        "UPDATE listing_submissions SET created_at = %s, sent_at = %s, responded_at = %s "
        "WHERE listing_id = %s",
        [*[now - timedelta(hours=hours)] * 3, listing],
    )
    pub.conn.execute("SET session_replication_role = origin")
    return now


@pytest.mark.parametrize("wrong_since_the_send", [False, True])
async def test_a_content_alert_tells_only_what_it_names(
    api: httpx.AsyncClient, pub: PubWorld, wrong_since_the_send: bool
) -> None:
    """T61 over the stored rows: a title and a description that changed together are told by the
    title alert; a description that was wrong on the first read already is not."""
    from app.repositories.uow import tenant_uow
    from app.services.alert_changes import content_named
    from app.services.sent_alerts import check_account

    made = await approved(pub)
    listing, tenant, account = made.listing_id, pub.world.tenant("acme"), pub.accounts["acme"]
    item = await publish_and_run(api, pub, made)
    await _sync(pub, listing)
    sent = (await _record(pub, listing))["attributes"]
    now = _sent_hours_ago(pub, listing, 200)

    def text(value: str) -> list[dict[str, str]]:
        return [{"value": value, "marketplace_id": "A21TJRUUN4KGV"}]

    def read(hours: int, **changed: Any) -> None:
        held, at = {**sent, **changed}, now - timedelta(hours=hours)
        content = {
            "title": held["item_name"][0]["value"],
            "description": held["product_description"][0]["value"],
        }
        _read(pub, listing, held, content=content, created_at=at, fetched_at=at)

    both = {"item_name": text("Another title"), "product_description": text("Another text")}
    first = {"product_description": both["product_description"]} if wrong_since_the_send else {}
    read(190, **first)
    read(40, **both)
    raised = now - timedelta(hours=39)
    f.listing_issue(
        pub.conn, tenant, listing, source="monitor", error_code="CONTENT_DRIFT", severity="warning",
        dedupe_key=f"monitor|content.title|CONTENT_DRIFT|sku:{_sku(pub, listing)}",
        created_at=raised, first_seen_at=raised, last_seen_at=raised,
    )  # fmt: skip
    read(2, **both)

    async with tenant_uow(tenant) as uow:
        (alert,) = await uow.listing_issues.newest_of_codes([listing], "monitor", ["CONTENT_DRIFT"])
        named = await content_named(uow, alert, account)
    assert named is not None
    assert sorted(named) == (["title"] if wrong_since_the_send else ["description", "title"])
    out = await check_account(
        lambda: tenant_uow(tenant),
        account_id=account,
        marketplace="amazon",
        job_id=uuid.UUID(item["job_id"]),
    )
    assert (out["sent_compared"], out["sent_opened"]) == (1, int(wrong_since_the_send))


async def test_one_alert_after_72_hours_and_closed_when_equal(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T61 by the real pass over the real rows: none in hour 1, one after 72 hours with both values in its own
    answer, still one the next day, closed when Amazon shows what was sent."""
    from app.workers import monitor_jobs
    from app.workers.registry import JobContext
    from mkos_schemas.enums import JobKind

    settings = get_settings().model_copy(
        update={"monitoring_enabled": "on", "listing_health_enabled": "on"}
    )
    monkeypatch.setattr(monitor_jobs, "get_settings", lambda: settings)

    made = await approved(pub)
    listing, tenant = made.listing_id, pub.world.tenant("acme")
    item = await publish_and_run(api, pub, made)
    await _sync(pub, listing)
    sent = (await _record(pub, listing))["attributes"]
    wrong = {k: v for k, v in sent.items() if k not in ("material", "fabric_type")}

    async def check() -> tuple[int, int]:
        outcome = await monitor_jobs.run_monitor_pass(
            JobContext(
                job_run_id=uuid.UUID(item["job_id"]),
                tenant_id=tenant,
                kind=JobKind.MONITOR_PASS,
                request_id="sent-check",
                payload={"marketplace_account_id": str(pub.accounts["acme"])},
            )
        )
        got = outcome.result
        assert got is not None and got["rescans_enqueued"] == 0
        return got["sent_opened"], got["sent_closed"]

    def alerts() -> list[tuple[Any, ...]]:
        return pub.rows(
            "SELECT id, status, occurrences FROM listing_issues WHERE listing_id = %s "
            "AND field_path = 'sent_version'",
            [listing],
        )

    _read(pub, listing, wrong)
    assert await check() == (0, 0)  # hour 1

    now = _sent_hours_ago(pub, listing, 73)
    for hours in (30, 2):
        at = now - timedelta(hours=hours)
        _read(pub, listing, wrong, created_at=at, fetched_at=at)
    assert await check() == (1, 0)
    assert await check() == (0, 0)
    ((alert_id, status, occurrences),) = alerts()
    assert (status, occurrences) == ("open", 1)

    headers = pub.world.headers(OPERATOR)
    got = await api.get(f"{PREFIX}/monitoring/alerts/{alert_id}", headers=headers)
    assert got.status_code == 200, got.text
    body = got.json()
    assert (body["field_path"], body["kind"]) == ("sent_version", "changed")
    material = {c["field"]: c for c in body["changes"]}["attributes.material"]
    assert material["before"]["texts"] and material["after"]["state"] == "none"
    listed = (await api.get(f"{PREFIX}/monitoring/alerts", headers=headers)).json()["data"]
    assert [a["changes"] for a in listed if a["id"] == str(alert_id)] == [None]

    _read(pub, listing, sent)
    assert await check() == (0, 1)
    ((_, status, _),) = alerts()
    assert status == "resolved"
    closed = await api.get(f"{PREFIX}/monitoring/alerts/{alert_id}", headers=headers)
    assert closed.json()["changes"] is None
