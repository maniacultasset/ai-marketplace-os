"""V2 week 2 T66: the seller asks for the last sent version to go out again, over the real routes,
the real publish job and the fake marketplace."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from app.repositories.uow import tenant_uow

from .auth_support import PREFIX
from .conftest import LOCAL_HOSTS
from .products_support import bad_bearer
from .publish_support import PubWorld, post_publish, pub, retry, run_job
from .review_support import OPERATOR, OWNER, REVIEWER, Made, edited, item, only_item, post_approve
from .test_health_fix_publish import _make_import_rooted
from .test_publish_flow import RL
from .test_sent_check_api import _on
from .test_sent_keep_api import FABRIC, NO_FABRIC, TITLE, Shown, differences, keep, shown, text
from .test_status_sync_not_buyable import _sku, _sync

__all__ = ["_on", "pub"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
WRONG: dict[str, Any] = {**NO_FABRIC, "item_name": text("Another title")}


async def ask(
    api: httpx.AsyncClient,
    one: Shown,
    ids: list[str],
    email: str = OPERATOR,
    *,
    key: str | None = None,
    version: uuid.UUID | None = None,
) -> httpx.Response:
    return await api.post(
        f"{PREFIX}/monitoring/listings/{one.listing}/sent/resend",
        headers=one.pub.world.headers(email, key),
        json={
            "listing_version_id": str(
                version or one.pub.listing(one.listing)["published_version_id"]
            ),
            "difference_ids": ids,
        },
    )


async def wrong(api: httpx.AsyncClient, pub: PubWorld, **changed: Any) -> tuple[Shown, Any]:
    one = await shown(api, pub)
    one.read(10, **(changed or WRONG))
    return one, await differences(api, one)


def cause(got: httpx.Response) -> str:
    assert got.status_code == 409, got.text
    error = got.json()["error"]
    assert error["type"] == "INVALID_STATUS_TRANSITION", error
    (detail,) = error["details"]
    assert detail["msg"] == error["message"] and detail["msg"].endswith(".")
    assert detail["loc"][0] == "listing"
    return str(detail["loc"][1])


def versions(one: Shown) -> int:
    return one.pub.world.count("listing_versions", "listing_id = %s", [one.listing])


def jobs(one: Shown) -> int:
    return one.pub.world.count(
        "job_runs", "listing_id = %s AND kind = 'listing_publish'", [one.listing]
    )


def copy_of(one: Shown, got: httpx.Response) -> Made:
    assert got.status_code == 200, got.text
    return Made(one.listing, uuid.UUID(got.json()["listing_version_id"]), one.made.job_id)


async def approve(api: httpx.AsyncClient, one: Shown, made: Made, email: str = REVIEWER) -> Any:
    return only_item(await post_approve(api, one.pub.world, email, [item(made)]))


async def publish(api: httpx.AsyncClient, one: Shown, key: str | None = None) -> dict[str, Any]:
    items = [{"listing_id": str(one.listing)}]
    got = await post_publish(api, one.pub, OPERATOR, items, key=key)
    (out,) = got.json()["items"]
    return dict(out)


async def sent_items(one: Shown) -> list[dict[str, Any]]:
    """What each submission of the listing recorded, oldest first."""
    import json

    from app.adapters.storage import get_storage, submissions_bucket

    out = []
    for row in one.pub.submissions(one.listing):
        body = json.loads(await get_storage().get(submissions_bucket(), row["payload_storage_key"]))
        out.append(body["sent"]["items"])
    return out


# ---- the whole way ----


@pytest.mark.endpoint("monitoring_listing_sent_resend", case="success")
async def test_one_field_goes_out_again_after_an_approval(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    one, found = await wrong(api, pub)
    sku = _sku(pub, one.listing)
    live = pub.listing(one.listing)["published_version_id"]
    calls = len(pub.fake.calls)
    assert found[TITLE]["can_resend"]

    got = await ask(api, one, [found[TITLE]["difference_id"]])
    made = copy_of(one, got)
    body = got.json()
    assert body["price_sent"] is False and body["note"].startswith("Nothing is sent yet.")
    assert [(x["seller_sku"], x["field"], x["label"]) for x in body["fields"]] == [
        (sku, TITLE, "Title")
    ]
    # nothing went out, and the text is the published one
    assert (len(pub.fake.calls), jobs(one), len(pub.submissions(one.listing))) == (calls, 1, 1)
    texts = pub.rows(
        "SELECT content_json->'content', content_json->'keywords' FROM listing_versions "
        "WHERE id = ANY(%s)",
        [[live, made.version_id]],
    )
    assert len(texts) == 2 and texts[0] == texts[1]
    view = (
        await api.get(
            f"{PREFIX}/monitoring/listings/{one.listing}/sent", headers=pub.world.headers(OPERATOR)
        )
    ).json()
    assert view["resend"] == {
        "state": "waiting_for_approval",
        "listing_version_id": str(made.version_id),
    }
    assert view["unsent_edits"] is False and view["listing_version_id"] == str(live)

    # before the approval no publish goes through
    assert (await publish(api, one))["http_status"] == 409
    assert len(pub.fake.calls) == calls
    assert (await approve(api, one, made))["http_status"] == 200
    assert len(pub.fake.calls) == calls

    sent = await publish(api, one)
    assert sent["http_status"] == 202, sent
    assert (await publish(api, one))["http_status"] == 409  # pressed twice
    await run_job(uuid.UUID(sent["job_id"]))
    await run_job(uuid.UUID(sent["job_id"]))
    assert pub.fake.calls[calls:] == [("update", {sku: [TITLE]})]
    row = pub.submissions(one.listing)[-1]
    assert (row["operation"], row["listing_version_id"]) == ("patch", made.version_id)
    assert set((await sent_items(one))[-1][sku]["attributes"]) == {"item_name"}
    assert pub.listing(one.listing)["published_version_id"] == made.version_id

    actions = pub.rows(
        "SELECT action, reason FROM audit_log WHERE entity_id = %s AND action IN "
        "('listing.resend_requested', 'listing.approved', 'listing.publish_requested') "
        "ORDER BY occurred_at DESC, id DESC LIMIT 3",
        [one.listing],
    )
    assert {a for a, _r in actions} == {
        "listing.resend_requested",
        "listing.approved",
        "listing.publish_requested",
    }
    assert dict(actions)["listing.resend_requested"] == f"{TITLE} of {sku}"


async def test_a_send_again_closes_no_alert_until_both_sides_are_equal(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    one = await shown(api, pub)
    one.read(60, **WRONG)
    one.read(25, **WRONG)
    assert await one.check() == (1, 0)
    found = await differences(api, one)
    made = copy_of(one, await ask(api, one, [found[x]["difference_id"] for x in (TITLE, FABRIC)]))
    assert await one.check() == (0, 0)
    await approve(api, one, made)
    sent = await publish(api, one)
    await run_job(uuid.UUID(sent["job_id"]))
    await _sync(pub, one.listing)
    assert await one.check() == (0, 0)
    one.read(-0.2, **WRONG)  # read after the send, still wrong
    assert await one.check() == (0, 0)
    assert one.alerts() == [("open", None)]
    one.read(-0.4)
    assert await one.check() == (0, 1)
    assert one.alerts() == [("resolved", "revalidated_clean")]


# ---- once ----


async def test_pressed_twice_and_from_two_tabs_is_one_copy(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    one, found = await wrong(api, pub)
    before = versions(one)
    title, fabric = (found[x]["difference_id"] for x in (TITLE, FABRIC))
    key = str(uuid.uuid4())
    first = await ask(api, one, [title], key=key)
    again = await ask(api, one, [title], key=key)
    tab = await ask(api, one, [title])
    assert first.status_code == again.status_code == tab.status_code == 200, tab.text
    assert first.json() == again.json() == tab.json()
    assert versions(one) == before + 1
    # other fields while it waits: a person decides on the first one before
    assert cause(await ask(api, one, [fabric])) == "resend_waiting"
    made = copy_of(one, first)
    await approve(api, one, made)
    assert copy_of(one, await ask(api, one, [title])).version_id == made.version_id
    sent = await publish(api, one)
    busy = await ask(api, one, [title])
    assert (busy.status_code, busy.json()["error"]["type"]) == (409, "LISTING_BUSY")
    await run_job(uuid.UUID(sent["job_id"]))
    await _sync(pub, one.listing)
    # the page from before the send: nothing is known since, and after a read it is another one
    assert cause(await ask(api, one, [title])) == "not_compared"
    one.read(-0.2, **WRONG)
    late = await ask(api, one, [title])
    assert (late.status_code, late.json()["error"]["type"]) == (409, "STALE_VERSION"), late.text
    assert versions(one) == before + 1
    assert len(pub.fake.calls) == 2


async def test_a_lost_answer_is_the_same_send(api: httpx.AsyncClient, pub: PubWorld) -> None:
    from app.adapters.base import MarketplaceAmbiguous

    from .test_publish_job_paths import _report, _run_tolerant

    one, found = await wrong(api, pub)
    sku = _sku(pub, one.listing)
    made = copy_of(one, await ask(api, one, [found[TITLE]["difference_id"]]))
    await approve(api, one, made)
    sent = await publish(api, one)
    before = len(pub.fake.calls)
    pub.fake.raise_after_write = MarketplaceAmbiguous(_report())
    assert await _run_tolerant(sent["job_id"]) == "retry"
    assert await _run_tolerant(sent["job_id"]) is None
    rows = [r for r in pub.submissions(one.listing) if r["listing_version_id"] == made.version_id]
    assert len(rows) == 1 and rows[0]["operation"] == "patch"
    assert {str(c) for c in pub.fake.calls[before:]} == {str(("update", {sku: [TITLE]}))}
    assert set((await sent_items(one))[-1][sku]["attributes"]) == {"item_name"}


async def test_a_retry_carries_the_chosen_fields_only(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    one, found = await wrong(api, pub)
    sku = _sku(pub, one.listing)
    ids = [found[x]["difference_id"] for x in (TITLE, FABRIC)]
    made = copy_of(one, await ask(api, one, ids))
    await approve(api, one, made)
    before = len(pub.fake.calls)
    pub.fake.set_fail_fields({TITLE: RL})
    sent = await publish(api, one)
    await run_job(uuid.UUID(sent["job_id"]))
    pub.fake.set_fail_fields({})
    again = await retry(api, pub, made)
    assert again.status_code == 202, again.text
    await run_job(uuid.UUID(again.json()["job_id"]))
    first, second = pub.fake.calls[before:]
    assert set(first[1][sku]) >= {TITLE} and not any("facts." in p for p in first[1][sku])
    assert second == ("update", {sku: [TITLE]})
    for record in (await sent_items(one))[1:]:
        assert "purchasable_offer" not in record[sku]["attributes"] and record[sku]["images"] == []


@pytest.mark.parametrize(("how", "message"), [("hidden", "seller account"), ("price", "product")])
async def test_a_retry_asks_the_rules_again(
    api: httpx.AsyncClient, pub: PubWorld, how: str, message: str
) -> None:
    one, found = await wrong(api, pub)
    ids = [found[x]["difference_id"] for x in (TITLE, FABRIC)]
    made = copy_of(one, await ask(api, one, ids))
    await approve(api, one, made)
    pub.fake.set_fail_fields({TITLE: RL})
    sent = await publish(api, one)
    await run_job(uuid.UUID(sent["job_id"]))
    pub.fake.set_fail_fields({})
    _stop(one, how)
    calls = len(pub.fake.calls)
    again = await retry(api, pub, made)
    assert again.status_code == 409, again.text
    out = await publish(api, one)
    assert out["http_status"] == 409 and message in out["error"]["errors"][0]["message"], out
    assert len(pub.fake.calls) == calls


# ---- refused, when it is asked for ----


async def test_an_edit_that_is_not_sent_never_goes_out_by_it(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    one, found = await wrong(api, pub)
    live = pub.listing(one.listing)["published_version_id"]
    await edited(api, pub.world, Made(one.listing, live, one.made.job_id))
    before = versions(one)
    assert cause(await ask(api, one, [found[TITLE]["difference_id"]])) == "unsent_change"
    assert versions(one) == before


def _stop(one: Shown, how: str) -> None:
    conn, params = one.pub.conn, [one.listing]
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        if how == "in_review":
            conn.execute(
                "UPDATE listings SET marketplace_state = 'processing' WHERE id = %s", params
            )
        elif how == "inactive":
            conn.execute("UPDATE listings SET marketplace_state = 'inactive' WHERE id = %s", params)
        elif how == "item_removed":
            conn.execute(
                "UPDATE listing_items SET marketplace_state = 'removed' WHERE listing_id = %s",
                params,
            )
        elif how == "hidden":
            conn.execute(
                "UPDATE listing_snapshots SET suppressed = true, statuses = '{BUYABLE}', "
                "suppressed_signal = 'buyable_not_discoverable' "
                "WHERE listing_id = %s",
                params,
            )
        elif how == "not_for_sale":
            conn.execute(
                "UPDATE listing_snapshots SET statuses = '{DISCOVERABLE}' WHERE listing_id = %s",
                params,
            )
        else:
            conn.execute(
                "UPDATE products SET selling_price = selling_price - 1 WHERE id = "
                "(SELECT product_id FROM listings WHERE id = %s)",
                params,
            )


STOPS = [
    ("in_review", "in_review"),
    ("inactive", "stopped"),
    ("item_removed", "stopped"),
    ("hidden", "stopped"),
    ("not_for_sale", "stopped"),
    ("price", "product_changed"),
]


@pytest.mark.parametrize(("how", "why"), STOPS)
async def test_refused_when_it_is_asked_for(
    api: httpx.AsyncClient, pub: PubWorld, how: str, why: str
) -> None:
    one, found = await wrong(api, pub)
    before = versions(one)
    _stop(one, how)
    assert cause(await ask(api, one, [found[TITLE]["difference_id"]])) == why
    assert versions(one) == before
    assert pub.listing(one.listing)["status"] == "published"


@pytest.mark.parametrize(("how", "why"), STOPS)
async def test_refused_again_when_it_is_published(
    api: httpx.AsyncClient, pub: PubWorld, how: str, why: str
) -> None:
    one, found = await wrong(api, pub)
    made = copy_of(one, await ask(api, one, [found[TITLE]["difference_id"]]))
    assert (await approve(api, one, made))["http_status"] == 200
    _stop(one, how)
    calls = len(pub.fake.calls)
    out = await publish(api, one)
    assert out["http_status"] == 409, out
    assert out["error"]["errors"][0]["message"].endswith("."), why
    assert (len(pub.fake.calls), jobs(one)) == (calls, 1)


async def test_a_listing_that_was_taken_down(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one, found = await wrong(api, pub)
    before = versions(one)
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE listings SET marketplace_state = 'removed', status = 'failed', "
            "status_reason = 'publish_failed' WHERE id = %s",
            [one.listing],
        )
    assert cause(await ask(api, one, [found[TITLE]["difference_id"]])) == "not_published"
    assert versions(one) == before


@pytest.mark.parametrize(
    ("column", "code"), [("paused_at", "LISTING_PAUSED"), ("archived_at", "LISTING_ARCHIVED")]
)
async def test_a_paused_or_archived_listing(
    api: httpx.AsyncClient, pub: PubWorld, column: str, code: str
) -> None:
    one, found = await wrong(api, pub)
    pub.conn.execute(
        f"UPDATE listings SET {column} = now() WHERE id = %s",  # noqa: S608 - from the list above
        [one.listing],
    )
    got = await ask(api, one, [found[TITLE]["difference_id"]])
    assert (got.status_code, got.json()["error"]["type"]) == (409, code), got.text


async def test_the_price_is_never_sent_by_it(api: httpx.AsyncClient, pub: PubWorld) -> None:
    offer = [
        {
            "marketplace_id": "A21TJRUUN4KGV",
            "audience": "ALL",
            "our_price": [{"schedule": [{"value_with_tax": 1}]}],
        }
    ]
    one, found = await wrong(api, pub, purchasable_offer=offer)
    price = found["facts.selling_price"]
    assert price["can_resend"] is False
    assert cause(await ask(api, one, [price["difference_id"]])) == "not_sendable"


@pytest.mark.endpoint("monitoring_listing_sent_resend", case="conflict")
async def test_an_old_page_asks_for_nothing(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one, found = await wrong(api, pub)
    before = versions(one)
    ids = [found[TITLE]["difference_id"]]
    other = await ask(api, one, ids, version=uuid.uuid4())
    one.read(5, **{**WRONG, "item_name": text("A third title")})
    moved = await ask(api, one, ids)
    for got in (other, moved):
        assert (got.status_code, got.json()["error"]["type"]) == (409, "STALE_VERSION"), got.text
    assert versions(one) == before


async def test_checks_that_stop_it_leave_the_live_listing_alone(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import listing_edit

    one, found = await wrong(api, pub)
    before = pub.listing(one.listing)
    monkeypatch.setattr(listing_edit, "edit_move", lambda *_a: ("blocked", "validation_errors"))
    key = str(uuid.uuid4())
    got = await ask(api, one, [found[TITLE]["difference_id"]], key=key)
    assert got.status_code == 422, got.text
    after = pub.listing(one.listing)
    for name in ("status", "current_version_id", "approved_version_id"):
        assert after[name] == before[name]
    assert pub.world.count("idempotency_keys", "key = %s", [key]) == 0


# ---- a rejection, and the other answer ----


async def test_a_rejected_one_can_be_asked_for_again(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one, found = await wrong(api, pub)
    ids = [found[TITLE]["difference_id"]]
    first = copy_of(one, await ask(api, one, ids))
    waits = await keep(api, pub, one.listing, ids)
    assert cause(waits) == "resend_waiting"
    other = await keep(api, pub, one.listing, [found[FABRIC]["difference_id"]])
    assert other.status_code == 200, other.text  # another field is another question
    turned = item(first, "reject", reason_code="other", feedback="Not now, please.")
    assert only_item(await post_approve(api, pub.world, REVIEWER, [turned]))["http_status"] == 200
    second = copy_of(one, await ask(api, one, ids))
    assert second.version_id != first.version_id
    assert (await approve(api, one, second))["http_status"] == 200
    sent = await publish(api, one)
    await run_job(uuid.UUID(sent["job_id"]))
    assert pub.fake.calls[1:] == [("update", {_sku(pub, one.listing): [TITLE]})]


async def test_a_kept_field_can_still_be_sent_again(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one, found = await wrong(api, pub)
    ids = [found[TITLE]["difference_id"]]
    assert (await keep(api, pub, one.listing, ids)).status_code == 200
    made = copy_of(one, await ask(api, one, ids))
    await approve(api, one, made)
    sent = await publish(api, one)
    await run_job(uuid.UUID(sent["job_id"]))
    await _sync(pub, one.listing)
    one.read(-0.2, **WRONG)
    left = await differences(api, one)
    assert left[TITLE]["kept_at"] is None  # the send of the field ended it


# ---- a brought-in listing ----


async def test_a_brought_in_listing_sends_one_field(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one, found = await wrong(api, pub)
    sku = _sku(pub, one.listing)
    _make_import_rooted(pub, one.listing)
    made = copy_of(one, await ask(api, one, [found[TITLE]["difference_id"]]))
    assert (await approve(api, one, made))["http_status"] == 200
    sent = await publish(api, one)
    assert sent["http_status"] == 202, sent
    await run_job(uuid.UUID(sent["job_id"]))
    assert pub.fake.calls[1:] == [("update", {sku: [TITLE]})]
    assert pub.submissions(one.listing)[-1]["operation"] == "patch"


# ---- who ----


async def test_who_asks_does_not_approve_alone(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one, found = await wrong(api, pub)
    ids = [found[TITLE]["difference_id"]]
    made = copy_of(one, await ask(api, one, ids, OWNER))
    tenant = pub.world.tenant("acme")
    assert (await approve(api, one, made, OWNER))["http_status"] == 403
    pub.conn.execute("UPDATE tenants SET owner_self_approval = true WHERE id = %s", [tenant])
    assert (await approve(api, one, made, OWNER))["http_status"] == 200
    async with tenant_uow(tenant) as uow:
        version = await uow.listing_versions.get(one.listing, made.version_id)
    assert version is not None and version.edited_by_user_id == pub.world.user(OWNER)


@pytest.mark.endpoint("monitoring_listing_sent_resend", case="wrong_role")
@pytest.mark.endpoint("monitoring_listing_sent_resend", case="wrong_tenant")
@pytest.mark.endpoint("monitoring_listing_sent_resend", case="not_found")
async def test_who_may_ask(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one, found = await wrong(api, pub)
    before = versions(one)
    ids = [found[TITLE]["difference_id"]]
    assert (await ask(api, one, ids, REVIEWER)).status_code == 403
    foreign = await ask(api, one, ids, "owner@bharat.test")
    listing, one.listing = one.listing, uuid.uuid4()
    missing = await ask(api, one, ids, version=uuid.uuid4())
    one.listing = listing
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]
    assert versions(one) == before


@pytest.mark.endpoint("monitoring_listing_sent_resend", case="validation")
@pytest.mark.parametrize("over", [{"difference_ids": []}, {"listing_version_id": "x"}, {"more": 1}])
async def test_bad_input(api: httpx.AsyncClient, pub: PubWorld, over: dict[str, Any]) -> None:
    body = {"listing_version_id": str(uuid.uuid4()), "difference_ids": ["0" * 32], **over}
    got = await api.post(
        f"{PREFIX}/monitoring/listings/{uuid.uuid4()}/sent/resend",
        headers=pub.world.headers(OPERATOR),
        json=body,
    )
    assert got.status_code == 422, got.text


@pytest.mark.endpoint("monitoring_listing_sent_resend", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient) -> None:
    got = await api.post(
        f"{PREFIX}/monitoring/listings/{uuid.uuid4()}/sent/resend",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={"listing_version_id": str(uuid.uuid4()), "difference_ids": ["0" * 32]},
    )
    assert got.status_code == 401


@pytest.mark.endpoint("monitoring_listing_sent_resend", case="invalid_token", variant="expired")
@pytest.mark.endpoint(
    "monitoring_listing_sent_resend", case="invalid_token", variant="bad_signature"
)
@pytest.mark.endpoint("monitoring_listing_sent_resend", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, pub: PubWorld, variant: str) -> None:
    got = await api.post(
        f"{PREFIX}/monitoring/listings/{uuid.uuid4()}/sent/resend",
        headers={**bad_bearer(pub.world, variant), "Idempotency-Key": str(uuid.uuid4())},
        json={"listing_version_id": str(uuid.uuid4()), "difference_ids": ["0" * 32]},
    )
    assert got.status_code == 401
