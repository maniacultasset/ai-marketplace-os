"""M5-05 [DB]: `ops cost-report` on seeded runs, as the read-only platform role: the range takes the
runs of its UTC days only, each of the four cuts sums to the total, the same SKU text in two brands
is two rows, an untagged run is never lost, and the cost of one draft, fix and scan."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from app import cli
from psycopg.types.json import Jsonb

from .ai_spend_support import generate_job, run, scan_job, scan_row
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]

START, END = date(2026, 12, 14), date(2026, 12, 15)
FIRST = datetime(2026, 12, 14, tzinfo=UTC)  # the first second of the range
LAST = datetime(2026, 12, 15, 23, 59, 59, tzinfo=UTC)  # the last one
D = Decimal


def _job(jw: JobWorld, at: datetime, payload: dict[str, Any], status: str = "succeeded") -> Any:
    job = generate_job(jw.conn, jw.tenant("acme"), at=at, status=status)
    with jw.conn.transaction():
        jw.conn.execute("SET LOCAL session_replication_role = replica")
        jw.conn.execute(
            "UPDATE job_runs SET payload_json = %s WHERE id = %s", [Jsonb(payload), job]
        )
    return job


def _seed(jw: JobWorld) -> None:
    conn, acme, bharat = jw.conn, jw.tenant("acme"), jw.tenant("bharat")
    amazon: dict[str, Any] = {"marketplace": "amazon", "sku": "KTEST-1"}
    # one second outside each end
    run(conn, acme, "9", FIRST - timedelta(seconds=1), feature="creation", **amazon)
    run(conn, acme, "9", LAST + timedelta(seconds=1), feature="creation", **amazon)
    # the two sides of the midnight inside the range, the same SKU text in two brands
    draft = _job(jw, FIRST, {})
    run(conn, acme, "0.200", FIRST, job=draft, feature="creation", **amazon)
    run(conn, bharat, "0.100", LAST, feature="bulk", **amazon)
    run(conn, bharat, "0.050", FIRST)  # no tag at all
    _job(jw, LAST, {"mode": "sections"})
    _job(jw, FIRST, {"mode": "auto_fix"})  # no model call
    _job(jw, FIRST, {}, status="failed")  # no draft
    _job(jw, FIRST - timedelta(seconds=1), {})  # the day before
    # two fixes, one refused; the job that applies the first is not a third
    fix = _job(jw, FIRST, {"mode": "health_fix"})
    run(conn, acme, "0.030", FIRST, job=fix, agent="health", feature="fix", **amazon)
    _job(jw, LAST, {"mode": "health_fix"}, status="failed")
    _job(jw, LAST, {"mode": "health_fix", "checked_event_id": "x"})
    scan = scan_job(conn, acme, at=LAST, reason="monitor")
    scan_row(conn, acme, at=LAST, reason="monitor", job=scan)
    run(
        conn,
        acme,
        "0.004",
        LAST,
        job=scan,
        agent="health",
        feature="health_scan",
        marketplace="flipkart",
        sku="KTEST-2",
    )


async def _report(start: date, end: date) -> Any:
    from app.workers.cost_report import cost_report
    from app.workers.rollup import rollup_session

    async with rollup_session() as session:
        return await cost_report(session, start, end, today=end)


async def test_every_cut_sums_to_the_total(jobs_db: JobWorld) -> None:
    _seed(jobs_db)
    got = await _report(START, END)
    assert (got.total, got.runs) == (D("0.384000"), 5)
    for cut in (got.features, got.marketplaces, got.brands, got.skus):
        assert sum(row.cost_usd for row in cut) == got.total
        assert sum(row.runs for row in cut) == got.runs
    assert {(g.key, g.cost_usd) for g in got.features} == {
        ("creation", D("0.200000")),
        ("bulk", D("0.100000")),
        ("untagged", D("0.050000")),
        ("fix", D("0.030000")),
        ("health_scan", D("0.004000")),
    }
    assert {(s.slug, s.sku, s.cost_usd, s.runs) for s in got.skus} == {
        ("acme", "KTEST-1", D("0.230000"), 2),
        ("bharat", "KTEST-1", D("0.100000"), 1),
        ("bharat", "untagged", D("0.050000"), 1),
        ("acme", "KTEST-2", D("0.004000"), 1),
    }
    # a range is the days, not a sum of top lists: one day leaves the other out
    assert (await _report(START, START)).total == D("0.280000")
    assert (await _report(END, END)).total == D("0.104000")


async def test_the_cost_of_one(jobs_db: JobWorld) -> None:
    _seed(jobs_db)
    got = await _report(START, END)
    assert (got.work.drafts, got.work.rewrites, got.work.fixes) == (1, 1, 2)
    monitor = next(row for row in got.scans.rows if row.reason == "monitor")
    assert (monitor.scans, monitor.per_scan_usd) == (1, D("0.004000"))


def test_main_prints_it(jobs_db: JobWorld, capsys: pytest.CaptureFixture[str]) -> None:
    today = datetime.now(UTC)
    run(jobs_db.conn, jobs_db.tenant("acme"), "0.25", today, feature="creation", sku="KTEST-9")
    day = today.date().isoformat()
    assert cli.main(["ops", "cost-report", "--from", day, "--to", day]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "total usd\t0.250000\n" in out and "acme / KTEST-9\t0.250000\t1\n" in out
    assert str(jobs_db.tenant("acme")) not in out
