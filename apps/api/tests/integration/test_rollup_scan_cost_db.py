"""[DB] W3 SPEND-09: `rollup.scan_cost` on real rows, in the read-only platform session (run in the
W3 Docker batch).

- Sums: each reason's spend is the runs of its scans' own `health_scan` jobs, across tenants;
  failed scans' runs count in the spend and the scan counts as failed; an `unavailable` scan is
  neither a scan nor failed.
- Reuse: a succeeded scan whose job result names `reused_scan_id` counts in `reused`.
- The creation gate is its own line from `health_scans.cost_usd`, out of the total. It is seeded
  in a `listing_generate` job, where the gate's model call runs (no app code stores a gate scan
  row today), and that job's content and health runs reach no line.
- A fix re-score (`fix_verify` inside the fix's `listing_generate` job) is on no line: neither its
  count nor its runs; a `fix_verify` scan of its own `health_scan` job (verify.py) is.
- Tenant matched: another tenant's run that names a scan job of this one adds nothing.
- UTC bounds: a scan that ended a second before the range is out, one at its start in.
- A scan job with no `health_scans` row is not counted; past the 90-day cutoff the answer is None.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from .ai_spend_support import generate_job, run, scan_job, scan_row
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]

DAY = datetime(2026, 12, 14, 0, 0, tzinfo=UTC)
NOON = DAY + timedelta(hours=12)
LATE = DAY - timedelta(seconds=1)


async def _cost(start: Any, end: Any, today: Any) -> Any:
    from app.workers.rollup import rollup_session, scan_cost

    async with rollup_session() as session:
        return await scan_cost(session, start, end, today=today)


def _scan(
    jobs_db: JobWorld,
    slug: str,
    *,
    at: datetime,
    reason: str = "manual",
    status: str = "succeeded",
    spend: tuple[str, ...] = (),
    reused: bool = False,
    gate_cost: str = "0",
    in_generate: bool = False,
) -> Any:
    """One scan and its job's runs. `in_generate`: the scan is stored inside a
    `listing_generate` job (the creation gate, a fix re-score), as the system writes them."""
    conn = jobs_db.conn
    tenant = jobs_db.tenant(slug)
    job_status = "failed" if status == "failed" else "succeeded"
    if in_generate:
        job = generate_job(conn, tenant, at=at, status=job_status)
    else:
        job = scan_job(conn, tenant, at=at, status=job_status, reason=reason, reused=reused)
    scan_row(conn, tenant, at=at, reason=reason, status=status, job=job, cost=gate_cost)
    for usd in spend:
        run(conn, tenant, usd, at, job=job, agent="health")
    return job


def _world(jobs_db: JobWorld) -> None:
    first = _scan(jobs_db, "acme", at=NOON, spend=("0.004", "0.002"))
    _scan(jobs_db, "acme", at=NOON, reused=True)
    _scan(jobs_db, "bharat", at=DAY, spend=("0.010",))  # another tenant, at the range start
    _scan(jobs_db, "acme", at=NOON, status="failed", spend=("0.003",))
    _scan(jobs_db, "acme", at=NOON, status="unavailable", spend=("0.001",))
    _scan(jobs_db, "acme", at=NOON, reason="monitor", spend=("0.005",))
    _scan(jobs_db, "acme", at=LATE, spend=("9.000",))  # a second before the range
    # the gate inside a listing generation: its health run (0.007) and content run (0.300) are
    # the generation's; the gate line reads health_scans.cost_usd
    gate_job = _scan(
        jobs_db,
        "acme",
        at=NOON,
        reason="creation_gate",
        spend=("0.007",),
        gate_cost="0.0070",
        in_generate=True,
    )
    conn = jobs_db.conn
    acme = jobs_db.tenant("acme")
    run(conn, acme, "0.300", NOON, job=gate_job, agent="content")
    # a fix_verify scan of its own health_scan job (verify.py) counts on its line
    _scan(jobs_db, "acme", at=NOON, reason="fix_verify", spend=("0.010",))
    # fix re-scores inside the fix jobs (listing_generate): on no line, count nor spend
    for _ in range(3):
        _scan(
            jobs_db,
            "acme",
            at=NOON,
            reason="fix_verify",
            spend=("0.004",),
            gate_cost="0.004",
            in_generate=True,
        )
    # another tenant's run naming acme's scan job: the joins are tenant matched
    run(conn, jobs_db.tenant("bharat"), "0.777", NOON, job=first, agent="health")
    # a scan job still running: no health_scans row, its run is not counted
    running = scan_job(conn, acme, at=NOON, status="running", reserved="0.05")
    run(conn, acme, "0.500", NOON, job=running, agent="health")


async def test_sums_reuse_failed_and_the_gate(jobs_db: JobWorld) -> None:
    _world(jobs_db)
    out = await _cost(DAY.date(), DAY.date(), DAY.date())
    assert out is not None
    rows = {r.reason: r for r in out.rows}
    manual = rows["manual"]
    # acme 2 succeeded (one reused) + bharat 1; failed 1; unavailable neither
    assert (manual.scans, manual.reused, manual.failed) == (3, 1, 1)
    assert manual.spend_usd == Decimal("0.020000")  # 0.006 + 0.010 + 0.003 + 0.001
    assert manual.per_scan_usd == Decimal("0.006667")
    assert manual.per_engine_scan_usd == Decimal("0.010000")
    monitor = rows["monitor"]
    assert (monitor.scans, monitor.spend_usd) == (1, Decimal("0.005000"))
    assert rows["bulk"].scans == 0 and rows["bulk"].spend_usd == Decimal("0")
    fix = rows["fix_verify"]
    assert (fix.scans, fix.reused, fix.failed) == (1, 0, 0)  # the 3 fix re-scores are out
    assert fix.spend_usd == Decimal("0.010000") and fix.per_scan_usd == Decimal("0.010000")
    assert out.gate is not None
    assert (out.gate.scans, out.gate.spend_usd) == (1, Decimal("0.007000"))
    # the gate and the generation's runs stay out
    assert out.total.spend_usd == Decimal("0.035000")
    assert (out.total.scans, out.total.reused, out.total.failed) == (5, 1, 1)


async def test_utc_bounds(jobs_db: JobWorld) -> None:
    _world(jobs_db)
    before = await _cost(LATE.date(), LATE.date(), DAY.date())
    assert before is not None
    assert before.total.scans == 1 and before.total.spend_usd == Decimal("9.000000")
    two_days = await _cost(LATE.date(), DAY.date(), DAY.date())
    assert two_days is not None and two_days.total.spend_usd == Decimal("9.035000")


async def test_past_the_cutoff_is_none(jobs_db: JobWorld) -> None:
    _world(jobs_db)
    from app.workers.rollup import SCAN_COST_DAYS

    start = DAY.date() - timedelta(days=SCAN_COST_DAYS)
    assert await _cost(start, DAY.date(), DAY.date()) is None
    kept = await _cost(start + timedelta(days=1), DAY.date(), DAY.date())
    assert kept is not None and kept.total.scans == 6
