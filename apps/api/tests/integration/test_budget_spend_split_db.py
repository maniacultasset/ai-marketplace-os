"""[DB] W3 SPEND-01: `spend_by_day` and `spend_by_agent` on real rows (run in the W3 Docker batch).

- The UTC split: a run one second before UTC midnight is yesterday's, one at midnight today's.
- `scan_spent` holds only the runs of the tenant's own `health_scan` jobs, monitor rescans and
  failed scans included (S13). A job-less run, a run whose job row is gone (purged), a run naming
  another tenant's scan job, and the creation gate's `health` run inside `listing_generate` are
  drafting. The two parts never overlap and add up to every run.
- Parity: a day's `drafting_spent` is `tenant_state(day).spent` and its `scan_spent` is
  `health_scan_spend(day)` less the open scan reservation (that read adds it).
- Another tenant's runs never appear; days with no run are absent (the service zero-fills).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from .ai_spend_support import generate_job, run, scan_job
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]

TODAY = datetime(2026, 12, 14, 0, 0, 0, tzinfo=UTC)  # UTC midnight
LATE = TODAY - timedelta(seconds=1)  # yesterday 23:59:59
NOON = TODAY + timedelta(hours=12)
DEFAULT_CAP = Decimal("3")
SCAN_RESERVED = Decimal("0.050000")


def _world(jobs_db: JobWorld) -> tuple[uuid.UUID, uuid.UUID]:
    conn = jobs_db.conn
    acme, bharat = jobs_db.tenant("acme"), jobs_db.tenant("bharat")
    manual = scan_job(conn, acme, at=NOON)
    monitor = scan_job(conn, acme, at=NOON, reason="monitor")
    failed = scan_job(conn, acme, at=NOON, status="failed")
    scan_job(conn, acme, at=NOON, status="running", reserved=str(SCAN_RESERVED))
    gate = generate_job(conn, acme, at=NOON)
    other_scan = scan_job(conn, bharat, at=NOON)
    # today, scans: 0.010 + 0.020 + 0.004 = 0.034
    run(conn, acme, "0.010", NOON, job=manual, agent="health")
    run(conn, acme, "0.020", NOON, job=monitor, agent="health")
    run(conn, acme, "0.004", NOON, job=failed, agent="health")
    # today, drafting: 0.100 + 0.003 + 0.200 + 0.007 + 0.001 = 0.311
    run(conn, acme, "0.100", NOON, job=gate)
    run(conn, acme, "0.003", NOON, job=gate, agent="health")  # the creation gate
    run(conn, acme, "0.200", TODAY)  # no job, exactly at midnight
    run(conn, acme, "0.007", NOON, job=uuid.uuid4())  # its job row was purged
    run(conn, acme, "0.001", NOON, job=other_scan, agent="health")  # another tenant's job id
    # yesterday: one drafting run a second before midnight, one scan run
    run(conn, acme, "0.500", LATE)
    run(conn, acme, "0.060", LATE, job=manual, agent="health")
    # another tenant, same day
    run(conn, bharat, "9.000", NOON, job=other_scan, agent="health")
    run(conn, bharat, "8.000", NOON)
    return acme, bharat


async def _reads(tenant: uuid.UUID) -> dict[str, Any]:
    from app.repositories.uow import tenant_uow

    start, end = (TODAY - timedelta(days=6)).date(), TODAY.date()
    async with tenant_uow(tenant) as uow:
        return {
            "days": await uow.budget.spend_by_day(start, end),
            "agents": await uow.budget.spend_by_agent(start, end),
            "state": await uow.budget.tenant_state(end, default_cap=DEFAULT_CAP),
            "state_late": await uow.budget.tenant_state(
                (TODAY - timedelta(days=1)).date(), default_cap=DEFAULT_CAP
            ),
            "scans": await uow.budget.health_scan_spend(end),
        }


async def test_the_utc_split_and_the_two_parts(jobs_db: JobWorld) -> None:
    from app.repositories.budget import DaySpendRow

    acme, _ = _world(jobs_db)
    got = await _reads(acme)
    assert got["days"] == [
        DaySpendRow(LATE.date(), Decimal("0.500000"), Decimal("0.060000")),
        DaySpendRow(TODAY.date(), Decimal("0.311000"), Decimal("0.034000")),
    ]


async def test_parity_with_the_kill_switch_and_the_scan_budget(jobs_db: JobWorld) -> None:
    acme, _ = _world(jobs_db)
    got = await _reads(acme)
    yesterday, today = got["days"]
    assert today.drafting_spent == got["state"].spent
    assert yesterday.drafting_spent == got["state_late"].spent
    assert today.scan_spent == got["scans"] - SCAN_RESERVED


async def test_by_agent_splits_and_sums_to_the_days(jobs_db: JobWorld) -> None:
    from app.repositories.budget import AgentSpendRow

    acme, _ = _world(jobs_db)
    got = await _reads(acme)
    assert got["agents"] == [
        AgentSpendRow("content", Decimal("0.807000"), Decimal("0.000000"), 4),
        AgentSpendRow("health", Decimal("0.004000"), Decimal("0.094000"), 6),
    ]
    assert sum(a.drafting_spent for a in got["agents"]) == sum(
        d.drafting_spent for d in got["days"]
    )
    assert sum(a.scan_spent for a in got["agents"]) == sum(d.scan_spent for d in got["days"])


async def test_another_tenant_is_absent(jobs_db: JobWorld) -> None:
    from app.repositories.budget import AgentSpendRow, DaySpendRow

    _, bharat = _world(jobs_db)
    got = await _reads(bharat)
    assert got["days"] == [DaySpendRow(TODAY.date(), Decimal("8.000000"), Decimal("9.000000"))]
    assert got["agents"] == [
        AgentSpendRow("health", Decimal("0.000000"), Decimal("9.000000"), 1),
        AgentSpendRow("content", Decimal("8.000000"), Decimal("0.000000"), 1),
    ]


async def test_a_range_with_no_run_is_empty(jobs_db: JobWorld) -> None:
    from app.repositories.uow import tenant_uow

    acme, _ = _world(jobs_db)
    old = (TODAY - timedelta(days=40)).date()
    async with tenant_uow(acme) as uow:
        assert await uow.budget.spend_by_day(old, old + timedelta(days=3)) == []
        assert await uow.budget.spend_by_agent(old, old) == []
