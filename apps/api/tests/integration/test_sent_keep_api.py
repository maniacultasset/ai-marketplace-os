"""V2 week 2 T66: the seller keeps what the marketplace shows, over a real publish of the fake
marketplace, the stored file of the send and the stored reads."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest

from .auth_support import PREFIX
from .conftest import LOCAL_HOSTS
from .products_support import bad_bearer
from .publish_support import PubWorld, approved, pub, publish_and_run
from .review_support import OPERATOR, OWNER, REVIEWER
from .test_sent_check_api import _on, _read, _record, _sent_hours_ago, _view
from .test_status_sync_not_buyable import _sku, _sync

__all__ = ["_on", "pub"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
HERE = "A21TJRUUN4KGV"


def text(value: str) -> list[dict[str, str]]:
    return [{"value": value, "marketplace_id": HERE}]


class Shown:
    """One published listing, and what the marketplace shows of it."""

    def __init__(self, pub: PubWorld, made: Any, job_id: str, sent: dict[str, Any]) -> None:
        self.pub, self.made, self.job_id, self.sent = pub, made, job_id, sent
        self.listing: uuid.UUID = made.listing_id
        self.now = _sent_hours_ago(pub, made.listing_id, 100)

    def read(self, hours: float, **changed: Any) -> None:
        held = {k: v for k, v in {**self.sent, **changed}.items() if v is not None}
        at = self.now - timedelta(hours=hours)
        content = {"title": held["item_name"][0]["value"]}
        buyable = ["BUYABLE", "DISCOVERABLE"]
        times = {"created_at": at, "fetched_at": at}
        _read(self.pub, self.listing, held, content=content, statuses=buyable, **times)

    async def check(self) -> tuple[int, int]:
        from app.repositories.uow import tenant_uow
        from app.services.sent_alerts import check_account

        out = await check_account(
            lambda: tenant_uow(self.pub.world.tenant("acme")),
            account_id=self.pub.accounts["acme"],
            marketplace="amazon",
            job_id=uuid.UUID(self.job_id),
        )
        return out["sent_opened"], out["sent_closed"]

    def alerts(self) -> list[tuple[Any, ...]]:
        return self.pub.rows(
            "SELECT status, resolution FROM listing_issues WHERE listing_id = %s "
            "AND field_path = 'sent_version' ORDER BY created_at",
            [self.listing],
        )

    def kept(self) -> int:
        return int(
            self.pub.scalar(
                "SELECT count(*) FROM listing_issues WHERE listing_id = %s "
                "AND field_path = 'sent_kept'",
                [self.listing],
            )
        )


async def shown(api: httpx.AsyncClient, pub: PubWorld) -> Shown:
    made = await approved(pub)
    item = await publish_and_run(api, pub, made)
    await _sync(pub, made.listing_id)
    sent = (await _record(pub, made.listing_id))["attributes"]
    return Shown(pub, made, item["job_id"], sent)


async def differences(api: httpx.AsyncClient, one: Shown) -> dict[str, dict[str, Any]]:
    view = await _view(api, one.pub, one.listing)
    return {x["field"]: x for i in view["items"] for x in i["fields"] if x["difference_id"]}


async def keep(
    api: httpx.AsyncClient,
    pub: PubWorld,
    listing: uuid.UUID | str,
    ids: list[str],
    email: str = REVIEWER,
    key: str | None = None,
) -> httpx.Response:
    return await api.post(
        f"{PREFIX}/monitoring/listings/{listing}/sent/keep",
        headers=pub.world.headers(email, key),
        json={"difference_ids": ids},
    )


TITLE, FABRIC = "content.title", "attributes.material"
NO_FABRIC = {"material": None, "fabric_type": None}


@pytest.mark.endpoint("monitoring_listing_sent_keep", case="success")
async def test_keep_one_then_the_other(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one = await shown(api, pub)
    wrong = {**NO_FABRIC, "item_name": text("Another title")}
    one.read(60, **wrong)
    one.read(25, **wrong)
    assert await one.check() == (1, 0)
    before = pub.listing(one.listing)
    found = await differences(api, one)
    assert found[TITLE]["can_keep"] and found[TITLE]["kept_at"] is None

    first = await keep(api, pub, one.listing, [found[TITLE]["difference_id"]])
    assert first.status_code == 200, first.text
    assert (first.json()["alerts_closed"], one.kept()) == (0, 1)
    assert "goes out" in first.json()["note"]
    left = await differences(api, one)
    assert left[TITLE]["kept_at"] is not None and left[FABRIC]["kept_at"] is None
    assert left[TITLE]["difference_id"] == found[TITLE]["difference_id"]

    # the open alert tells what is left only
    headers = pub.world.headers(OPERATOR)
    listed = (await api.get(f"{PREFIX}/monitoring/alerts", headers=headers)).json()["data"]
    (alert,) = [a for a in listed if a["field_path"] == "sent_version"]
    told = (await api.get(f"{PREFIX}/monitoring/alerts/{alert['id']}", headers=headers)).json()
    assert [c["field"] for c in told["changes"]] == [FABRIC]

    second = await keep(api, pub, one.listing, [found[FABRIC]["difference_id"]], OWNER)
    assert second.json()["alerts_closed"] == 1
    assert one.alerts() == [("resolved", "human_answer")]
    assert await one.check() == (0, 0)

    # nothing was sent, and the seller's own text is as it was
    after = pub.listing(one.listing)
    for name in ("current_version_id", "published_version_id", "status", "locked_paths"):
        assert after[name] == before[name]
    assert len(pub.submissions(one.listing)) == 1
    audit = pub.rows(
        "SELECT reason, after_json->>'status' FROM audit_log WHERE action = 'listing_issue.kept'"
        " ORDER BY created_at, id"
    )
    sku = _sku(pub, one.listing)
    assert sorted(audit) == sorted(
        [(f"{TITLE} of {sku}", "dismissed"), (f"{FABRIC} of {sku}", "dismissed")]
    )

    # another value on the marketplace is another difference, and is told again
    other = {**NO_FABRIC, "item_name": text("A third title")}
    one.read(22, **other)
    one.read(1, **other)
    assert await one.check() == (1, 0)


async def test_the_record_is_no_alert_and_no_problem(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one = await shown(api, pub)
    one.read(10, **NO_FABRIC)
    found = await differences(api, one)
    assert (await keep(api, pub, one.listing, [found[FABRIC]["difference_id"]])).status_code == 200
    row_id = pub.scalar(
        "SELECT id FROM listing_issues WHERE field_path = 'sent_kept' AND listing_id = %s",
        [one.listing],
    )
    headers = pub.world.headers(OWNER)
    alerts = f"{PREFIX}/monitoring/alerts"
    listed = (await api.get(alerts, headers=headers, params={"state": "all"})).json()["data"]
    assert str(row_id) not in [a["id"] for a in listed]
    assert (await api.get(f"{alerts}/{row_id}", headers=headers)).status_code == 404
    assert (await api.post(f"{alerts}/{row_id}/acknowledge", headers=headers)).status_code == 404
    issues = await api.get(f"{PREFIX}/issues", headers=headers, params={"status": "dismissed"})
    assert str(row_id) not in [i["id"] for i in issues.json()["data"]]


async def test_a_double_press_records_once(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one = await shown(api, pub)
    one.read(10, **NO_FABRIC)
    ids = [(await differences(api, one))[FABRIC]["difference_id"]]
    key = str(uuid.uuid4())
    first = await keep(api, pub, one.listing, ids, key=key)
    again = await keep(api, pub, one.listing, ids, key=key)
    other_tab = await keep(api, pub, one.listing, ids)
    assert first.status_code == again.status_code == other_tab.status_code == 200
    assert first.json() == again.json()
    assert one.kept() == 1
    assert pub.world.count("audit_log", "action = 'listing_issue.kept'", []) == 1


@pytest.mark.endpoint("monitoring_listing_sent_keep", case="conflict")
async def test_an_old_page_keeps_nothing(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one = await shown(api, pub)
    one.read(20, **NO_FABRIC, item_name=text("Another title"))
    ids = [(await differences(api, one))[TITLE]["difference_id"]]
    one.read(10, **NO_FABRIC, item_name=text("A third title"))
    stale = await keep(api, pub, one.listing, ids)
    assert stale.status_code == 409, stale.text
    assert stale.json()["error"]["type"] == "STALE_VERSION"
    assert "Open it again" in stale.json()["error"]["message"]
    assert one.kept() == 0


async def test_nothing_to_compare_with(api: httpx.AsyncClient, pub: PubWorld) -> None:
    made = await approved(pub)
    got = await keep(api, pub, made.listing_id, ["0" * 32])
    assert got.status_code == 409, got.text
    error = got.json()["error"]
    assert error["type"] == "INVALID_STATUS_TRANSITION"
    assert error["details"][0]["loc"] == ["listing", "not_compared"]


async def test_the_price_is_not_kept(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one = await shown(api, pub)
    offer = [
        {
            "marketplace_id": HERE,
            "audience": "ALL",
            "our_price": [{"schedule": [{"value_with_tax": 1}]}],
        }
    ]
    one.read(10, purchasable_offer=offer)
    price = (await differences(api, one))["facts.selling_price"]
    assert price["can_keep"] is False
    got = await keep(api, pub, one.listing, [price["difference_id"]])
    assert got.status_code == 409, got.text
    assert got.json()["error"]["details"][0]["loc"] == ["listing", "price"]
    assert one.kept() == 0


@pytest.mark.endpoint("monitoring_listing_sent_keep", case="wrong_role")
@pytest.mark.endpoint("monitoring_listing_sent_keep", case="wrong_tenant")
@pytest.mark.endpoint("monitoring_listing_sent_keep", case="not_found")
async def test_who_may_keep(api: httpx.AsyncClient, pub: PubWorld) -> None:
    one = await shown(api, pub)
    one.read(10, **NO_FABRIC)
    ids = [(await differences(api, one))[FABRIC]["difference_id"]]
    assert (await keep(api, pub, one.listing, ids, OPERATOR)).status_code == 403
    foreign = await keep(api, pub, one.listing, ids, "owner@bharat.test")
    missing = await keep(api, pub, uuid.uuid4(), ids)
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]
    assert one.kept() == 0


@pytest.mark.endpoint("monitoring_listing_sent_keep", case="validation")
@pytest.mark.parametrize("ids", [[], ["nope"], ["0" * 32] * 201])
async def test_bad_input(api: httpx.AsyncClient, pub: PubWorld, ids: list[str]) -> None:
    assert (await keep(api, pub, uuid.uuid4(), ids)).status_code == 422


@pytest.mark.endpoint("monitoring_listing_sent_keep", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient) -> None:
    got = await api.post(
        f"{PREFIX}/monitoring/listings/{uuid.uuid4()}/sent/keep",
        headers={"Idempotency-Key": str(uuid.uuid4())},
        json={"difference_ids": ["0" * 32]},
    )
    assert got.status_code == 401


@pytest.mark.endpoint("monitoring_listing_sent_keep", case="invalid_token", variant="expired")
@pytest.mark.endpoint("monitoring_listing_sent_keep", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("monitoring_listing_sent_keep", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, pub: PubWorld, variant: str) -> None:
    got = await api.post(
        f"{PREFIX}/monitoring/listings/{uuid.uuid4()}/sent/keep",
        headers={**bad_bearer(pub.world, variant), "Idempotency-Key": str(uuid.uuid4())},
        json={"difference_ids": ["0" * 32]},
    )
    assert got.status_code == 401
