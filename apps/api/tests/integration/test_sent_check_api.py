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


async def test_a_retry_with_a_record_after_a_send_without_one_is_no_new_input(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The release boundary: the record alone changes the file's sha256, and that must not justify
    sending a refused version again."""
    from app.workers import publish
    from mkos_schemas.codes import ErrorCode

    made = await approved(pub)
    pub.fake.set_fail_fields({"content.title": ("BadTitle", "bad", ErrorCode.VALUE_NOT_ALLOWED)})
    with monkeypatch.context() as old:
        old.setattr(publish, "_sent_record", lambda *_a: None)
        await publish_and_run(api, pub, made)
    response = await retry(api, pub, made)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["type"] == "DUPLICATE_SUBMISSION_BLOCKED"
    assert len(pub.submissions(made.listing_id)) == 1
