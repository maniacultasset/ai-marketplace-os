"""W4-M03: the `scan_budget` alert reads the numbers the scan budget refuses on. For a world with
scan spend and reservations either side of UTC midnight, a creation-gate run inside a generation
(not a scan) and a brand cap override below the scan cap, `rollup.scan_spend_today` equals
`health_scan_spend`, `scan_cap` and `global_health_scan_spend`, and `check_alerts` fires 80 % and
100 % once a day."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, insert_job, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]
NOW = datetime(2026, 10, 9, 0, 0, 30, tzinfo=UTC)  # 30 s after UTC midnight
SCAN_CAP = Decimal("0.50")


def _scan_job(conn: Any, tenant: uuid.UUID, at: datetime, reserved: str = "0") -> uuid.UUID:
    return insert_job(
        conn,
        tenant,
        kind="health_scan",
        entity_type="health_scan",
        status="running",
        attempt=1,
        started_at=at,
        lease_expires_at=at + timedelta(hours=1),
        cost_reserved_usd=Decimal(reserved),
        payload_json={"scan_id": None, "snapshot_id": str(uuid.uuid4()), "reason": "manual"},
    )


def _run(conn: Any, tenant: uuid.UUID, usd: str, at: datetime, job: uuid.UUID | None) -> None:
    f.agent_run(conn, tenant, cost_usd=Decimal(usd), started_at=at, created_at=at, job_id=job)


def _world(jobs_db: JobWorld) -> tuple[uuid.UUID, uuid.UUID]:
    conn = jobs_db.conn
    acme, bharat = jobs_db.tenant("acme"), jobs_db.tenant("bharat")
    before = NOW - timedelta(seconds=40)  # yesterday 23:59:50
    # acme: a scan run today, a scan run yesterday, a reservation today, a drafting run today
    scan = _scan_job(conn, acme, NOW, reserved="0.05")
    _run(conn, acme, "0.30", NOW, scan)
    _run(conn, acme, "9", before, _scan_job(conn, acme, before, reserved="1"))
    _run(conn, acme, "4", NOW, None)  # not a scan: drafting
    # bharat: its own cap override 0.20 is below the scan cap
    conn.execute("UPDATE tenants SET llm_daily_budget_usd = 0.20 WHERE id = %s", [bharat])
    _run(conn, bharat, "0.10", NOW, _scan_job(conn, bharat, NOW))
    return acme, bharat


async def test_scan_spend_today_matches_the_scan_budget(jobs_db: JobWorld) -> None:
    from app.db.session import platform_scope
    from app.repositories.budget import global_health_scan_spend
    from app.repositories.uow import tenant_uow
    from app.workers.rollup import rollup_session, scan_spend_today

    acme, bharat = _world(jobs_db)
    async with rollup_session() as session:
        today = await scan_spend_today(session, NOW, tenant_cap=SCAN_CAP)
    assert set(today.budgets) == {acme, bharat}
    for tenant in (acme, bharat):
        async with tenant_uow(tenant) as uow:
            used = await uow.budget.health_scan_spend(NOW.date())
            cap = await uow.budget.scan_cap(SCAN_CAP)
        got = today.budgets[tenant]
        assert (got.used, got.cap) == (used, cap), tenant
    async with platform_scope() as platform:
        everyone = await global_health_scan_spend(platform, NOW.date())
    assert today.global_used == everyone
    # the literal numbers, so a shared mistake on both sides still fails
    assert (today.budgets[acme].spent, today.budgets[acme].reserved) == (
        Decimal("0.300000"),
        Decimal("0.050000"),
    )
    assert today.budgets[acme].cap == SCAN_CAP
    assert today.budgets[bharat].cap == Decimal("0.20")


async def test_scan_budget_alert_80_and_100_once_a_day(
    jobs_db: JobWorld, log_lines: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers.periodic import check_alerts

    monkeypatch.setenv("HEALTH_SCAN_TENANT_DAILY_BUDGET_USD", "0.50")
    monkeypatch.setenv("HEALTH_SCAN_DAILY_BUDGET_USD", "100")
    from app.core.config import get_settings

    get_settings.cache_clear()
    acme, bharat = _world(jobs_db)  # acme 0.35 of 0.50 (70 %); bharat 0.10 of 0.20 (50 %)
    capture = log_lines()
    assert "scan_budget" not in await check_alerts(NOW)
    _run(jobs_db.conn, acme, "0.05", NOW, _scan_job(jobs_db.conn, acme, NOW))  # 0.40: 80 %
    _run(jobs_db.conn, bharat, "0.10", NOW, _scan_job(jobs_db.conn, bharat, NOW))  # 100 %
    assert (await check_alerts(NOW + timedelta(minutes=5)))["scan_budget"] == 3
    assert "scan_budget" not in await check_alerts(NOW + timedelta(minutes=10))
    lines = [x for x in capture.lines() if x["message"] == "alert.scan_budget"]
    assert sorted((x["tenant_id"], x["threshold_pct"], x["limit_usd"]) for x in lines) == sorted(
        [
            (str(acme), "80", "0.50"),
            (str(bharat), "80", "0.20"),
            (str(bharat), "100", "0.20"),
        ]
    )
    # scans never reach llm_budget's brand line: acme's 4.00 drafting run is what fires there
    drafting = [x for x in capture.lines() if x["message"] == "alert.llm_budget"]
    assert {x.get("tenant_id") for x in drafting if x["scope"] == "tenant"} <= {str(acme)}
