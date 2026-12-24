"""W3CA-28, W3CA-29 (v2-6 T27, T32; Q13) [DB]: `POST /competitors/listings/{id}/refresh` over
HTTP, with its case matrix.

The route answers 501 unless `COMPETITORS_ENABLED` and `LISTING_HEALTH_ENABLED` are both on for
the caller's tenant. On: one `bulk_import` job about the `competitor_refresh` (entity = the
listing, `listing_id` NULL on the job) under the platform-wide `market_read` lock; a live
refresh is returned as it is; 6 h after a success and 15 min after a failure or a stop is 429
with `Retry-After`; at 3 live refreshes in the tenant the next is 429 while another tenant still
enqueues. Nothing reads Amazon here (the job does)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest

from .competitors_support import (
    OPERATOR,
    amazon_account,
    amazon_listing,
    competitors_on,
    finished,
    live,
    refreshes,
)
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .products_support import bad_bearer

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["competitors_on", "gen_world"]


def url(listing_id: uuid.UUID | str) -> str:
    return f"/api/v1/competitors/listings/{listing_id}/refresh"


async def post(
    api: httpx.AsyncClient,
    world: GenWorld,
    listing_id: uuid.UUID | str,
    *,
    email: str = OPERATOR,
    key: str | None = None,
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    return await api.post(url(listing_id), headers=headers or world.headers(email, key))


def ready(world: GenWorld, slug: str = "acme") -> uuid.UUID:
    account = amazon_account(world, slug)
    return amazon_listing(world, slug, marketplace_account_id=account)


# ---- the case matrix ----


@pytest.mark.endpoint("competitors_listing_refresh", case="success")
@pytest.mark.parametrize("email", ["owner@acme.test", OPERATOR])
async def test_success(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None, email: str
) -> None:
    listing_id = ready(gen_world)
    response = await post(api, gen_world, listing_id, email=email)
    assert response.status_code == 202, response.text
    out = response.json()
    assert out["status"] == "queued"
    assert out["poll_url"] == f"/api/v1/jobs/{out['job_id']}"
    [job] = refreshes(gen_world, listing_id)
    assert str(job["id"]) == out["job_id"]
    assert job["listing_id"] is None  # D5: the job names the listing as its entity only
    assert job["payload"]["op"] == "competitor_refresh"
    assert job["payload"]["listing_id"] == str(listing_id)
    assert job["created_by"] == gen_world.user(email)
    lock = gen_world.scalar(
        "SELECT q.lock FROM job_runs j JOIN procrastinate_jobs q"
        " ON q.id = j.queue_job_id::bigint WHERE j.id = %s",
        [out["job_id"]],
    )
    assert lock == "market_read"
    audit = gen_world.count(
        "audit_log", "action = 'competitor_refresh.requested' AND entity_id = %s", [listing_id]
    )
    assert audit == 1


async def test_a_draft_uses_the_tenants_active_amazon_account(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    account = amazon_account(gen_world)
    listing_id = amazon_listing(gen_world)  # no account yet
    response = await post(api, gen_world, listing_id)
    assert response.status_code == 202, response.text
    [job] = refreshes(gen_world, listing_id)
    assert job["payload"]["marketplace_account_id"] == str(account)


@pytest.mark.endpoint("competitors_listing_refresh", case="validation")
async def test_validation(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    response = await post(api, gen_world, "not-a-uuid")
    assert response.status_code == 422
    missing_key = gen_world.headers(OPERATOR)
    missing_key.pop("Idempotency-Key")
    response = await api.post(url(uuid.uuid4()), headers=missing_key)
    assert response.status_code == 422


async def test_a_flipkart_listing_is_422(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id = amazon_listing(gen_world, marketplace="flipkart")
    response = await post(api, gen_world, listing_id)
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"
    assert refreshes(gen_world, listing_id) == []


@pytest.mark.endpoint("competitors_listing_refresh", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await api.post(url(uuid.uuid4()), headers={"Idempotency-Key": str(uuid.uuid4())})
    assert response.status_code == 401


@pytest.mark.endpoint("competitors_listing_refresh", case="invalid_token", variant="expired")
@pytest.mark.endpoint("competitors_listing_refresh", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("competitors_listing_refresh", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    headers = {**bad_bearer(gen_world, variant), "Idempotency-Key": str(uuid.uuid4())}
    response = await post(api, gen_world, uuid.uuid4(), headers=headers)
    assert response.status_code == 401


@pytest.mark.endpoint("competitors_listing_refresh", case="wrong_role")
async def test_wrong_role(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id = ready(gen_world)
    response = await post(api, gen_world, listing_id, email="reviewer@acme.test")
    assert response.status_code == 403
    assert response.json()["error"]["type"] == "PERMISSION_DENIED"
    assert refreshes(gen_world, listing_id) == []


@pytest.mark.endpoint("competitors_listing_refresh", case="not_found")
async def test_not_found(api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None) -> None:
    response = await post(api, gen_world, uuid.uuid4())
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"


@pytest.mark.endpoint("competitors_listing_refresh", case="wrong_tenant")
async def test_wrong_tenant(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id = ready(gen_world)
    foreign = await post(api, gen_world, listing_id, email="operator@bharat.test")
    missing = await post(api, gen_world, uuid.uuid4(), email="operator@bharat.test")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["error"]["message"] == missing.json()["error"]["message"]
    assert refreshes(gen_world, listing_id) == []


@pytest.mark.endpoint("competitors_listing_refresh", case="conflict")
async def test_conflicts(api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None) -> None:
    listing_id = ready(gen_world)
    key = str(uuid.uuid4())
    first = await post(api, gen_world, listing_id, key=key)
    assert first.status_code == 202
    again = await post(api, gen_world, listing_id, key=key)
    assert again.status_code == 202 and again.json() == first.json()
    other = await post(api, gen_world, ready(gen_world), key=key)
    assert other.status_code == 409
    assert other.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"
    # an account that must reconnect
    amazon_account(gen_world, status="needs_reconnect")
    stuck = amazon_listing(gen_world)
    response = await post(api, gen_world, stuck)
    assert response.status_code == 409
    assert response.json()["error"]["type"] == "AUTH_EXPIRED"
    assert refreshes(gen_world, stuck) == []


# ---- the switches ----


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"LISTING_HEALTH_ENABLED": "on"},
        {"COMPETITORS_ENABLED": "on"},
        {"LISTING_HEALTH_ENABLED": "on", "COMPETITORS_ENABLED": "off"},
    ],
)
async def test_switch_off_is_501_with_no_job_and_no_audit(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
) -> None:
    from app.core.config import get_settings

    for name in ("LISTING_HEALTH_ENABLED", "COMPETITORS_ENABLED"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    listing_id = ready(gen_world)
    response = await post(api, gen_world, listing_id)
    get_settings.cache_clear()
    assert response.status_code == 501
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
    assert refreshes(gen_world, listing_id) == []
    assert gen_world.count("audit_log", "action = 'competitor_refresh.requested'") == 0


# ---- one live refresh per listing ----


async def test_a_new_key_while_one_is_live_returns_the_live_job(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id = ready(gen_world)
    first = await post(api, gen_world, listing_id)
    second = await post(api, gen_world, listing_id)
    assert first.status_code == second.status_code == 202
    assert second.json()["job_id"] == first.json()["job_id"]
    assert len(refreshes(gen_world, listing_id)) == 1


async def test_two_requests_at_once_make_one_job(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    """Guard-must-fail: drop the advisory locks and both find no live job, so two are queued."""
    listing_id = ready(gen_world)
    a, b = await asyncio.gather(post(api, gen_world, listing_id), post(api, gen_world, listing_id))
    assert a.status_code == b.status_code == 202
    assert a.json()["job_id"] == b.json()["job_id"]
    assert len(refreshes(gen_world, listing_id)) == 1


# ---- the cooldowns (Q13) ----


def _retry_after(response: httpx.Response) -> int:
    assert response.status_code == 429, response.text
    assert response.json()["error"]["type"] == "RATE_LIMITED"
    return int(response.headers["Retry-After"])


async def test_an_hour_after_a_success_is_429_for_about_five_hours(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    """Guard-must-fail: drop the success cooldown and this is a 202."""
    listing_id = ready(gen_world)
    finished(gen_world, listing_id, "succeeded", timedelta(hours=1))
    retry_after = _retry_after(await post(api, gen_world, listing_id))
    assert 4 * 3600 < retry_after <= 5 * 3600 + 1
    assert len(refreshes(gen_world, listing_id)) == 1  # only the finished one


async def test_six_hours_after_a_success_is_202(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id = ready(gen_world)
    finished(gen_world, listing_id, "succeeded", timedelta(hours=6, seconds=1))
    assert (await post(api, gen_world, listing_id)).status_code == 202


@pytest.mark.parametrize(
    ("status", "stopped"),
    [
        ("failed", None),
        ("dead_letter", None),
        ("succeeded", "no_item"),
        ("succeeded", "switch_off"),
    ],
)
async def test_ten_minutes_after_a_failure_or_a_stop_is_429(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    competitors_on: None,
    status: str,
    stopped: str | None,
) -> None:
    """Guard-must-fail: drop the failure cooldown and this is a 202."""
    listing_id = ready(gen_world)
    finished(gen_world, listing_id, status, timedelta(minutes=10), stopped=stopped)
    retry_after = _retry_after(await post(api, gen_world, listing_id))
    assert 4 * 60 < retry_after <= 5 * 60 + 1


@pytest.mark.parametrize(("status", "stopped"), [("failed", None), ("succeeded", "no_item")])
async def test_sixteen_minutes_after_a_failure_or_a_stop_is_202(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    competitors_on: None,
    status: str,
    stopped: str | None,
) -> None:
    listing_id = ready(gen_world)
    finished(gen_world, listing_id, status, timedelta(minutes=16), stopped=stopped)
    assert (await post(api, gen_world, listing_id)).status_code == 202


@pytest.mark.parametrize(
    "result",
    [{"pricing": "role_missing", "partial": False}, {"pricing": "partial", "partial": True}],
)
@pytest.mark.parametrize(("minutes", "status"), [(10, 429), (16, 202)])
async def test_an_incomplete_refresh_waits_minutes_not_hours(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    competitors_on: None,
    result: dict[str, Any],
    minutes: int,
    status: int,
) -> None:
    """Guard-must-fail: count it as a whole success and 16 minutes later is still a 429, so a
    seller who connected Amazon again could not refresh for 6 hours."""
    listing_id = ready(gen_world)
    finished(gen_world, listing_id, "succeeded", timedelta(minutes=minutes), result=result)
    response = await post(api, gen_world, listing_id)
    assert response.status_code == status, response.text
    if status == 429:
        assert _retry_after(response) <= 5 * 60 + 1


async def test_a_whole_refresh_still_waits_six_hours(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id = ready(gen_world)
    whole = {"pricing": "ok", "partial": False}
    finished(gen_world, listing_id, "succeeded", timedelta(minutes=16), result=whole)
    assert _retry_after(await post(api, gen_world, listing_id)) > 5 * 3600


async def test_a_cancelled_refresh_starts_no_wait(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    """Only a queued refresh can be cancelled, so it read nothing: the next one is admitted."""
    listing_id = ready(gen_world)
    first = await post(api, gen_world, listing_id)
    cancelled = await api.post(
        f"/api/v1/jobs/{first.json()['job_id']}/cancel", headers=gen_world.headers(OPERATOR)
    )
    assert cancelled.status_code == 200, cancelled.text
    second = await post(api, gen_world, listing_id)
    assert second.status_code == 202, second.text
    assert second.json()["job_id"] != first.json()["job_id"]


async def test_another_listings_refresh_never_cools_this_one(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    listing_id = ready(gen_world)
    finished(gen_world, ready(gen_world), "succeeded", timedelta(hours=1))
    assert (await post(api, gen_world, listing_id)).status_code == 202


# ---- the tenant cap (Q13: 3 live refreshes) ----


async def test_a_4th_live_refresh_is_429_while_another_tenant_enqueues(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    """Guard-must-fail: drop the tenant cap and acme's 4th is admitted."""
    for _ in range(3):
        live(gen_world)
    listing_id = ready(gen_world)
    retry_after = _retry_after(await post(api, gen_world, listing_id))
    assert retry_after >= 1
    assert refreshes(gen_world, listing_id) == []
    theirs = ready(gen_world, "bharat")
    response = await post(api, gen_world, theirs, email="operator@bharat.test")
    assert response.status_code == 202, response.text


async def test_finished_refreshes_do_not_count_toward_the_cap(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    for _ in range(3):
        finished(gen_world, uuid.uuid4(), "succeeded", timedelta(hours=1))
    assert (await post(api, gen_world, ready(gen_world))).status_code == 202


async def test_concurrent_requests_on_listings_stop_at_the_cap(
    api: httpx.AsyncClient, gen_world: GenWorld, competitors_on: None
) -> None:
    """The tenant lock serialises the count: 4 requests at once on 4 listings make exactly 3."""
    listings = [ready(gen_world) for _ in range(4)]
    answers: list[Any] = await asyncio.gather(*(post(api, gen_world, x) for x in listings))
    statuses = sorted(r.status_code for r in answers)
    assert statuses == [202, 202, 202, 429]
    made = sum(len(refreshes(gen_world, x)) for x in listings)
    assert made == 3
