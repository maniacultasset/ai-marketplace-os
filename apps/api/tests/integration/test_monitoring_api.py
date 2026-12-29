"""v2-4 PR-3 (V2-W2 design 5.5): the `/monitoring/*` routes with their case matrix.

- 501 while monitoring is off for the caller's tenant (either switch);
- the alert list and read reach the monitor's rows and the adapters' marketplace-error rows,
  never a `health` mirror row or a rules row (404 on read);
- acknowledge is set once: the status stays `open`, a second call and a closed alert change
  nothing; a monitor alert raised again after it reads `open` (`reraised`), while an adapter
  alert that status sync only repeats stays `acknowledged`;
- the timeline classifies a listing's stored snapshot pairs (no Amazon read);
- another tenant's ids are 404 and its rows never listed.
"""

from __future__ import annotations

import types
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from app.core.config import get_settings
from app.services import monitoring_listings
from psycopg.types.json import Jsonb

from . import factories as f
from .auth_support import PREFIX
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, as_member, bad_token, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

NOW = datetime.now(UTC)
OWNER, ADMIN, BHARAT = "owner@acme.test", "admin@acme.test", "owner@bharat.test"
ALERTS = f"{PREFIX}/monitoring/alerts"
LISTINGS = f"{PREFIX}/monitoring/listings"
SKU = "KURTA-RED-M"
H1, H2 = "1" * 64, "2" * 64


def _alert(alert_id: uuid.UUID | str) -> str:
    return f"{ALERTS}/{alert_id}"


def _ack(alert_id: uuid.UUID | str) -> str:
    return f"{ALERTS}/{alert_id}/acknowledge"


def _timeline(listing_id: uuid.UUID | str) -> str:
    return f"{PREFIX}/monitoring/listings/{listing_id}/timeline"


def _sent(listing_id: uuid.UUID | str) -> str:
    return f"{PREFIX}/monitoring/listings/{listing_id}/sent"


def _amazon_row(
    jw: JobWorld, listing: uuid.UUID, field: str, code: str, klass: str, **kw: Any
) -> uuid.UUID:
    values: dict[str, Any] = {
        "source": "amazon_adapter",
        "field_path": field,
        "error_code": code,
        "error_class": klass,
        "retry_class": "user_action",
        "dedupe_key": f"amazon_adapter|{field}|{code}|1",
        **kw,
    }
    return f.listing_issue(jw.conn, jw.tenant("acme"), listing, **values)


def _switch(monkeypatch: pytest.MonkeyPatch, monitoring: str, health: str = "on") -> None:
    import app.api.v1.routers.monitoring as routes

    settings = get_settings().model_copy(
        update={"monitoring_enabled": monitoring, "listing_health_enabled": health}
    )
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setattr(monitoring_listings, "get_settings", lambda: settings)


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    _switch(monkeypatch, "on")
    yield


def _listing(jw: JobWorld, slug: str = "acme") -> uuid.UUID:
    tenant = jw.tenant(slug)
    product = f.product(jw.conn, tenant)
    return f.listing(jw.conn, tenant, product)


def _monitor_row(jw: JobWorld, listing: uuid.UUID, slug: str = "acme", **kw: Any) -> uuid.UUID:
    values: dict[str, Any] = {
        "source": "monitor",
        "field_path": "content.title",
        "error_code": "CONTENT_DRIFT",
        "error_class": "content_error",
        "severity": "warning",
        "message": "This listing changed on Amazon, and the change did not come from Kuinn.",
        "dedupe_key": f"monitor|content.title|CONTENT_DRIFT|sku:{SKU}",
        "first_seen_at": NOW - timedelta(hours=2),
        "last_seen_at": NOW - timedelta(hours=2),
        **kw,
    }
    return f.listing_issue(jw.conn, jw.tenant(slug), listing, **values)


def _status(jw: JobWorld, issue: uuid.UUID) -> tuple[Any, ...]:
    row = jw.conn.execute(
        "SELECT status, acknowledged_at, acknowledged_by_user_id FROM listing_issues "
        "WHERE id = %s",
        [issue],
    ).fetchone()
    assert row is not None
    return tuple(row)


# ---- success ----


@pytest.mark.endpoint("monitoring_alerts_list", case="success")
async def test_list_reaches_monitor_and_adapter_rows_only(
    api: httpx.AsyncClient, jobs_db: JobWorld
) -> None:
    listing = _listing(jobs_db)
    drift = _monitor_row(jobs_db, listing)
    adapter = f.listing_issue(
        jobs_db.conn,
        jobs_db.tenant("acme"),
        listing,
        source="amazon_adapter",
        field_path="attributes.color",
        error_code="MARKETPLACE_UNKNOWN_ERROR",
        error_class="unknown",
        retry_class="user_action",
        dedupe_key="amazon_adapter|attributes.color|MARKETPLACE_UNKNOWN_ERROR|8541",
    )
    f.listing_issue(jobs_db.conn, jobs_db.tenant("acme"), listing)  # a rules row
    preview = f.listing_issue(  # a dry run's adapter row: a pre-check finding, not an alert
        jobs_db.conn,
        jobs_db.tenant("acme"),
        listing,
        source="amazon_adapter",
        field_path="attributes.size",
        error_code="MARKETPLACE_UNKNOWN_ERROR",
        error_class="unknown",
        retry_class="user_action",
        dedupe_key="amazon_adapter|attributes.size|MARKETPLACE_UNKNOWN_ERROR|8541|preview",
    )
    got = await api.get(ALERTS, headers=as_member(jobs_db, OWNER))
    assert got.status_code == 200, got.text
    body = got.json()
    assert {d["id"] for d in body["data"]} == {str(drift), str(adapter)}
    by_id = {d["id"]: d for d in body["data"]}
    assert by_id[str(drift)]["lifecycle"] == "open"
    assert by_id[str(drift)]["seller_sku"] == SKU
    assert by_id[str(adapter)]["seller_sku"] is None
    assert (await api.get(_alert(preview), headers=as_member(jobs_db, OWNER))).status_code == 404
    one = await api.get(
        ALERTS, params={"listing_id": str(listing), "limit": 1}, headers=as_member(jobs_db, OWNER)
    )
    assert one.json()["page"]["has_more"] is True


async def test_alerts_show_and_filter_by_kind(api: httpx.AsyncClient, jobs_db: JobWorld) -> None:
    """V2 week 2 T45 part B."""
    listing = _listing(jobs_db)
    bad = ("VALUE_NOT_ALLOWED", "invalid_value")
    want = {
        str(_amazon_row(jobs_db, listing, "facts.selling_price", *bad)): "price",
        str(_amazon_row(jobs_db, listing, "attributes.color", *bad)): "wrong_value",
        str(_amazon_row(jobs_db, listing, "images[0]", "IMAGE_NON_COMPLIANT", "media_error")): (
            "image"
        ),
        str(_monitor_row(jobs_db, listing)): "changed",
    }
    headers = as_member(jobs_db, OWNER)
    got = (await api.get(ALERTS, headers=headers)).json()["data"]
    assert {d["id"]: d["kind"] for d in got} == want
    for kind in ("price", "wrong_value", "image", "changed", "barcode", "something_new"):
        page = await api.get(ALERTS, params={"kind": kind}, headers=headers)
        assert page.status_code == 200, page.text
        body = page.json()
        assert [d["id"] for d in body["data"]] == [i for i, k in want.items() if k == kind]
        assert body["page"]["has_more"] is False
    issues = await api.get(f"{PREFIX}/issues", headers=headers)
    kinds = {d["id"]: d["kind"] for d in issues.json()["data"]}
    assert {i: kinds[i] for i in want} == want


@pytest.mark.endpoint("monitoring_alerts_get", case="success")
async def test_get_one_alert(api: httpx.AsyncClient, jobs_db: JobWorld) -> None:
    drift = _monitor_row(jobs_db, _listing(jobs_db))
    got = await api.get(_alert(drift), headers=as_member(jobs_db, ADMIN))
    assert got.status_code == 200, got.text
    assert got.json()["error_code"] == "CONTENT_DRIFT" and got.json()["status"] == "open"


async def test_one_alert_carries_the_values_of_its_change(
    api: httpx.AsyncClient, jobs_db: JobWorld
) -> None:
    """V2 week 2 T50, on real rows: the two stored reads of the alert's own time, on read and on
    acknowledge, never in the list and never for another brand."""
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(
        jobs_db.conn, tenant, connected_by_user_id=jobs_db.owner("acme")
    )
    listing = f.listing(
        jobs_db.conn, tenant, f.product(jobs_db.conn, tenant), marketplace_account_id=account
    )
    reads = ((50, "Soft", True), (3, "Hard", True), (2.5, "", False), (1, "Later", True))
    for hours, text, whole in reads:
        at = NOW - timedelta(hours=hours)
        held = {"product_description": [{"value": text}], "fabric_type": [{"value": "Cotton"}]}
        f.listing_snapshot(
            jobs_db.conn,
            tenant,
            account,
            seller_sku=SKU,
            listing_id=listing,
            content=Jsonb({"title": "Kurta", "description": text} if whole else {}),
            attributes=Jsonb(held if whole else {}),
            field_digests=Jsonb({"title": H1}),
            created_at=at,
            fetched_at=at,
        )
    drift = _monitor_row(
        jobs_db,
        listing,
        field_path="attributes",
        dedupe_key=f"monitor|attributes|CONTENT_DRIFT|sku:{SKU}",
    )
    who = as_member(jobs_db, OWNER)
    got = await api.get(_alert(drift), headers=who)
    assert got.status_code == 200, got.text
    (one,) = got.json()["changes"]
    assert (one["field"], one["label"], one["kind"]) == (
        "content.description",
        "Description",
        "text",
    )
    assert (one["before"]["texts"], one["after"]["texts"]) == (["Soft"], ["Hard"])
    assert one["before"]["read_at"] and one["after"]["read_at"]
    seen = await api.post(_ack(drift), headers=who)
    assert seen.json()["changes"] == got.json()["changes"]
    (listed,) = (await api.get(ALERTS, headers=who)).json()["data"]
    assert listed["changes"] is None and "Hard" not in str(listed)
    other = await api.get(_alert(drift), headers=as_member(jobs_db, BHARAT))
    assert other.status_code == 404 and "Hard" not in other.text


@pytest.mark.endpoint("monitoring_alerts_acknowledge", case="success")
async def test_acknowledge_is_set_once_and_keeps_the_alert_open(
    api: httpx.AsyncClient, jobs_db: JobWorld
) -> None:
    drift = _monitor_row(jobs_db, _listing(jobs_db))
    first = await api.post(_ack(drift), headers=as_member(jobs_db, OWNER))
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["lifecycle"] == "acknowledged" and body["status"] == "open"
    assert body["acknowledged_by"] == str(jobs_db.owner("acme"))
    status, at, by = _status(jobs_db, drift)
    assert status == "open" and at is not None and by == jobs_db.owner("acme")
    # a second call (another member) changes nothing
    again = await api.post(_ack(drift), headers=as_member(jobs_db, ADMIN))
    assert again.status_code == 200
    assert _status(jobs_db, drift) == (status, at, by)
    # raised again after the acknowledgement (a later transaction's DB clock): reads open
    jobs_db.conn.execute(
        "UPDATE listing_issues SET last_seen_at = now(), occurrences = occurrences + 1 "
        "WHERE id = %s",
        [drift],
    )
    read = (await api.get(_alert(drift), headers=as_member(jobs_db, OWNER))).json()
    assert read["lifecycle"] == "open" and read["reraised"] is True
    # once per raise: the re-raised alert can be acknowledged again
    again = await api.post(_ack(drift), headers=as_member(jobs_db, ADMIN))
    assert again.status_code == 200
    assert again.json()["lifecycle"] == "acknowledged" and again.json()["reraised"] is False
    assert again.json()["acknowledged_by"] == str(jobs_db.world.user(ADMIN))


async def test_an_acknowledged_adapter_alert_stays_acknowledged_across_sync_repeats(
    api: httpx.AsyncClient, jobs_db: JobWorld
) -> None:
    """Status sync repeats an open adapter row on every read (`upsert_open` moves
    `last_seen_at`); the same persisting error is not a re-raise."""
    from app.repositories.listing_issues import NewIssue
    from app.repositories.uow import tenant_uow

    listing = _listing(jobs_db)
    key = "amazon_adapter|attributes.color|MARKETPLACE_UNKNOWN_ERROR|8541"
    adapter = f.listing_issue(
        jobs_db.conn,
        jobs_db.tenant("acme"),
        listing,
        source="amazon_adapter",
        field_path="attributes.color",
        error_code="MARKETPLACE_UNKNOWN_ERROR",
        error_class="unknown",
        retry_class="user_action",
        dedupe_key=key,
    )
    acked = await api.post(_ack(adapter), headers=as_member(jobs_db, OWNER))
    assert acked.status_code == 200 and acked.json()["lifecycle"] == "acknowledged"
    row = jobs_db.conn.execute(
        "SELECT marketplace, severity, message FROM listing_issues WHERE id = %s", [adapter]
    ).fetchone()
    assert row is not None
    async with tenant_uow(jobs_db.tenant("acme")) as uow:  # the next daily sync's repeat
        _, created = await uow.listing_issues.upsert_open(
            NewIssue(
                listing_id=listing,
                marketplace=str(row[0]),
                source="amazon_adapter",
                field_path="attributes.color",
                error_code="MARKETPLACE_UNKNOWN_ERROR",
                error_class="unknown",
                retry_class="user_action",
                severity=str(row[1]),
                message=str(row[2]),
                dedupe_key=key,
            )
        )
    assert created is False
    read = (await api.get(_alert(adapter), headers=as_member(jobs_db, OWNER))).json()
    assert read["occurrences"] >= 2
    assert read["lifecycle"] == "acknowledged" and read["reraised"] is False


async def test_acknowledge_a_closed_alert_changes_nothing(
    api: httpx.AsyncClient, jobs_db: JobWorld
) -> None:
    closed = _monitor_row(
        jobs_db,
        _listing(jobs_db),
        status="resolved",
        resolution="marketplace_cleared",
        resolved_at=NOW,
    )
    got = await api.post(_ack(closed), headers=as_member(jobs_db, OWNER))
    assert got.status_code == 200
    assert got.json()["lifecycle"] == "resolved"
    assert _status(jobs_db, closed)[1] is None


async def test_a_health_row_is_not_an_alert(api: httpx.AsyncClient, jobs_db: JobWorld) -> None:
    health = f.listing_issue(
        jobs_db.conn,
        jobs_db.tenant("acme"),
        _listing(jobs_db),
        source="health",
        severity="warning",
        dedupe_key="health|content.title|HEALTH_CONTENT_WEAK|check:T01",
        error_code="HEALTH_CONTENT_WEAK",
    )
    assert (await api.get(_alert(health), headers=as_member(jobs_db, OWNER))).status_code == 404
    assert (await api.post(_ack(health), headers=as_member(jobs_db, OWNER))).status_code == 404
    assert _status(jobs_db, health)[1] is None


@pytest.mark.endpoint("monitoring_listing_timeline", case="success")
async def test_timeline_classifies_stored_pairs(api: httpx.AsyncClient, jobs_db: JobWorld) -> None:
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(
        jobs_db.conn, tenant, connected_by_user_id=jobs_db.owner("acme")
    )
    listing = _listing(jobs_db)
    base = {"title": H1, "price": H1, "status": H1}
    f.listing_snapshot(
        jobs_db.conn,
        tenant,
        account,
        seller_sku=SKU,
        listing_id=listing,
        statuses=["BUYABLE"],
        field_digests=Jsonb(base),
        normalised_errors=Jsonb([]),
        created_at=NOW - timedelta(days=1),
        fetched_at=NOW - timedelta(days=1),
    )
    f.listing_snapshot(
        jobs_db.conn,
        tenant,
        account,
        seller_sku=SKU,
        listing_id=listing,
        statuses=["DISCOVERABLE"],
        field_digests=Jsonb(base),
        normalised_errors=Jsonb([]),
        created_at=NOW - timedelta(hours=1),
        fetched_at=NOW - timedelta(hours=1),
    )
    got = await api.get(_timeline(listing), headers=as_member(jobs_db, OWNER))
    assert got.status_code == 200, got.text
    kinds = [e["kind"] for e in got.json()["data"]]
    assert kinds == ["buyable_lost"]
    assert got.json()["data"][0]["detail"] == {"from": ["BUYABLE"], "to": ["DISCOVERABLE"]}


def _live(jw: JobWorld, account: uuid.UUID, slug: str = "acme", **kw: Any) -> uuid.UUID:
    """A listing Amazon has shown, read 3 h ago, with one item and its stored read."""
    tenant = jw.tenant(slug)
    product = f.product(jw.conn, tenant)
    read = kw.pop("read", NOW - timedelta(hours=3))
    side = kw.pop("side", {})
    listing = f.listing(
        jw.conn,
        tenant,
        product,
        marketplace_account_id=account,
        live_confirmed_at=NOW - timedelta(days=9),
        last_synced_at=read,
        **kw,
    )
    item = f.listing_item(jw.conn, tenant, listing, product)
    row = jw.conn.execute("SELECT seller_sku FROM listing_items WHERE id = %s", [item]).fetchone()
    assert row is not None
    f.listing_snapshot(
        jw.conn,
        tenant,
        account,
        listing_id=listing,
        seller_sku=row[0],
        created_at=read,
        fetched_at=read,
        **{"statuses": ["BUYABLE", "DISCOVERABLE"], **side},
    )
    return listing


@pytest.mark.endpoint("monitoring_listings_list", case="success")
@pytest.mark.endpoint("monitoring_listings_list", case="wrong_tenant")
async def test_listings_answers(api: httpx.AsyncClient, jobs_db: JobWorld) -> None:
    """V2 week 2 T48: four listings, their answers, page by page; a never shown one has no line,
    and another brand sees only its own."""
    account = f.marketplace_account(jobs_db.conn, jobs_db.tenant("acme"))
    old = NOW - timedelta(days=3)
    good = _live(jobs_db, account)
    drifted = _live(jobs_db, account)
    _monitor_row(jobs_db, drifted)
    empty = _live(jobs_db, account, side={"statuses": ["DISCOVERABLE"]})
    late = _live(jobs_db, account, read=old)
    never = _listing(jobs_db)
    foreign = f.marketplace_account(jobs_db.conn, jobs_db.tenant("bharat"))
    theirs = _live(jobs_db, foreign, "bharat")
    headers = as_member(jobs_db, OWNER)
    seen: dict[str, Any] = {}
    cursor: str | None = None
    for _ in range(5):
        params: dict[str, Any] = {"limit": 1} | ({"cursor": cursor} if cursor else {})
        page = await api.get(LISTINGS, params=params, headers=headers)
        assert page.status_code == 200, page.text
        seen |= {d["listing_id"]: d["answer"] for d in page.json()["data"]}
        cursor = page.json()["page"]["next_cursor"]
        if cursor is None:
            break
    assert cursor is None
    assert {k: v["answer"] for k, v in seen.items()} == {
        str(good): "good",
        str(drifted): "needs_you",
        str(empty): "needs_you",
        str(late): "not_read_since",
    }
    assert "did not come from Kuinn" in seen[str(drifted)]["reason"]
    assert datetime.fromisoformat(seen[str(late)]["last_read_at"]) == old
    other = await api.get(LISTINGS, headers=as_member(jobs_db, BHARAT))
    assert [d["listing_id"] for d in other.json()["data"]] == [str(theirs)]
    for listing, want in ((good, seen[str(good)]), (never, None)):
        got = await api.get(f"{PREFIX}/listings/{listing}/status", headers=headers)
        assert got.status_code == 200 and got.json()["answer"] == want


async def test_a_status_has_no_answer_while_monitoring_is_off(
    api: httpx.AsyncClient, jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing = _live(jobs_db, f.marketplace_account(jobs_db.conn, jobs_db.tenant("acme")))
    _switch(monkeypatch, "off")
    got = await api.get(f"{PREFIX}/listings/{listing}/status", headers=as_member(jobs_db, OWNER))
    assert got.status_code == 200 and got.json()["answer"] is None


# ---- the switch ----


@pytest.mark.parametrize(("monitoring", "health"), [("off", "on"), ("on", "off")])
async def test_switch_off_is_501(
    api: httpx.AsyncClient,
    jobs_db: JobWorld,
    monkeypatch: pytest.MonkeyPatch,
    monitoring: str,
    health: str,
) -> None:
    drift = _monitor_row(jobs_db, _listing(jobs_db))
    _switch(monkeypatch, monitoring, health)
    headers = as_member(jobs_db, OWNER)
    assert (await api.get(ALERTS, headers=headers)).status_code == 501
    assert (await api.get(LISTINGS, headers=headers)).status_code == 501
    assert (await api.get(_alert(drift), headers=headers)).status_code == 501
    assert (await api.post(_ack(drift), headers=headers)).status_code == 501
    assert (await api.get(_timeline(uuid.uuid4()), headers=headers)).status_code == 501
    assert (await api.get(_sent(uuid.uuid4()), headers=headers)).status_code == 501
    assert _status(jobs_db, drift)[1] is None


# ---- not found, wrong tenant ----


@pytest.mark.endpoint("monitoring_alerts_get", case="not_found")
@pytest.mark.endpoint("monitoring_alerts_acknowledge", case="not_found")
@pytest.mark.endpoint("monitoring_listing_timeline", case="not_found")
@pytest.mark.endpoint("monitoring_listing_sent", case="not_found")
async def test_unknown_ids_are_404(api: httpx.AsyncClient, jobs_db: JobWorld) -> None:
    headers = as_member(jobs_db, OWNER)
    assert (await api.get(_alert(uuid.uuid4()), headers=headers)).status_code == 404
    assert (await api.post(_ack(uuid.uuid4()), headers=headers)).status_code == 404
    assert (await api.get(_timeline(uuid.uuid4()), headers=headers)).status_code == 404
    assert (await api.get(_sent(uuid.uuid4()), headers=headers)).status_code == 404


@pytest.mark.endpoint("monitoring_alerts_list", case="wrong_tenant")
@pytest.mark.endpoint("monitoring_alerts_get", case="wrong_tenant")
@pytest.mark.endpoint("monitoring_alerts_acknowledge", case="wrong_tenant")
@pytest.mark.endpoint("monitoring_listing_timeline", case="wrong_tenant")
@pytest.mark.endpoint("monitoring_listing_sent", case="wrong_tenant")
async def test_another_tenants_alerts_are_404(api: httpx.AsyncClient, jobs_db: JobWorld) -> None:
    listing = _listing(jobs_db)
    drift = _monitor_row(jobs_db, listing)
    other = as_member(jobs_db, BHARAT)
    assert (await api.get(_alert(drift), headers=other)).status_code == 404
    assert (await api.post(_ack(drift), headers=other)).status_code == 404
    assert _status(jobs_db, drift)[1] is None
    assert (await api.get(_timeline(listing), headers=other)).status_code == 404
    assert (await api.get(_sent(listing), headers=other)).status_code == 404
    listed = await api.get(ALERTS, headers=other)
    assert listed.status_code == 200 and listed.json()["data"] == []


# ---- auth ----


@pytest.mark.endpoint("monitoring_alerts_list", case="missing_auth")
@pytest.mark.endpoint("monitoring_alerts_get", case="missing_auth")
@pytest.mark.endpoint("monitoring_alerts_acknowledge", case="missing_auth")
@pytest.mark.endpoint("monitoring_listing_timeline", case="missing_auth")
@pytest.mark.endpoint("monitoring_listing_sent", case="missing_auth")
@pytest.mark.endpoint("monitoring_listings_list", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient) -> None:
    assert (await api.get(ALERTS)).status_code == 401
    assert (await api.get(_alert(uuid.uuid4()))).status_code == 401
    assert (await api.post(_ack(uuid.uuid4()))).status_code == 401
    assert (await api.get(_timeline(uuid.uuid4()))).status_code == 401
    assert (await api.get(_sent(uuid.uuid4()))).status_code == 401
    assert (await api.get(LISTINGS)).status_code == 401


@pytest.mark.endpoint("monitoring_alerts_list", case="invalid_token", variant="expired")
@pytest.mark.endpoint("monitoring_alerts_list", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("monitoring_alerts_list", case="invalid_token", variant="wrong_typ")
@pytest.mark.endpoint("monitoring_alerts_get", case="invalid_token", variant="expired")
@pytest.mark.endpoint("monitoring_alerts_get", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("monitoring_alerts_get", case="invalid_token", variant="wrong_typ")
@pytest.mark.endpoint("monitoring_alerts_acknowledge", case="invalid_token", variant="expired")
@pytest.mark.endpoint(
    "monitoring_alerts_acknowledge", case="invalid_token", variant="bad_signature"
)
@pytest.mark.endpoint("monitoring_alerts_acknowledge", case="invalid_token", variant="wrong_typ")
@pytest.mark.endpoint("monitoring_listing_timeline", case="invalid_token", variant="expired")
@pytest.mark.endpoint("monitoring_listing_sent", case="invalid_token", variant="expired")
@pytest.mark.endpoint("monitoring_listing_timeline", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("monitoring_listing_sent", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("monitoring_listing_timeline", case="invalid_token", variant="wrong_typ")
@pytest.mark.endpoint("monitoring_listing_sent", case="invalid_token", variant="wrong_typ")
@pytest.mark.endpoint("monitoring_listings_list", case="invalid_token", variant="expired")
@pytest.mark.endpoint("monitoring_listings_list", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("monitoring_listings_list", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, jobs_db: JobWorld, variant: str) -> None:
    shim = types.SimpleNamespace(world=jobs_db.world, tenant=jobs_db.tenant)
    headers = bad_token(shim, variant)  # type: ignore[arg-type]
    assert (await api.get(ALERTS, headers=headers)).status_code == 401
    assert (await api.get(_alert(uuid.uuid4()), headers=headers)).status_code == 401
    assert (await api.post(_ack(uuid.uuid4()), headers=headers)).status_code == 401
    assert (await api.get(_timeline(uuid.uuid4()), headers=headers)).status_code == 401
    assert (await api.get(_sent(uuid.uuid4()), headers=headers)).status_code == 401
    assert (await api.get(LISTINGS, headers=headers)).status_code == 401


# ---- validation ----


@pytest.mark.endpoint("monitoring_alerts_list", case="validation")
@pytest.mark.endpoint("monitoring_alerts_get", case="validation")
@pytest.mark.endpoint("monitoring_alerts_acknowledge", case="validation")
@pytest.mark.endpoint("monitoring_listing_timeline", case="validation")
@pytest.mark.endpoint("monitoring_listing_sent", case="validation")
@pytest.mark.endpoint("monitoring_listings_list", case="validation")
async def test_bad_input_is_422(api: httpx.AsyncClient, jobs_db: JobWorld) -> None:
    headers = as_member(jobs_db, OWNER)
    for params in (
        {"state": "closed"},
        {"listing_id": "nope"},
        {"limit": 0},
        {"cursor": "!"},
        {"kind": "k" * 33},
    ):
        got = await api.get(ALERTS, params=params, headers=headers)
        assert got.status_code == 422, params
        assert got.json()["error"]["type"] == "VALIDATION_FAILED"
    assert (await api.get(_alert("not-a-uuid"), headers=headers)).status_code == 422
    assert (await api.post(_ack("not-a-uuid"), headers=headers)).status_code == 422
    assert (await api.get(_timeline("not-a-uuid"), headers=headers)).status_code == 422
    assert (await api.get(_sent("not-a-uuid"), headers=headers)).status_code == 422
    assert (await api.get(LISTINGS, params={"limit": 0}, headers=headers)).status_code == 422
