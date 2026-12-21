"""W4-A1 (W4-M02..M04): the V2 alert checks in `check_alerts`, without a database. The rollup
reads are stubbed; the SQL itself is covered by the [DB] tests in `tests/integration`."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest


def test_rollup_queues_are_the_business_queues() -> None:
    """W4-M02: the rollup lists every queue a job can be put on, `scan` included."""
    from app.db.queue import QUEUES as BUSINESS
    from app.workers.rollup import QUEUES

    assert QUEUES == BUSINESS


# ---- the stubbed check ----

NOW = datetime(2026, 12, 18, 12, 7, tzinfo=UTC)
ACME = uuid.UUID("0b1c2d3e-0000-4000-8000-00000000aaaa")
BHARAT = uuid.UUID("0b1c2d3e-0000-4000-8000-00000000bbbb")


class Sent:
    """`periodic.alert` stand-in: records each call and dedupes on (kind, key, window)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.seen: set[tuple[str, str, datetime]] = set()

    async def __call__(self, kind: str, **kwargs: Any) -> bool:
        mark = (kind, kwargs["key"], kwargs["window_start"])
        if mark in self.seen:
            return False
        self.seen.add(mark)
        self.calls.append((kind, kwargs))
        return True

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [kwargs for k, kwargs in self.calls if k == kind]


@pytest.fixture
def stubbed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`check_alerts` with every rollup read stubbed to an empty world; tests fill `world`."""
    from app.workers import periodic, rollup

    world: dict[str, Any] = {"scans": rollup.ScanToday(), "sent": Sent()}

    @asynccontextmanager
    async def session() -> AsyncIterator[object]:
        yield object()

    async def empty(*_a: Any, **_k: Any) -> list[Any]:
        return []

    async def spend(*_a: Any, **_k: Any) -> rollup.SpendToday:
        return rollup.SpendToday(Decimal("0"), {})

    async def scans(*_a: Any, **_k: Any) -> rollup.ScanToday:
        if isinstance(world["scans"], Exception):
            raise world["scans"]
        day: rollup.ScanToday = world["scans"]
        return day

    monkeypatch.setattr(rollup, "rollup_session", session)
    monkeypatch.setattr(rollup, "job_outcomes", empty)
    monkeypatch.setattr(rollup, "oldest_queued", empty)
    monkeypatch.setattr(rollup, "spend_today", spend)
    monkeypatch.setattr(rollup, "scan_spend_today", scans)
    from app.repositories import rate_limits

    monkeypatch.setattr(rate_limits, "over_cap", empty)
    monkeypatch.setattr(periodic, "alert", world["sent"])
    return world


async def _check(now: datetime = NOW) -> dict[str, int]:
    from app.workers.periodic import check_alerts

    return await check_alerts(now)


def _scan_day(**budgets: tuple[str, str, str]) -> Any:
    from app.workers.rollup import ScanToday, TenantBudget

    ids = {"acme": ACME, "bharat": BHARAT}
    return ScanToday(
        {
            ids[n]: TenantBudget(Decimal(s), Decimal(r), Decimal(c))
            for n, (s, r, c) in budgets.items()
        }
    )


async def test_scan_budget_none_below_80(stubbed: dict[str, Any]) -> None:
    stubbed["scans"] = _scan_day(acme=("0.39", "0.009999", "0.50"))  # 79.99 % of 0.50
    assert "scan_budget" not in await _check()


async def test_scan_budget_tenant_80_and_100_once_a_day(stubbed: dict[str, Any]) -> None:
    stubbed["scans"] = _scan_day(acme=("0.30", "0.10", "0.50"))  # 0.40 used: 80 %
    assert (await _check())["scan_budget"] == 1
    stubbed["scans"] = _scan_day(acme=("0.45", "0.05", "0.50"))  # 0.50 used: 100 %
    assert (await _check(NOW + timedelta(minutes=5)))["scan_budget"] == 1
    assert "scan_budget" not in await _check(NOW + timedelta(minutes=10))
    lines = stubbed["sent"].of("scan_budget")
    assert [(x["scope"], x["threshold_pct"], x["tenant_id"]) for x in lines] == [
        ("tenant", 80, ACME),
        ("tenant", 100, ACME),
    ]
    # the event states the spend alone, as llm_budget does; the cap is the tenant's scan cap
    assert [(x["spend_usd"], x["limit_usd"]) for x in lines] == [
        (Decimal("0.30"), Decimal("0.50")),
        (Decimal("0.45"), Decimal("0.50")),
    ]
    tomorrow = NOW + timedelta(days=1)
    assert (await _check(tomorrow))["scan_budget"] == 2


async def test_scan_budget_global_from_two_tenants(
    stubbed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Neither tenant reaches its own 80 %, the platform's 2.00 does: one global event."""
    stubbed["scans"] = _scan_day(acme=("0.80", "0", "5"), bharat=("0.70", "0.10", "5"))
    assert (await _check())["scan_budget"] == 1
    [line] = stubbed["sent"].of("scan_budget")
    assert (line["scope"], line["threshold_pct"], line["spend_usd"], line["limit_usd"]) == (
        "global",
        80,
        Decimal("1.500000"),
        Decimal("2.00"),
    )
    assert "tenant_id" not in line and line["key"] == "global:all:80"


async def test_scan_budget_zero_cap_never_alerts(stubbed: dict[str, Any]) -> None:
    """A cap override of 0 already stops every scan; it is not an alert."""
    stubbed["scans"] = _scan_day(acme=("0", "0", "0"))
    assert "scan_budget" not in await _check()


async def test_scan_budget_read_failure_keeps_the_heartbeat(
    stubbed: dict[str, Any], log_lines: Any
) -> None:
    capture = log_lines()
    stubbed["scans"] = RuntimeError("boom")
    assert await _check() == {}
    messages = [line["message"] for line in capture.lines()]
    assert "alert.check_failed" in messages and "periodic.alerts_checked" in messages


# ---- the rollup SQL, without a database ----


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows


class FakeSession:
    """Answers each `execute` with the next canned rows and keeps the compiled SQL."""

    def __init__(self, *answers: list[tuple[Any, ...]]) -> None:
        self.answers = list(answers)
        self.sql: list[str] = []

    async def execute(self, stmt: Any) -> _Rows:
        from sqlalchemy.dialects import postgresql

        self.sql.append(str(stmt.compile(dialect=postgresql.dialect())))  # type: ignore[no-untyped-call]
        return _Rows(self.answers.pop(0))


async def test_scan_spend_today_sums_and_caps() -> None:
    from app.workers.rollup import TenantBudget, scan_spend_today

    session = FakeSession(
        [(ACME, Decimal("0.3")), (BHARAT, Decimal("0.1"))],  # spend of scan jobs' runs
        [(ACME, Decimal("0.05"))],  # open scan reservations
        [(ACME, None), (BHARAT, Decimal("0.20"))],  # cap overrides: bharat's is lower
    )
    day = await scan_spend_today(session, NOW, tenant_cap=Decimal("0.50"))  # type: ignore[arg-type]
    assert day.budgets == {
        ACME: TenantBudget(Decimal("0.300000"), Decimal("0.050000"), Decimal("0.50")),
        BHARAT: TenantBudget(Decimal("0.100000"), Decimal("0"), Decimal("0.20")),
    }
    assert (day.global_spent, day.global_used) == (Decimal("0.400000"), Decimal("0.450000"))
    spent, reserved, caps = session.sql
    # only health_scan jobs count, on the UTC day of started_at
    assert "job_runs.kind = %(kind_1)s" in spent and "agent_runs.job_id IN" in spent
    assert "agent_runs.started_at >=" in spent and "agent_runs.started_at <" in spent
    assert "job_runs.kind = %(kind_1)s" in reserved and "job_runs.started_at >=" in reserved
    assert "llm_daily_budget_usd" in caps


async def test_scan_spend_today_no_scans_reads_no_caps() -> None:
    from app.workers.rollup import scan_spend_today

    session = FakeSession([], [])
    day = await scan_spend_today(session, NOW, tenant_cap=Decimal("0.50"))  # type: ignore[arg-type]
    assert day.budgets == {} and day.global_used == Decimal("0")
    assert len(session.sql) == 2


# ---- W4-M04: the missed monitor pass ----

A1 = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000000a1")
B1 = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000000b1")
WINDOW = timedelta(hours=26)


@pytest.fixture
def monitor(stubbed: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The stubbed check with monitoring `on`, two targets and a pass table tests fill."""
    from app.core.config import Settings
    from app.repositories import listing_health
    from app.workers import periodic, rollup

    stubbed.update(mode="on", targets=[(ACME, A1), (BHARAT, B1)], passes={}, reads=0)

    def settings() -> Settings:
        return Settings(
            _env_file=None,
            app_env="local",
            monitoring_enabled=stubbed["mode"],
            listing_health_enabled="on",
            v2_pilot_tenant_ids={ACME},
        )

    async def targets(*_a: Any, **_k: Any) -> list[tuple[uuid.UUID, uuid.UUID]]:
        stubbed["reads"] += 1
        found: list[tuple[uuid.UUID, uuid.UUID]] = stubbed["targets"]
        return found

    async def passes(*_a: Any, **_k: Any) -> dict[Any, Any]:
        stubbed["reads"] += 1
        if isinstance(stubbed["passes"], Exception):
            raise stubbed["passes"]
        seen: dict[Any, Any] = stubbed["passes"]
        return seen

    monkeypatch.setattr(periodic, "get_settings", settings)
    monkeypatch.setattr(listing_health, "monitor_targets", targets)
    monkeypatch.setattr(rollup, "monitor_passes", passes)
    return stubbed


def _seen(last_ok: datetime | None, first: datetime, last: datetime) -> Any:
    from app.workers.rollup import PassSeen

    return PassSeen(last_ok, first, last)


async def test_monitor_on_and_stale_gives_one_alert_a_day(monitor: dict[str, Any]) -> None:
    long_ago = NOW - timedelta(days=9)
    monitor["passes"] = {
        (ACME, A1): _seen(NOW - WINDOW, long_ago, NOW - WINDOW),  # exactly 26 h: missed
        (BHARAT, B1): _seen(NOW - timedelta(hours=27), long_ago, NOW - timedelta(hours=27)),
    }  # nothing queued anywhere for 26 h: the scheduler stopped
    assert (await _check())["monitor_pass_missed"] == 1
    assert "monitor_pass_missed" not in await _check(NOW + timedelta(minutes=5))
    [line] = monitor["sent"].of("monitor_pass_missed")
    assert (line["key"], line["count"], line["total"], line["oldest_s"]) == (
        "all",
        2,
        2,
        27 * 3600,
    )
    assert "tenant_id" not in line and "account_id" not in line
    assert (await _check(NOW + timedelta(days=1)))["monitor_pass_missed"] == 1


async def test_monitor_fresh_pass_gives_none(monitor: dict[str, Any]) -> None:
    just_inside = NOW - WINDOW + timedelta(seconds=1)
    monitor["passes"] = {(ACME, A1): _seen(just_inside, just_inside, just_inside)}
    assert "monitor_pass_missed" not in await _check()


async def test_monitor_off_reads_nothing(monitor: dict[str, Any]) -> None:
    monitor["mode"] = "off"
    old = NOW - timedelta(days=5)
    monitor["passes"] = {(ACME, A1): _seen(old, NOW - timedelta(days=9), old)}
    assert "monitor_pass_missed" not in await _check()
    assert monitor["reads"] == 0


async def test_monitor_pilot_counts_only_the_pilot_tenant(monitor: dict[str, Any]) -> None:
    monitor["mode"] = "pilot"
    old = NOW - timedelta(days=5)
    monitor["passes"] = {(ACME, A1): _seen(old, old, old), (BHARAT, B1): _seen(old, old, old)}
    assert (await _check())["monitor_pass_missed"] == 1
    [line] = monitor["sent"].of("monitor_pass_missed")
    assert (line["count"], line["total"]) == (1, 1)


async def test_monitor_no_pass_yet_waits_never_succeeded_counts(monitor: dict[str, Any]) -> None:
    monitor["passes"] = {}  # neither account has a pass queued yet: the first run is due
    assert "monitor_pass_missed" not in await _check()
    queued = NOW - WINDOW
    monitor["passes"] = {(ACME, A1): _seen(None, queued, queued)}  # queued 26 h ago, no success
    assert (await _check())["monitor_pass_missed"] == 1


async def test_monitor_no_targets_skips_the_pass_read(monitor: dict[str, Any]) -> None:
    monitor["targets"] = []
    assert "monitor_pass_missed" not in await _check()
    assert monitor["reads"] == 1  # the targets only


RUN = datetime(2026, 12, 17, 21, 0, tzinfo=UTC)  # the latest daily run before NOW


def _healthy(run: datetime) -> Any:
    """An account the run at `run` queued and whose pass succeeded 5 minutes later."""
    return _seen(run + timedelta(minutes=5), run - timedelta(days=30), run)


async def test_monitor_back_from_a_pause_waits_for_the_run(monitor: dict[str, Any]) -> None:
    """W4-A1: an account out of monitoring for days (no pass queued since) is not alerted
    before the next 21:00 UTC run queues it: that run has not missed it yet."""
    paused = NOW - timedelta(days=5)
    monitor["passes"] = {(ACME, A1): _seen(paused, paused, paused), (BHARAT, B1): _healthy(RUN)}
    assert "monitor_pass_missed" not in await _check()
    assert "monitor_pass_missed" not in await _check(RUN + timedelta(days=1, minutes=-1))


async def test_monitor_back_from_a_pause_gets_the_daily_slack(monitor: dict[str, Any]) -> None:
    """W4-A1: once the run queued it, the comeback account gets the same 2 h as a daily pass;
    with still no real pass after that, it counts."""
    run = RUN + timedelta(days=1)
    paused = NOW - timedelta(days=5)
    monitor["passes"] = {(ACME, A1): _seen(paused, paused, run), (BHARAT, B1): _healthy(run)}
    assert "monitor_pass_missed" not in await _check(run + timedelta(minutes=5))
    assert "monitor_pass_missed" not in await _check(run + timedelta(hours=2, seconds=-1))
    assert (await _check(run + timedelta(hours=2)))["monitor_pass_missed"] == 1
    [line] = monitor["sent"].of("monitor_pass_missed")
    assert (line["count"], line["total"]) == (1, 2)


async def test_monitor_failing_account_alerts_at_26_h(monitor: dict[str, Any]) -> None:
    """W4-A1: a daily account whose latest pass failed still alerts 26 h after its last real
    pass, with the scheduler alive."""
    last_ok = RUN - timedelta(days=1) + timedelta(minutes=10)
    monitor["passes"] = {
        (ACME, A1): _seen(last_ok, RUN - timedelta(days=30), RUN),
        (BHARAT, B1): _healthy(RUN),
    }
    assert "monitor_pass_missed" not in await _check(last_ok + WINDOW - timedelta(seconds=1))
    assert (await _check(last_ok + WINDOW))["monitor_pass_missed"] == 1


async def test_monitor_stopped_scheduler_still_alerts(monitor: dict[str, Any]) -> None:
    """W4-A1: nothing queued anywhere for 26 h counts every watched account as before, even
    one the latest run did not queue."""
    last = NOW - timedelta(hours=30)
    monitor["passes"] = {(ACME, A1): _seen(last, last, last), (BHARAT, B1): _seen(last, last, last)}
    assert (await _check())["monitor_pass_missed"] == 1
    [line] = monitor["sent"].of("monitor_pass_missed")
    assert (line["count"], line["total"], line["oldest_s"]) == (2, 2, 30 * 3600)


def test_latest_monitor_run_follows_the_cron() -> None:
    from app.workers import periodic

    cron, _fn, _ctx = periodic.PERIODIC["schedule_monitor_pass"]
    assert cron == f"0 {periodic.MONITOR_PASS_HOUR_UTC} * * *"
    assert periodic.latest_monitor_run(NOW) == RUN
    assert periodic.latest_monitor_run(RUN) == RUN
    assert periodic.latest_monitor_run(RUN - timedelta(seconds=1)) == RUN - timedelta(days=1)
    slack = periodic.MONITOR_PASS_MISSED_AFTER - periodic.MONITOR_PASS_EVERY
    assert timedelta(hours=2) == slack


async def test_monitor_read_failure_keeps_the_heartbeat(
    monitor: dict[str, Any], log_lines: Any
) -> None:
    capture = log_lines()
    monitor["passes"] = RuntimeError("boom")
    monitor["scans"] = _scan_day(acme=("0.40", "0", "0.50"))
    assert await _check() == {"scan_budget": 1}
    failed = [x for x in capture.lines() if x["message"] == "alert.check_failed"]
    assert [x["kind"] for x in failed] == ["monitor_pass_missed"]
    assert "periodic.alerts_checked" in [x["message"] for x in capture.lines()]


def test_missed_window_is_q33() -> None:
    from app.workers.periodic import MONITOR_PASS_MISSED_AFTER

    assert timedelta(hours=26) == MONITOR_PASS_MISSED_AFTER


async def test_monitor_passes_sql_counts_only_real_passes() -> None:
    from app.workers.rollup import PassSeen, monitor_passes

    first, last = NOW - timedelta(days=3), NOW - timedelta(hours=2)
    session = FakeSession([(ACME, A1, last, first, last), (BHARAT, B1, None, first, last)])
    seen = await monitor_passes(session)  # type: ignore[arg-type]
    assert seen == {
        (ACME, A1): PassSeen(last, first, last),
        (BHARAT, B1): PassSeen(None, first, last),
    }
    [sql] = session.sql
    assert "max(job_runs.finished_at) FILTER (WHERE job_runs.status = " in sql
    assert "job_runs.result_json ? " in sql and "min(job_runs.queued_at)" in sql
    assert "max(job_runs.queued_at)" in sql
    assert "GROUP BY job_runs.tenant_id, job_runs.entity_id" in sql
