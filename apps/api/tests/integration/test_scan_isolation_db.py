"""V2 Week 1 item 7 (DOC 2.9 capacity, M4-02; V2-0046-DESIGN section 6), as app_rw: scans and
drafting have separate budgets, separate rate buckets and separate worker slots.

- A scan does not consume drafting budget: a `health_scan` reservation and the runs of a
  `health_scan` job stay out of `tenant_state`; a job-less run, and a `health` run inside a
  `listing_generate` job (the creation gate), still count; a scan is claimed while the brand's
  drafting cap is used up; queued scans leave the bulk draft allowance as it was.
- 100 scans fit a fresh day (M4-02): 100 claims in a row are admitted and the 101st is refused
  `scan_tenant`; a 100-target request is 202 with 100 jobs on `scan` and the drafting day
  unchanged, and a generation is still admitted after it.
- Drafting does not consume scan budget: a generation's reservation and runs stay out of
  `health_scan_spend`; a generation is claimed while the brand's scan budget is used up.
- Scan cap refusal: past the brand's scan budget a scan request is 429 `BUDGET_EXCEEDED` with
  the scan message and no job, even with drafting room; the claim refuses `scan_tenant`. A brand
  cap override of 0 (its AI switched off) refuses scans too, at the API and at the claim. Past
  the platform cap a scan request is 429 with the platform message and no job.
- The budget alert reads the drafting split too (`rollup.spend_today` = `tenant_state`).
- A scan job lands on the `scan` queue; the scan lane of `open_adapter` counts in
  `mkt:amazon:<account>:scan:get`, refuses a write (typed, NOT_IMPLEMENTED) before sending, and
  has no Flipkart lane (nothing unsealed or sent).
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from . import factories as f
from .auth_support import audit_rows
from .conftest import LOCAL_HOSTS, Conn
from .generation_support import GenWorld, gen_world
from .jobs_support import JobWorld, claim_job, insert_job, jobs_db
from .marketplace_support import MktWorld, connected_account, mapi, mkt

__all__ = ["gen_world", "jobs_db", "mapi", "mkt"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

URL = "/api/v1/listing-health/scans"
FAKE_SPAPI = "http://127.0.0.1:4020"
FK_API = "http://127.0.0.1:4020/flipkart/sellers"


def _now() -> datetime:
    return datetime.now(UTC)


def _scan_job(conn: Conn, tenant: uuid.UUID, **columns: Any) -> uuid.UUID:
    return insert_job(
        conn,
        tenant,
        kind="health_scan",
        entity_type="health_scan",
        payload_json={"scan_id": str(uuid.uuid4()), "snapshot_id": str(uuid.uuid4()),
                      "reason": "manual"},
        **columns,
    )  # fmt: skip


def _generate_job(conn: Conn, tenant: uuid.UUID, **columns: Any) -> uuid.UUID:
    listing = f.listing(conn, tenant)
    return insert_job(
        conn, tenant, kind="listing_generate", entity_type="listing", entity_id=listing,
        listing_id=listing, **columns,
    )  # fmt: skip


def _spent_scan(conn: Conn, tenant: uuid.UUID, usd: str, at: datetime) -> uuid.UUID:
    job = _scan_job(conn, tenant, status="succeeded", started_at=at, finished_at=at)
    f.agent_run(conn, tenant, job_id=job, agent_name="health", trigger="evaluate",
                cost_usd=Decimal(usd), started_at=at)  # fmt: skip
    return job


def _spent_generation(conn: Conn, tenant: uuid.UUID, usd: str, at: datetime) -> uuid.UUID:
    job = _generate_job(conn, tenant, status="succeeded", started_at=at, finished_at=at)
    f.agent_run(conn, tenant, job_id=job, cost_usd=Decimal(usd), started_at=at)
    return job


# ---- a scan does not consume drafting budget ----


async def test_a_scan_does_not_consume_drafting_budget(jobs_db: JobWorld) -> None:
    from app.repositories.uow import tenant_uow

    conn, at = jobs_db.conn, _now()
    acme = jobs_db.tenant("acme")
    _spent_scan(conn, acme, "0.30", at)
    _scan_job(conn, acme, status="running", started_at=at,
              lease_expires_at=at + timedelta(hours=1), cost_reserved_usd=Decimal("0.005"))  # fmt: skip
    # a job-less run still counts toward drafting (a NULL job_id is never dropped)
    f.agent_run(conn, acme, cost_usd=Decimal("0.07"), started_at=at)
    # the creation gate's `health` run inside a generation job is drafting spend, not a scan
    gate = _generate_job(conn, acme, status="succeeded", started_at=at, finished_at=at)
    f.agent_run(conn, acme, job_id=gate, agent_name="health", trigger="evaluate",
                cost_usd=Decimal("0.02"), started_at=at)  # fmt: skip
    async with tenant_uow(acme) as uow:
        drafting = await uow.budget.tenant_state(at.date(), default_cap=Decimal("2.5"))
        scans = await uow.budget.health_scan_spend(at.date())
    assert (drafting.spent, drafting.reserved) == (Decimal("0.09"), Decimal("0"))
    assert scans == Decimal("0.305")


async def test_queued_scans_leave_the_bulk_draft_allowance_alone(jobs_db: JobWorld) -> None:
    from app.repositories.uow import tenant_uow
    from app.services.bulk_draft.budget import chunk_allowance

    conn, at = jobs_db.conn, _now()
    acme = jobs_db.tenant("acme")
    before = await chunk_allowance(acme, at)
    for _ in range(50):
        _scan_job(conn, acme)  # queued, not started
    after = await chunk_allowance(acme, at)
    assert after == before and before[0] > 0
    async with tenant_uow(acme) as uow:
        counts = await uow.job_runs.count_unstarted_reserving()
    assert not [key for key in counts if key[0] == "health_scan"]


async def test_a_scan_is_claimed_with_the_drafting_cap_used_up(jobs_db: JobWorld) -> None:
    from app.core.config import get_settings
    from app.workers.budget import HEALTH_SCAN_RESERVATION_USD, HealthScanLimits, reserve

    conn, at = jobs_db.conn, _now()
    acme = jobs_db.tenant("acme")
    conn.execute("UPDATE tenants SET llm_daily_budget_usd = 0.10 WHERE id = %s", [acme])
    _spent_generation(conn, acme, "0.10", at)  # the drafting cap is used up
    job = claim_job(conn, _scan_job(conn, acme))
    ok = await reserve(
        acme, job, 1, amount=HEALTH_SCAN_RESERVATION_USD,
        health_scan=HealthScanLimits.from_settings(get_settings()),
    )  # fmt: skip
    assert ok
    reserved = conn.execute(
        "SELECT cost_reserved_usd FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert reserved is not None and reserved[0] == HEALTH_SCAN_RESERVATION_USD


# ---- drafting does not consume scan budget ----


async def test_drafting_does_not_consume_scan_budget(jobs_db: JobWorld) -> None:
    from app.repositories.uow import tenant_uow

    conn, at = jobs_db.conn, _now()
    acme = jobs_db.tenant("acme")
    _spent_generation(conn, acme, "1.00", at)
    _generate_job(conn, acme, status="running", started_at=at,
                  lease_expires_at=at + timedelta(hours=1), cost_reserved_usd=Decimal("0.02"))  # fmt: skip
    async with tenant_uow(acme) as uow:
        scans = await uow.budget.health_scan_spend(at.date())
        drafting = await uow.budget.tenant_state(at.date(), default_cap=Decimal("2.5"))
    assert scans == Decimal("0")
    assert drafting.used == Decimal("1.02")


async def test_a_generation_is_claimed_with_the_scan_budget_used_up(jobs_db: JobWorld) -> None:
    from app.workers.budget import GENERATION_RESERVATION_USD, reserve

    conn, at = jobs_db.conn, _now()
    acme = jobs_db.tenant("acme")
    _spent_scan(conn, acme, "0.50", at)  # the default scan budget (USD 0.50) is used up
    job = claim_job(conn, _generate_job(conn, acme))
    assert await reserve(acme, job, 1)
    reserved = conn.execute(
        "SELECT cost_reserved_usd FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert reserved is not None and reserved[0] == GENERATION_RESERVATION_USD


# ---- scan cap refusal ----


async def test_a_scan_past_its_budget_is_refused_at_the_claim(jobs_db: JobWorld) -> None:
    from app.core.config import get_settings
    from app.workers.budget import (
        HEALTH_SCAN_RESERVATION_USD,
        BudgetRefused,
        HealthScanLimits,
        reserve,
    )

    conn, at = jobs_db.conn, _now()
    acme = jobs_db.tenant("acme")
    _spent_scan(conn, acme, "0.498", at)
    job = claim_job(conn, _scan_job(conn, acme))
    with pytest.raises(BudgetRefused) as caught:
        await reserve(
            acme, job, 1, amount=HEALTH_SCAN_RESERVATION_USD,
            health_scan=HealthScanLimits.from_settings(get_settings()),
        )  # fmt: skip
    assert caught.value.scope == "scan_tenant"
    reserved = conn.execute(
        "SELECT cost_reserved_usd FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert reserved is not None and reserved[0] == Decimal("0")


async def test_a_zero_cap_override_refuses_a_scan_at_the_claim(jobs_db: JobWorld) -> None:
    from app.core.config import get_settings
    from app.workers.budget import (
        HEALTH_SCAN_RESERVATION_USD,
        BudgetRefused,
        HealthScanLimits,
        reserve,
    )

    conn = jobs_db.conn
    acme = jobs_db.tenant("acme")
    conn.execute("UPDATE tenants SET llm_daily_budget_usd = 0 WHERE id = %s", [acme])
    job = claim_job(conn, _scan_job(conn, acme))
    with pytest.raises(BudgetRefused) as caught:
        await reserve(
            acme, job, 1, amount=HEALTH_SCAN_RESERVATION_USD,
            health_scan=HealthScanLimits.from_settings(get_settings()),
        )  # fmt: skip
    assert caught.value.scope == "scan_tenant"
    reserved = conn.execute(
        "SELECT cost_reserved_usd FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert reserved is not None and reserved[0] == Decimal("0")


async def test_100_scan_claims_fit_a_fresh_day_and_the_101st_does_not(
    jobs_db: JobWorld,
) -> None:
    from app.core.config import get_settings
    from app.workers.budget import (
        HEALTH_SCAN_RESERVATION_USD,
        SCAN_BATCH_FIT,
        BudgetRefused,
        HealthScanLimits,
        reserve,
    )

    conn = jobs_db.conn
    acme = jobs_db.tenant("acme")
    limits = HealthScanLimits.from_settings(get_settings())
    assert limits.tenant_daily_usd == HEALTH_SCAN_RESERVATION_USD * SCAN_BATCH_FIT  # no headroom
    for _ in range(SCAN_BATCH_FIT):
        job = claim_job(conn, _scan_job(conn, acme))
        assert await reserve(acme, job, 1, amount=HEALTH_SCAN_RESERVATION_USD, health_scan=limits)
    extra = claim_job(conn, _scan_job(conn, acme))
    with pytest.raises(BudgetRefused) as caught:
        await reserve(acme, extra, 1, amount=HEALTH_SCAN_RESERVATION_USD, health_scan=limits)
    assert caught.value.scope == "scan_tenant"
    # the drafting day saw none of it
    from app.repositories.uow import tenant_uow

    async with tenant_uow(acme) as uow:
        drafting = await uow.budget.tenant_state(_now().date(), default_cap=Decimal("2.5"))
    assert drafting.used == Decimal("0")


@pytest.fixture
def _health_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", "")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _snapshot(world: GenWorld) -> uuid.UUID:
    """A snapshot on the tenant's one Amazon account (made once, then reused)."""
    tenant = world.tenant("acme")
    account = world.scalar(
        "SELECT id FROM marketplace_accounts WHERE tenant_id = %s AND marketplace = 'amazon'"
        " AND status <> 'revoked' LIMIT 1",
        [tenant],
    ) or f.marketplace_account(
        world.conn, tenant, connected_by_user_id=world.user("owner@acme.test")
    )
    return f.listing_snapshot(world.conn, tenant, account)


def _scan_jobs(world: GenWorld) -> int:
    return int(world.scalar("SELECT count(*) FROM job_runs WHERE tenant_id = %s "
                            "AND kind = 'health_scan'", [world.tenant("acme")]))  # fmt: skip


@pytest.mark.usefixtures("_health_on")
async def test_a_scan_request_past_its_budget_is_a_typed_429(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    from app.services.budget import SCAN_BUDGET_MESSAGE

    tenant = gen_world.tenant("acme")
    _spent_scan(gen_world.conn, tenant, "0.50", _now())  # drafting has all its room
    snapshot = _snapshot(gen_world)
    before = _scan_jobs(gen_world)
    response = await api.post(URL, json={"targets": [{"snapshot_id": str(snapshot)}]},
                              headers=gen_world.headers("owner@acme.test"))  # fmt: skip
    assert response.status_code == 429, response.text
    error = response.json()["error"]
    assert error["type"] == "BUDGET_EXCEEDED" and error["message"] == SCAN_BUDGET_MESSAGE
    assert int(response.headers["Retry-After"]) >= 1
    assert _scan_jobs(gen_world) == before


@pytest.mark.usefixtures("_health_on")
async def test_a_scan_request_is_admitted_with_the_drafting_cap_used_up(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    tenant = gen_world.tenant("acme")
    gen_world.conn.execute("UPDATE tenants SET llm_daily_budget_usd = 0.10 WHERE id = %s", [tenant])
    _spent_generation(gen_world.conn, tenant, "0.10", _now())
    snapshots = [_snapshot(gen_world) for _ in range(3)]
    response = await api.post(URL, json={"targets": [{"snapshot_id": str(s)} for s in snapshots]},
                              headers=gen_world.headers("owner@acme.test"))  # fmt: skip
    assert response.status_code == 202, response.text
    queues = gen_world.conn.execute(
        "SELECT DISTINCT queue FROM job_runs WHERE tenant_id = %s AND kind = 'health_scan'",
        [tenant],
    ).fetchall()
    assert [q[0] for q in queues] == ["scan"]  # own worker slots: the scan queue only


@pytest.mark.usefixtures("_health_on")
async def test_a_100_target_scan_request_leaves_drafting_alone(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    from app.repositories.uow import tenant_uow
    from app.services.budget import admit

    tenant = gen_world.tenant("acme")
    _spent_generation(gen_world.conn, tenant, "0.10", _now())
    async with tenant_uow(tenant) as uow:
        before = await uow.budget.tenant_state(_now().date(), default_cap=Decimal("2.5"))
    snapshots = [_snapshot(gen_world) for _ in range(100)]
    response = await api.post(URL, json={"targets": [{"snapshot_id": str(s)} for s in snapshots]},
                              headers=gen_world.headers("owner@acme.test"))  # fmt: skip
    assert response.status_code == 202, response.text
    queues = gen_world.conn.execute(
        "SELECT queue, count(*) FROM job_runs WHERE tenant_id = %s AND kind = 'health_scan'"
        " GROUP BY queue",
        [tenant],
    ).fetchall()
    assert [(q[0], int(q[1])) for q in queues] == [("scan", 100)]
    async with tenant_uow(tenant) as uow:
        after = await uow.budget.tenant_state(_now().date(), default_cap=Decimal("2.5"))
    assert after == before
    assert await admit(tenant, _now()) is None  # a generation is still admitted


@pytest.mark.usefixtures("_health_on")
async def test_a_zero_cap_override_refuses_a_scan_request(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    from app.services.budget import SCAN_BUDGET_MESSAGE

    tenant = gen_world.tenant("acme")
    gen_world.conn.execute("UPDATE tenants SET llm_daily_budget_usd = 0 WHERE id = %s", [tenant])
    snapshot = _snapshot(gen_world)
    response = await api.post(URL, json={"targets": [{"snapshot_id": str(snapshot)}]},
                              headers=gen_world.headers("owner@acme.test"))  # fmt: skip
    assert response.status_code == 429, response.text
    assert response.json()["error"]["message"] == SCAN_BUDGET_MESSAGE
    assert _scan_jobs(gen_world) == 0


@pytest.mark.usefixtures("_health_on")
async def test_a_scan_request_past_the_platform_cap_is_429(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    from app.services.budget import PLATFORM_BUDGET_MESSAGE

    bharat = gen_world.tenant("bharat")
    gen_world.conn.execute("UPDATE tenants SET llm_daily_budget_usd = 100 WHERE id = %s", [bharat])
    f.agent_run(gen_world.conn, bharat, cost_usd=Decimal("11.999"), started_at=_now())
    snapshot = _snapshot(gen_world)
    response = await api.post(URL, json={"targets": [{"snapshot_id": str(snapshot)}]},
                              headers=gen_world.headers("owner@acme.test"))  # fmt: skip
    assert response.status_code == 429, response.text
    error = response.json()["error"]
    assert error["type"] == "BUDGET_EXCEEDED" and error["message"] == PLATFORM_BUDGET_MESSAGE
    assert _scan_jobs(gen_world) == 0


# ---- the budget alert reads the same split ----


async def test_spend_today_budgets_match_the_drafting_split(jobs_db: JobWorld) -> None:
    from app.db.session import platform_scope
    from app.repositories.budget import global_state
    from app.repositories.uow import tenant_uow
    from app.workers.rollup import rollup_session, spend_today

    conn, at = jobs_db.conn, _now()
    acme = jobs_db.tenant("acme")
    _spent_scan(conn, acme, "0.30", at)
    _spent_generation(conn, acme, "0.40", at)
    _scan_job(conn, acme, status="running", started_at=at,
              lease_expires_at=at + timedelta(hours=1), cost_reserved_usd=Decimal("0.005"))  # fmt: skip
    async with rollup_session() as session:
        today = await spend_today(session, at, default_cap=Decimal("2.5"))
    async with tenant_uow(acme) as uow:
        want = await uow.budget.tenant_state(at.date(), default_cap=Decimal("2.5"))
    got = today.budgets[acme]
    assert (got.spent, got.reserved, got.cap) == (want.spent, want.reserved, want.cap)
    assert got.used == Decimal("0.40")
    async with platform_scope() as platform:
        everyone = await global_state(platform, at.date(), cap=Decimal("12"))
    # the platform totals still count every kind
    assert (today.global_usd, today.global_reserved) == (everyone.spent, everyone.reserved)
    assert today.per_tenant[acme] == Decimal("0.70")


# ---- rate-limit share: the scan lane of open_adapter ----


@pytest.fixture
def spapi_env(mkt: MktWorld, monkeypatch: pytest.MonkeyPatch) -> MktWorld:
    from app.core.config import get_settings

    monkeypatch.setenv("AMAZON_SPAPI_ENDPOINT", FAKE_SPAPI)
    monkeypatch.setenv("AMAZON_USE_SANDBOX", "true")
    monkeypatch.setenv("AMAZON_PUBLISH_ENABLED", "true")  # the write test needs the switch on
    monkeypatch.setenv("FLIPKART_API_BASE", FK_API)
    get_settings.cache_clear()
    return mkt


async def _open_scan(mw: MktWorld, account_id: str) -> Any:
    from app.workers.adapters import open_adapter

    return await open_adapter(mw.tenant("acme"), uuid.UUID(account_id),
                              transport=httpx.ASGITransport(app=mw.fake), lane="scan")  # fmt: skip


async def test_scan_lane_reads_count_in_the_scan_bucket(
    spapi_env: MktWorld, mapi: httpx.AsyncClient
) -> None:
    from app.adapters.base import ListingNotFound

    account = await connected_account(mapi, spapi_env)
    adapter = await _open_scan(spapi_env, account["id"])
    try:
        with contextlib.suppress(ListingNotFound):  # an unknown SKU: the read was still sent
            await adapter.get_listing("SKU-SCAN-1")
    finally:
        await adapter.aclose()
    keys = {row[0] for row in spapi_env.conn.execute(
        "SELECT bucket_key FROM rate_limit_counters WHERE bucket_key LIKE %s",
        [f"mkt:amazon:{account['id']}:%"],
    ).fetchall()}  # fmt: skip
    assert f"mkt:amazon:{account['id']}:scan:get" in keys
    assert f"mkt:amazon:{account['id']}:get" not in keys  # the sync lane's call was not taken


async def test_scan_lane_refuses_a_write_before_sending(
    spapi_env: MktWorld, mapi: httpx.AsyncClient
) -> None:
    from app.adapters.base import MarketplaceDisabled, PublishingPaused
    from app.workers.outbound_limiter import SCAN_LANE_WRITE_MESSAGE
    from tests.adapters.amazon_support import amazon_item

    account = await connected_account(mapi, spapi_env)
    adapter = await _open_scan(spapi_env, account["id"])
    try:
        with pytest.raises(MarketplaceDisabled) as caught:
            await adapter.create_listing(amazon_item())
    finally:
        await adapter.aclose()
    assert not isinstance(caught.value, PublishingPaused)  # the scan lane refused it
    assert caught.value.report.errors[0].message == SCAN_LANE_WRITE_MESSAGE
    assert [c for c in spapi_env.control.calls if c.get("method") in ("PUT", "PATCH")] == []


async def test_flipkart_has_no_scan_lane(spapi_env: MktWorld, mapi: httpx.AsyncClient) -> None:
    from app.adapters.base import MarketplaceDisabled
    from app.workers.adapters import NO_SCAN_LANE_MESSAGE

    account = await connected_account(mapi, spapi_env, marketplace="flipkart", seller="F1SCAN")
    with pytest.raises(MarketplaceDisabled) as caught:
        await _open_scan(spapi_env, account["id"])
    report = caught.value.report
    assert report.error_code == "NOT_IMPLEMENTED"
    assert report.errors[0].message == NO_SCAN_LANE_MESSAGE
    assert [c for c in spapi_env.control.calls if c["marketplace"] == "flipkart"] == []
    assert audit_rows(spapi_env.conn, "marketplace_account.credential_used") == []  # no unseal
