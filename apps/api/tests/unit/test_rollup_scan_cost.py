"""W3 SPEND-09: the pure parts of `rollup.scan_cost` without a database.

- The per-scan arithmetic: divisors of 0 are None, reuse lowers the cost per scan but not per
  engine scan, 6-place Decimal rounding, counts checked.
- The cutoff is the rollup's own `SCAN_COST_DAYS` (90): a start 90 or more days back reads
  nothing and answers None. It is not what retention keeps (failed chains live 180 days).
- The statements: tenant matched on every join, only the `health_scans` columns granted to
  `app_platform_ro` (0042), the reuse key from the job result, half-open UTC bounds.
- The rows: fixed order, a zero row for a reason with no scan, the gate on its own line and out of
  the total.

The sums over real rows are the [DB] file `tests/integration/test_rollup_scan_cost_db.py`.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from app.repositories import retention
from app.workers import rollup
from app.workers.rollup import (
    GATE_REASON,
    SCAN_COST_DAYS,
    SCAN_COST_REASONS,
    scan_cost_kept,
    scan_cost_row,
)
from sqlalchemy.dialects import postgresql

TODAY = date(2026, 12, 14)
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
# the 0042 column grant of app_platform_ro on health_scans
GRANTED = {
    "id",
    "tenant_id",
    "reason",
    "status",
    "score",
    "band",
    "coverage",
    "confidence",
    "checks_version",
    "engine_version",
    "cost_usd",
    "created_at",
    "job_run_id",
}


# ---- arithmetic ----


def test_zero_divisors_are_none() -> None:
    row = scan_cost_row("manual", scans=0, reused=0, failed=2, spend=Decimal("0.01"))
    assert row.per_scan_usd is None and row.per_engine_scan_usd is None
    assert row.spend_usd == Decimal("0.010000")


def test_all_reused() -> None:
    row = scan_cost_row("bulk", scans=4, reused=4, failed=0, spend=Decimal("0"))
    assert row.per_scan_usd == Decimal("0.000000") and row.per_engine_scan_usd is None


def test_reuse_lowers_per_scan_not_per_engine_scan() -> None:
    row = scan_cost_row("manual", scans=4, reused=2, failed=0, spend=Decimal("0.02"))
    assert row.per_scan_usd == Decimal("0.005000")
    assert row.per_engine_scan_usd == Decimal("0.010000")


def test_six_place_decimal_rounding() -> None:
    row = scan_cost_row("monitor", scans=3, reused=0, failed=0, spend=Decimal("0.01"))
    assert row.per_scan_usd == Decimal("0.003333") and isinstance(row.per_scan_usd, Decimal)
    sub_cent = scan_cost_row("monitor", scans=1, reused=0, failed=0, spend=Decimal("0.0008"))
    assert sub_cent.per_scan_usd == Decimal("0.000800")


@pytest.mark.parametrize(
    ("scans", "reused", "failed"), [(1, 2, 0), (1, 0, -1), (-1, 0, 0), (0, -1, 0)]
)
def test_counts_checked(scans: int, reused: int, failed: int) -> None:
    with pytest.raises(ValueError):
        scan_cost_row("manual", scans=scans, reused=reused, failed=failed, spend=Decimal("0"))


# ---- the rollup's own cutoff ----


def test_the_cutoff_is_the_rollups_own_rule() -> None:
    assert SCAN_COST_DAYS == 90
    # never answers past the succeeded-job purge, and is shorter than the failed chains' keep:
    # the 90 is this rollup's rule, not what the data allows
    assert SCAN_COST_DAYS <= retention.JOB_DAYS < retention.FAILED_JOB_DAYS


@pytest.mark.parametrize(
    ("back", "kept"), [(0, True), (1, True), (89, True), (90, False), (91, False), (400, False)]
)
def test_cutoff_boundary(back: int, kept: bool) -> None:
    assert scan_cost_kept(TODAY - timedelta(days=back), TODAY) is kept


# ---- the reads ----


class _Session:
    def __init__(self, counts: list[tuple[Any, ...]], spend: list[tuple[Any, ...]]) -> None:
        self.results = [counts, spend]
        self.executed: list[Any] = []

    async def execute(self, stmt: Any) -> Any:
        self.executed.append(stmt)
        rows = self.results[len(self.executed) - 1]

        class _R:
            def all(self) -> list[tuple[Any, ...]]:
                return rows

        return _R()


async def _run(session: _Session, start: date = TODAY, end: date = TODAY) -> Any:
    return await rollup.scan_cost(session, start, end, today=TODAY)  # type: ignore[arg-type]


async def test_past_the_cutoff_reads_nothing() -> None:
    session = _Session([], [])
    assert await _run(session, TODAY - timedelta(days=SCAN_COST_DAYS)) is None
    assert session.executed == []


async def test_start_after_end_refused() -> None:
    with pytest.raises(ValueError):
        await _run(_Session([], []), TODAY, TODAY - timedelta(days=1))


async def test_rows_are_fixed_and_the_gate_stays_out_of_the_total() -> None:
    counts = [
        ("manual", 4, 2, 1, Decimal("0")),
        ("bulk", 2, 0, 0, Decimal("0")),
        (GATE_REASON, 5, 0, 1, Decimal("0.0200")),
    ]
    spend = [("manual", Decimal("0.020000")), ("bulk", Decimal("0.010000"))]
    out = await _run(_Session(counts, spend))
    assert [r.reason for r in out.rows] == list(SCAN_COST_REASONS)
    assert SCAN_COST_REASONS == ("manual", "bulk", "monitor", "fix_verify")
    assert out.rows[2].scans == 0 and out.rows[2].per_scan_usd is None
    assert out.gate is not None and out.gate.reason == GATE_REASON
    assert out.gate.spend_usd == Decimal("0.020000") and out.gate.scans == 5
    assert out.total.reason is None
    assert (out.total.scans, out.total.reused, out.total.failed) == (6, 2, 1)
    assert out.total.spend_usd == Decimal("0.030000")
    assert out.total.per_engine_scan_usd == Decimal("0.007500")


async def test_no_gate_scan_is_none() -> None:
    out = await _run(_Session([], []))
    assert out.gate is None
    assert out.total.scans == 0 and out.total.per_scan_usd is None


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return str(compiled), dict(compiled.params)


async def test_statements_match_the_tenant_and_read_granted_columns() -> None:
    session = _Session([], [])
    await _run(session, TODAY - timedelta(days=6))
    (counts_sql, counts_params), (spend_sql, spend_params) = (_sql(s) for s in session.executed)
    for sql in (counts_sql, spend_sql):
        assert "job_runs.tenant_id = health_scans.tenant_id" in sql
        assert "job_runs.id = health_scans.job_run_id" in sql
        used = {part.split()[0].strip("(),") for part in sql.split("health_scans.")[1:]}
        assert used <= GRANTED, used - GRANTED
    assert "agent_runs.tenant_id = job_runs.tenant_id" in spend_sql
    assert "agent_runs.job_id = job_runs.id" in spend_sql
    assert "job_runs.kind = %(kind_1)s" in spend_sql and spend_params["kind_1"] == "health_scan"
    assert "job_runs.result_json ? %(result_json_1)s" in counts_sql
    assert counts_params["result_json_1"] == "reused_scan_id"
    assert "LEFT OUTER JOIN job_runs" in counts_sql
    for params in (counts_params, spend_params):
        bounds = sorted(v.isoformat() for v in params.values() if hasattr(v, "tzinfo"))
        assert bounds == ["2026-12-08T00:00:00+00:00", "2026-12-15T00:00:00+00:00"]


async def test_reason_lines_count_only_scans_of_their_own_scan_job() -> None:
    """A fix re-score (`fix_verify`, written inside the fix's `listing_generate` job) has no
    `health_scan` job runs to add to the spend, so it must not count as a scan either: the count
    and the spend of a reason line cover the same scans. The gate keeps every scan of its own."""
    session = _Session([], [])
    await _run(session)
    counts_sql, counts_params = _sql(session.executed[0])
    where = counts_sql.split("WHERE", 1)[1]
    assert "health_scans.reason = %(reason_1)s OR job_runs.kind = %(kind_1)s" in where
    assert counts_params["reason_1"] == GATE_REASON
    assert counts_params["kind_1"] == "health_scan"
