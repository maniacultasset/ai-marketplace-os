"""W4-M04 (Q33): the `monitor_pass_missed` alert. With monitoring on, an account whose last real
pass (a `succeeded` pass with a watermark) is 26 h old or more gives one alert a day; with
monitoring off nothing is read or sent; a stopped pass or a failed one is not a real pass; an
account with no pass queued yet is waiting for its first run. W4-A1: an account back from a pause
is not alerted before the 21:00 UTC run queues it, then gets the same 2 h slack as a daily pass."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, insert_job, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]
NOW = datetime(2026, 12, 18, 12, 7, tzinfo=UTC)
WINDOW = timedelta(hours=26)
RUN = datetime(2026, 12, 17, 21, 0, tzinfo=UTC)  # the latest daily run before NOW


@pytest.fixture
def monitoring(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("MONITORING_ENABLED", "on")
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _target(jw: JobWorld, slug: str = "acme") -> tuple[uuid.UUID, uuid.UUID]:
    """An active Amazon account with one published Kuinn listing (a `monitor_targets` row)."""
    tenant = jw.tenant(slug)
    account = f.marketplace_account(jw.conn, tenant, connected_by_user_id=jw.owner(slug))
    product = f.product(jw.conn, tenant)
    listing = f.listing(
        jw.conn,
        tenant,
        product,
        marketplace_account_id=account,
        first_published_at=NOW - timedelta(days=30),
        last_published_at=NOW - timedelta(days=30),
    )
    f.listing_item(jw.conn, tenant, listing, product)
    return tenant, account


def _pass(
    jw: JobWorld,
    tenant: uuid.UUID,
    account: uuid.UUID,
    finished: datetime,
    *,
    status: str = "succeeded",
    real: bool = True,
) -> None:
    result: dict[str, Any] = (
        {"watermark": finished.isoformat()} if real else {"stopped": "switch_off"}
    )
    columns: dict[str, Any] = {
        "kind": "monitor_pass",
        "entity_type": "monitor_pass",
        "entity_id": account,
        "status": status,
        "queued_at": finished - timedelta(minutes=1),
        "finished_at": finished,
    }
    if status == "succeeded":
        columns["result_json"] = result
    else:
        columns["error_report_json"] = {"errors": []}
    insert_job(jw.conn, tenant, **columns)


async def _check(now: datetime = NOW) -> dict[str, int]:
    from app.workers.periodic import check_alerts

    return await check_alerts(now)


def _lines(capture: Any) -> list[dict[str, Any]]:
    return [x for x in capture.lines() if x["message"] == "alert.monitor_pass_missed"]


async def test_on_and_stale_gives_one_alert_a_day(
    jobs_db: JobWorld, monitoring: None, log_lines: Any
) -> None:
    acme, stale = _target(jobs_db)
    bharat, fresh = _target(jobs_db, "bharat")
    _pass(jobs_db, acme, stale, NOW - WINDOW)
    _pass(jobs_db, bharat, fresh, NOW - WINDOW + timedelta(seconds=1))
    capture = log_lines()
    assert (await _check())["monitor_pass_missed"] == 1
    assert "monitor_pass_missed" not in await _check(NOW + timedelta(minutes=5))  # same day
    [line] = _lines(capture)
    assert (line["count"], line["total"], line["oldest_s"]) == ("1", "2", str(26 * 3600))
    assert "tenant_id" not in line and "account_id" not in line
    assert (await _check(NOW + timedelta(days=1)))["monitor_pass_missed"] == 1  # next day


async def test_fresh_pass_gives_none(jobs_db: JobWorld, monitoring: None) -> None:
    tenant, account = _target(jobs_db)
    _pass(jobs_db, tenant, account, NOW - WINDOW + timedelta(seconds=1))
    assert "monitor_pass_missed" not in await _check()


async def test_stopped_or_failed_pass_is_not_a_real_pass(
    jobs_db: JobWorld, monitoring: None
) -> None:
    tenant, account = _target(jobs_db)
    _pass(jobs_db, tenant, account, NOW - timedelta(days=3))
    _pass(jobs_db, tenant, account, NOW - timedelta(hours=4), real=False)  # stopped
    _pass(jobs_db, tenant, account, NOW - timedelta(hours=3), status="failed")
    assert (await _check())["monitor_pass_missed"] == 1


async def test_no_pass_yet_waits_then_counts_from_the_first_queued(
    jobs_db: JobWorld, monitoring: None
) -> None:
    tenant, account = _target(jobs_db)
    assert "monitor_pass_missed" not in await _check()  # never queued: its first run is due
    _pass(jobs_db, tenant, account, NOW - WINDOW - timedelta(hours=1), status="failed")
    assert (await _check())["monitor_pass_missed"] == 1  # queued 27 h ago, never succeeded


async def test_off_reads_nothing_and_sends_none(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import rollup

    tenant, account = _target(jobs_db)
    _pass(jobs_db, tenant, account, NOW - timedelta(days=3))

    async def no_read(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("read while monitoring is off")

    monkeypatch.setattr(rollup, "monitor_passes", no_read)
    assert "monitor_pass_missed" not in await _check()


async def test_monitor_passes_reads_each_account(jobs_db: JobWorld) -> None:
    from app.workers.rollup import PassSeen, monitor_passes, rollup_session

    tenant, account = _target(jobs_db)
    old, new = NOW - timedelta(days=2), NOW - timedelta(hours=2)
    _pass(jobs_db, tenant, account, old)
    _pass(jobs_db, tenant, account, new)
    _pass(jobs_db, tenant, account, NOW, real=False)
    async with rollup_session() as session:
        seen = await monitor_passes(session)
    minute = timedelta(minutes=1)
    assert seen == {(tenant, account): PassSeen(new, old - minute, NOW - minute)}


async def test_back_from_a_pause_waits_for_the_run_then_gets_the_slack(
    jobs_db: JobWorld, monitoring: None
) -> None:
    """W4-A1: an account with no pass queued for days, while another account's daily pass runs,
    is not alerted until the next run has queued it and 2 h have passed with no real pass."""
    acme, paused = _target(jobs_db)
    bharat, daily = _target(jobs_db, "bharat")
    _pass(jobs_db, acme, paused, NOW - timedelta(days=5))
    _pass(jobs_db, bharat, daily, RUN + timedelta(minutes=5))
    assert "monitor_pass_missed" not in await _check()  # the latest run did not queue it
    run = RUN + timedelta(days=1)
    _pass(jobs_db, bharat, daily, run + timedelta(minutes=5))
    _pass(jobs_db, acme, paused, run + timedelta(minutes=10), status="failed")  # queued 21:09
    assert "monitor_pass_missed" not in await _check(run + timedelta(minutes=15))
    assert (await _check(run + timedelta(hours=2, minutes=9)))["monitor_pass_missed"] == 1
