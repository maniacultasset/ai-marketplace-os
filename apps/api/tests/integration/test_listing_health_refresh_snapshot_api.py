"""W1 audit P0-3: the staff snapshot refresh over HTTP with real auth, as app_rw.

`POST /listing-health/listings/{listing_id}/refresh-snapshot` (platform admins, in the caller's
own tenant; Idempotency-Key):
1. a published listing with a stored snapshot: 202 with one queued `manual` scan of that
   snapshot; running the queued job reads the live listing first (the scan lane's snapshot
   reader double), records a `scan_refresh` row and scans it (one `health_scan.snapshot_read`
   line, `read` and `inserted`);
2. the same key replays the same body and queues nothing; the same key on another listing is
   409 `IDEMPOTENCY_KEY_REUSED`; a new key while that scan is still queued returns the same scan;
3. a listing the marketplace removed (blocked by the status sync) is read again too; any other
   listing that is not published, or published with no snapshot, is 409
   `INVALID_STATUS_TRANSITION` with no job;
4. 401 without or with a bad token; 403 for a member who is not a platform admin (an owner);
   422 for a malformed id; 404 for a missing or another tenant's listing, with no job;
5. 501 while Listing Health is off for the caller's tenant or the fresh read is switched off.
"""

from __future__ import annotations

import types
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from app.workers.snapshot_reader import set_snapshot_reader_factory
from structlog.testing import capture_logs

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .health_support import live_snapshot, seed_defs, switch
from .jobs_support import bad_token
from .review_support import run_job
from .test_health_scan_refresh_db import LiveReads, _publish, _remove

__all__ = ["gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

STAFF = "operator@acme.test"  # made a platform admin below
OWNER = "owner@acme.test"  # holds every tenant action, but is not staff


def _url(listing: uuid.UUID | str) -> str:
    return f"/api/v1/listing-health/listings/{listing}/refresh-snapshot"


@pytest.fixture
def staff(gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch) -> GenWorld:
    gen_world.conn.execute("UPDATE users SET is_platform_admin = true WHERE email = %s", [STAFF])
    switch(monkeypatch)
    return gen_world


@pytest.fixture
def live() -> Iterator[LiveReads]:
    reads = LiveReads()

    async def factory(_tenant: uuid.UUID, _account: uuid.UUID) -> Any:
        return reads

    set_snapshot_reader_factory(factory)
    yield reads
    set_snapshot_reader_factory(None)


def _account(world: GenWorld, slug: str = "acme") -> uuid.UUID:
    tenant = world.tenant(slug)
    found = world.scalar(
        "SELECT id FROM marketplace_accounts WHERE tenant_id = %s AND marketplace = 'amazon'"
        " AND status <> 'revoked' LIMIT 1",
        [tenant],
    )
    return found or f.marketplace_account(
        world.conn, tenant, connected_by_user_id=world.user(f"owner@{slug}.test")
    )


def _published(world: GenWorld, slug: str = "acme") -> tuple[uuid.UUID, uuid.UUID]:
    tenant = world.tenant(slug)
    category = seed_defs(world.conn)
    listing, snapshot = live_snapshot(
        world.conn, tenant, category=category, account=_account(world, slug)
    )
    _publish(world.conn, tenant, listing)
    return listing, snapshot


def _jobs(world: GenWorld, slug: str = "acme") -> int:
    return world.count("job_runs", "tenant_id = %s AND kind = 'health_scan'", [world.tenant(slug)])


async def _post(
    api: httpx.AsyncClient,
    world: GenWorld,
    listing: uuid.UUID | str,
    email: str = STAFF,
    key: str | None = None,
) -> httpx.Response:
    return await api.post(_url(listing), headers=world.headers(email, key))


@pytest.mark.endpoint("listing_health_listings_refresh_snapshot", case="success")
async def test_refresh_queues_a_scan_that_reads_the_live_listing(
    api: httpx.AsyncClient, staff: GenWorld, live: LiveReads
) -> None:
    listing, stored = _published(staff)
    response = await _post(api, staff, listing)
    assert response.status_code == 202, response.text
    body = response.json()
    assert (body["status"], body["reason"], body["snapshot_id"]) == (
        "queued",
        "manual",
        str(stored),
    )
    assert _jobs(staff) == 1
    job = staff.scalar(
        "SELECT id FROM job_runs WHERE kind = 'health_scan' AND entity_id = %s", [body["id"]]
    )
    with capture_logs() as logs:
        await run_job(job)
    assert live.reads != []
    origins = [
        r[0]
        for r in staff.conn.execute(
            "SELECT origin FROM listing_snapshots WHERE listing_id = %s ORDER BY fetched_at",
            [listing],
        ).fetchall()
    ]
    assert origins == ["status_sync", "scan_refresh"]
    (line,) = [e for e in logs if e["event"] == "health_scan.snapshot_read"]
    assert (line["outcome"], line["write"], line["requested_snapshot_id"]) == (
        "read",
        "inserted",
        str(stored),
    )
    status = staff.scalar("SELECT status FROM health_scans WHERE id = %s", [body["id"]])
    assert status == "succeeded"


async def test_refresh_of_a_listing_the_marketplace_removed_reads_it_again(
    api: httpx.AsyncClient, staff: GenWorld, live: LiveReads
) -> None:
    """The status sync blocked it; staff can still ask, and the scan says that it is gone."""
    listing, _ = _published(staff)
    _remove(staff.conn, listing)
    live.gone = True
    response = await _post(api, staff, listing)
    assert response.status_code == 202, response.text
    scan = response.json()["id"]
    await run_job(
        staff.scalar(
            "SELECT id FROM job_runs WHERE kind = 'health_scan' AND entity_id = %s", [scan]
        )
    )
    assert len(live.reads) == 1
    assert staff.scalar("SELECT band FROM health_scans WHERE id = %s", [scan]) == "critical"


@pytest.mark.endpoint("listing_health_listings_refresh_snapshot", case="conflict")
async def test_refresh_replay_key_reuse_and_a_live_scan(
    api: httpx.AsyncClient, staff: GenWorld
) -> None:
    listing, _ = _published(staff)
    other, _ = _published(staff)
    key = f"refresh-{uuid.uuid4()}"
    first = await _post(api, staff, listing, key=key)
    again = await _post(api, staff, listing, key=key)
    assert first.status_code == again.status_code == 202
    assert again.json() == first.json() and _jobs(staff) == 1
    reused = await _post(api, staff, other, key=key)
    assert reused.status_code == 409
    assert reused.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"
    # a new key while the first scan is still queued: the same scan, no second job
    live_one = await _post(api, staff, listing)
    assert live_one.status_code == 202 and live_one.json()["id"] == first.json()["id"]
    assert _jobs(staff) == 1


async def test_refresh_of_a_listing_not_published_or_never_read_is_409(
    api: httpx.AsyncClient, staff: GenWorld
) -> None:
    tenant = staff.tenant("acme")
    category = seed_defs(staff.conn)
    account = _account(staff)
    # `created`, not published
    draft, _ = live_snapshot(staff.conn, tenant, category=category, account=account)
    never_read = f.listing(staff.conn, tenant, category=category, marketplace_account_id=account)
    _publish(staff.conn, tenant, never_read)  # published, but no snapshot stored yet
    for listing in (draft, never_read):
        response = await _post(api, staff, listing)
        assert response.status_code == 409, response.text
        assert response.json()["error"]["type"] == "INVALID_STATUS_TRANSITION"
    assert _jobs(staff) == 0


@pytest.mark.endpoint("listing_health_listings_refresh_snapshot", case="missing_auth")
async def test_refresh_missing_auth(api: httpx.AsyncClient, staff: GenWorld) -> None:
    response = await api.post(_url(uuid.uuid4()), headers={"Idempotency-Key": "k-1"})
    assert response.status_code == 401


@pytest.mark.endpoint(
    "listing_health_listings_refresh_snapshot", case="invalid_token", variant="expired"
)
@pytest.mark.endpoint(
    "listing_health_listings_refresh_snapshot", case="invalid_token", variant="bad_signature"
)
@pytest.mark.endpoint(
    "listing_health_listings_refresh_snapshot", case="invalid_token", variant="wrong_typ"
)
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_refresh_invalid_token(api: httpx.AsyncClient, staff: GenWorld, variant: str) -> None:
    shim = types.SimpleNamespace(world=staff, tenant=staff.tenant)
    headers = {**bad_token(shim, variant), "Idempotency-Key": "k-2"}  # type: ignore[arg-type]
    response = await api.post(_url(uuid.uuid4()), headers=headers)
    assert response.status_code == 401


@pytest.mark.endpoint("listing_health_listings_refresh_snapshot", case="wrong_role")
async def test_refresh_by_an_owner_who_is_not_staff_is_403(
    api: httpx.AsyncClient, staff: GenWorld
) -> None:
    listing, _ = _published(staff)
    response = await _post(api, staff, listing, email=OWNER)
    assert response.status_code == 403
    assert response.json()["error"]["type"] == "PERMISSION_DENIED"
    assert _jobs(staff) == 0


@pytest.mark.endpoint("listing_health_listings_refresh_snapshot", case="validation")
async def test_refresh_bad_id_or_no_key_is_422(api: httpx.AsyncClient, staff: GenWorld) -> None:
    bad = await _post(api, staff, "not-a-uuid")
    assert bad.status_code == 422
    headers = staff.headers(STAFF)
    headers.pop("Idempotency-Key")
    no_key = await api.post(_url(uuid.uuid4()), headers=headers)
    assert no_key.status_code == 422
    assert _jobs(staff) == 0


@pytest.mark.endpoint("listing_health_listings_refresh_snapshot", case="not_found")
async def test_refresh_missing_listing_is_404(api: httpx.AsyncClient, staff: GenWorld) -> None:
    response = await _post(api, staff, uuid.uuid4())
    assert response.status_code == 404 and _jobs(staff) == 0


@pytest.mark.endpoint("listing_health_listings_refresh_snapshot", case="wrong_tenant")
async def test_refresh_another_tenants_listing_is_404_with_no_job(
    api: httpx.AsyncClient, staff: GenWorld
) -> None:
    foreign, _ = _published(staff, "bharat")
    response = await _post(api, staff, foreign)
    assert response.status_code == 404
    assert response.json()["error"]["type"] == "NOT_FOUND"
    assert _jobs(staff) == 0 and _jobs(staff, "bharat") == 0


@pytest.mark.parametrize("closed", ["listing_health_off", "fresh_read_off"])
async def test_refresh_is_501_while_switched_off(
    api: httpx.AsyncClient, staff: GenWorld, monkeypatch: pytest.MonkeyPatch, closed: str
) -> None:
    import app.api.v1.routers.listing_health as routes

    if closed == "listing_health_off":
        switch(monkeypatch, "off")
    else:
        settings = switch(monkeypatch).model_copy(update={"health_scan_fresh_read_enabled": False})
        monkeypatch.setattr(routes, "get_settings", lambda: settings)
    listing, _ = _published(staff)
    response = await _post(api, staff, listing)
    assert response.status_code == 501
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
    assert _jobs(staff) == 0
