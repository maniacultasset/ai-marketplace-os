"""SI9 T6 (AC4, AC5, AC7; D3; CP-D7, CP-D9): a published listing the marketplace reads as on the
marketplace but not buyable stays `published/inactive`, gets its url and id, keeps being
re-checked (bounded gaps, then daily, never exhausted) and turns live on a later buyable read. So does one it
does not sell because a field has an ERROR issue: the seller acts next, and Kuinn keeps reading."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, approved, pub, publish_and_run, run_job
from .review_support import OPERATOR
from .test_status_sync_issues import _error

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub"]


def _sku(pub: PubWorld, listing_id: uuid.UUID) -> str:
    return str(
        pub.scalar("SELECT seller_sku FROM listing_items WHERE listing_id = %s", [listing_id])
    )


async def _sync(pub: PubWorld, listing_id: uuid.UUID) -> Any:
    from app.workers.periodic import schedule_status_sync

    pub.conn.execute(
        "UPDATE listings SET next_sync_at = now() - interval '1 second' WHERE id = %s",
        [listing_id],
    )
    assert await schedule_status_sync() >= 1
    job = pub.scalar(
        "SELECT id FROM job_runs WHERE listing_id = %s AND kind = 'listing_status_sync' "
        "AND status = 'queued'",
        [listing_id],
    )
    assert job is not None
    await run_job(job)
    return job


def _gap(pub: PubWorld, listing_id: uuid.UUID) -> timedelta:
    value = pub.scalar("SELECT next_sync_at - now() FROM listings WHERE id = %s", [listing_id])
    assert isinstance(value, timedelta)
    return value


async def _not_buyable(api: httpx.AsyncClient, pub: PubWorld) -> Any:
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    pub.fake.read_states[_sku(pub, made.listing_id)] = "not_buyable"
    await _sync(pub, made.listing_id)
    return made


async def test_not_buyable_stays_published(api: httpx.AsyncClient, pub: PubWorld) -> None:
    made = await _not_buyable(api, pub)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["status_reason"], row["marketplace_state"]) == (
        "published",
        None,
        "inactive",
    )
    assert row["external_id"] and str(row["live_url"]).startswith("https://")
    assert row["live_confirmed_at"] is None and row["live_version_id"] is None
    assert row["next_sync_at"] is not None and row["sync_poll_count"] == 1
    assert row["last_event"] == "sync"
    items = pub.rows(
        "SELECT marketplace_state, external_id, live_url, live_version_id FROM listing_items "
        "WHERE listing_id = %s",
        [made.listing_id],
    )
    assert [(i[0], bool(i[1]), str(i[2]).startswith("https://"), i[3]) for i in items] == [
        ("inactive", True, True, None)
    ]
    (sub,) = pub.submissions(made.listing_id)
    assert sub["outcome"] == "accepted"


async def test_not_buyable_never_exhausts_then_daily(api: httpx.AsyncClient, pub: PubWorld) -> None:
    made = await _not_buyable(api, pub)
    for _ in range(10):
        await _sync(pub, made.listing_id)
        row = pub.listing(made.listing_id)
        assert (row["status"], row["marketplace_state"]) == ("published", "inactive")
    assert pub.listing(made.listing_id)["sync_poll_count"] == 9
    assert timedelta(hours=23) < _gap(pub, made.listing_id) <= timedelta(hours=25)  # + jitter
    (sub,) = pub.submissions(made.listing_id)
    assert sub["outcome"] == "accepted"


async def test_not_buyable_then_buyable_goes_live(api: httpx.AsyncClient, pub: PubWorld) -> None:
    made = await _not_buyable(api, pub)
    pub.fake.read_states[_sku(pub, made.listing_id)] = "live"
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"], row["live_version_id"]) == (
        "published",
        "live",
        made.version_id,
    )
    assert row["live_confirmed_at"] is not None
    (sub,) = pub.submissions(made.listing_id)
    assert sub["outcome"] == "live"


async def test_resync_same_state_writes_only_the_schedule(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await _not_buyable(api, pub)
    before = pub.listing(made.listing_id)
    await _sync(pub, made.listing_id)
    after = pub.listing(made.listing_id)
    assert after["last_event_at"] == before["last_event_at"]
    assert (after["marketplace_state"], after["live_url"], after["external_id"]) == (
        before["marketplace_state"],
        before["live_url"],
        before["external_id"],
    )
    assert after["sync_poll_count"] == before["sync_poll_count"] + 1


async def test_dead_letter_on_not_buyable_reschedules(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    from app.adapters.base import MarketplaceUnavailable
    from app.workers.periodic import schedule_status_sync
    from mkos_schemas.errors import ErrorReport

    made = await _not_buyable(api, pub)
    pub.conn.execute("UPDATE listings SET sync_poll_count = 9 WHERE id = %s", [made.listing_id])

    async def down(*a: Any, **k: Any) -> Any:
        raise MarketplaceUnavailable(ErrorReport(status="failed"))

    pub.fake.get_listing = down
    pub.conn.execute(
        "UPDATE listings SET next_sync_at = now() - interval '1 second' WHERE id = %s",
        [made.listing_id],
    )
    await schedule_status_sync()
    job = pub.scalar(
        "SELECT id FROM job_runs WHERE listing_id = %s AND kind = 'listing_status_sync' "
        "AND status = 'queued'",
        [made.listing_id],
    )
    for _ in range(3):
        try:
            await run_job(job)
        except Exception as exc:
            assert type(exc).__name__ == "RetryLater"
    assert pub.job(job)["status"] == "dead_letter"
    row = pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"], row["sync_poll_count"]) == (
        "published",
        "inactive",
        9,
    )
    assert timedelta(hours=23) < _gap(pub, made.listing_id) <= timedelta(hours=25)  # + jitter


async def test_refresh_status_and_external_id_on_get(api: httpx.AsyncClient, pub: PubWorld) -> None:
    made = await _not_buyable(api, pub)
    url = f"/api/v1/listings/{made.listing_id}/refresh-status"
    first = await api.post(url, headers=pub.world.headers(OPERATOR))
    assert first.status_code == 202, first.text
    await run_job(uuid.UUID(first.json()["job_id"]))
    assert pub.listing(made.listing_id)["marketplace_state"] == "inactive"
    second = await api.post(url, headers=pub.world.headers(OPERATOR))
    assert second.status_code == 429, second.text
    got = await api.get(f"/api/v1/listings/{made.listing_id}", headers=pub.world.headers(OPERATOR))
    body = got.json()
    assert (body["status"], body["marketplace_state"]) == ("published", "inactive")
    assert body["external_id"] == pub.listing(made.listing_id)["external_id"]
    assert body["live_url"].startswith("https://")


async def test_not_buyable_at_nine_then_processing_waits(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await _not_buyable(api, pub)
    pub.conn.execute("UPDATE listings SET sync_poll_count = 9 WHERE id = %s", [made.listing_id])
    pub.fake.read_states[_sku(pub, made.listing_id)] = "processing"
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["status_reason"], row["sync_poll_count"]) == ("published", None, 9)
    assert row["next_sync_at"] is not None


def _field_error(
    pub: PubWorld, monkeypatch: pytest.MonkeyPatch, sku: str, *, asin: str | None = "B0FIELD001"
) -> None:
    """The marketplace has the listing, does not sell it and has an ERROR on its title (what the
    Amazon reader answers: `partially_live`, `not_buyable`)."""
    from app.adapters.error_map import ListingRead
    from mkos_schemas.publish import FieldResult

    real = pub.fake.get_listing

    async def get_listing(
        seller_sku: str, *, listing_id: uuid.UUID | None = None, with_snapshot: bool = False
    ) -> Any:
        got = await real(seller_sku, listing_id=listing_id, with_snapshot=with_snapshot)
        if seller_sku != sku:
            return got
        error = _error("content.title")
        fields = [f for f in got.fields if f.field != "content.title"]
        fields.append(FieldResult(field="content.title", status="failed", error=error))
        return ListingRead.model_validate(
            {
                **got.model_dump(),
                "external_id": asin,
                "status": "partially_published",
                "marketplace_state": "partially_live",
                "fields": [f.model_dump() for f in fields],
                "errors": [error.model_dump()],
                "not_buyable": True,
            }
        )

    monkeypatch.setattr(pub.fake, "get_listing", get_listing)


def _open_titles(pub: PubWorld, listing_id: uuid.UUID) -> int:
    return int(
        pub.scalar(
            "SELECT count(*) FROM listing_issues WHERE listing_id = %s AND status = 'open' "
            "AND severity = 'error' AND field_path = 'content.title'",
            [listing_id],
        )
    )


@pytest.mark.parametrize("asin", ["B0FIELD001", None])
async def test_field_error_and_not_buyable_needs_the_seller(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch, asin: str | None
) -> None:
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    # Amazon's accept names no id (the fake's does), so a read is what brings the first one
    pub.conn.execute("SET session_replication_role = replica")
    pub.conn.execute(
        "UPDATE listing_items SET external_id = NULL WHERE listing_id = %s", [made.listing_id]
    )
    pub.conn.execute("UPDATE listings SET external_id = NULL WHERE id = %s", [made.listing_id])
    pub.conn.execute("SET session_replication_role = origin")
    _field_error(pub, monkeypatch, _sku(pub, made.listing_id), asin=asin)
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["status_reason"], row["marketplace_state"]) == (
        "published",
        None,
        "inactive",
    )
    assert row["next_sync_at"] is not None and row["sync_poll_count"] == 1
    assert row["live_confirmed_at"] is None and row["live_version_id"] is None
    assert (row["external_id"], bool(row["live_url"])) == (asin, asin is not None)
    assert pub.scalar(
        "SELECT display_status FROM listing_status_display WHERE listing_id = %s",
        [made.listing_id],
    ) == ("human_action_required")
    assert _open_titles(pub, made.listing_id) == 1
    (sub,) = pub.submissions(made.listing_id)
    assert sub["outcome"] == "accepted"


@pytest.mark.parametrize("polls", [8, 9])
async def test_live_then_field_error_is_read_again_and_goes_live(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch, polls: int
) -> None:
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    sku = _sku(pub, made.listing_id)
    pub.fake.read_states[sku] = "live"
    await _sync(pub, made.listing_id)
    pub.conn.execute(
        "UPDATE listings SET sync_poll_count = %s WHERE id = %s", [polls, made.listing_id]
    )
    with monkeypatch.context() as broken:
        _field_error(pub, broken, sku)
        for _ in range(2):  # the second read too: never exhausted
            await _sync(pub, made.listing_id)
            row = pub.listing(made.listing_id)
            assert (row["status"], row["status_reason"], row["marketplace_state"]) == (
                "published",
                None,
                "inactive",
            )
            assert timedelta(hours=23) < _gap(pub, made.listing_id) <= timedelta(hours=25)
        assert _open_titles(pub, made.listing_id) == 1
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"]) == ("published", "live")
    assert _open_titles(pub, made.listing_id) == 0


async def test_field_error_on_a_partly_sent_listing_allows_no_second_send(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`failed/publish_partial`: the read moves no marketplace state, so it is no reason to send
    the refused version again (`publish_rules.choose_justification`)."""
    from mkos_schemas.codes import ErrorCode

    made = await approved(pub)
    pub.fake.set_fail_fields(
        {"content.title": ("90220", "Bad title.", ErrorCode.VALUE_NOT_ALLOWED)}
    )
    await publish_and_run(api, pub, made)
    before = pub.listing(made.listing_id)
    assert (before["status"], before["status_reason"]) == ("failed", "publish_partial")
    _field_error(pub, monkeypatch, _sku(pub, made.listing_id))
    await _sync(pub, made.listing_id)
    after = pub.listing(made.listing_id)
    for name in ("status", "status_reason", "marketplace_state", "marketplace_state_changed_at"):
        assert after[name] == before[name], name


def _amazon_reads(pub: PubWorld, monkeypatch: pytest.MonkeyPatch, sku: str, category: str) -> Any:
    """The listing read by the real Amazon reader, over the fake SP-API's stored copy of `sku`."""
    from tests.adapters.amazon_support import SELLER, amazon_adapter, template
    from tests.support.fake_marketplace import build_fake

    app = build_fake()
    app.state.fake.spapi_items[(SELLER, sku)] = {
        "productType": template(category).product_type,
        "attributes": {"item_name": [{"value": "Kurta"}]},
        "issues": [],
    }
    monkeypatch.setattr(pub.fake, "get_listing", amazon_adapter(app).get_listing)
    return app.state.fake


@pytest.mark.parametrize(
    ("action", "mode"),
    [
        pytest.param(
            "LISTING_SUPPRESSED",
            "discoverable",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="an error on the whole listing is a refusal, and a look at a refused "
                "listing never moves its status",
            ),
        ),
        ("SEARCH_SUPPRESSED", "buyable_only"),
        (None, "inactive"),
    ],
    ids=["stopped", "hidden", "no_offer"],
)
async def test_live_then_suppressed_then_restored_is_live_again(
    api: httpx.AsyncClient,
    pub: PubWorld,
    monkeypatch: pytest.MonkeyPatch,
    action: str | None,
    mode: str,
) -> None:
    """Amazon stops a live listing and later puts it back: Kuinn keeps reading it, and the read
    that finds it for sale makes it live again, with no refusal left open."""
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    sku = _sku(pub, made.listing_id)
    amazon = _amazon_reads(pub, monkeypatch, sku, pub.listing(made.listing_id)["category"])
    amazon.spapi_get[sku] = "buyable"
    await _sync(pub, made.listing_id)
    assert pub.listing(made.listing_id)["marketplace_state"] == "live"

    amazon.spapi_get[sku] = mode
    if action is not None:
        amazon.spapi_enforcement[sku] = {"action": action}
    await _sync(pub, made.listing_id)
    if mode != "discoverable":
        assert (
            timedelta(0) < _gap(pub, made.listing_id) < timedelta(hours=26)
        )  # read again by itself

    amazon.spapi_get[sku] = "buyable"
    amazon.spapi_enforcement.clear()
    await _sync(pub, made.listing_id)
    row = pub.listing(made.listing_id)
    assert (row["status"], row["marketplace_state"]) == ("published", "live")
    open_errors = pub.scalar(
        "SELECT count(*) FROM listing_issues WHERE listing_id = %s AND status = 'open' "
        "AND severity = 'error'",
        [made.listing_id],
    )
    assert open_errors == 0
