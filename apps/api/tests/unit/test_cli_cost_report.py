"""M5-05: `ops cost-report` without a database: the arguments, the range rule, the text and its
unit costs, the exit codes, and that each statement reads one half-open UTC range. The sums over
real rows are the [DB] file `tests/integration/test_cli_cost_report.py`."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from app import cli
from app.workers import cost_report as module
from app.workers import rollup
from app.workers.cost_report import NOT_ANSWERED, TOP_SKUS, CostReport, report_lines
from app.workers.rollup import (
    BrandCost,
    GroupCost,
    ScanCost,
    SkuCost,
    WorkDone,
    scan_cost_row,
)
from sqlalchemy.dialects import postgresql

D = Decimal
START, END, TODAY = date(2026, 12, 1), date(2026, 12, 23), date(2026, 12, 24)
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]


def _scans() -> ScanCost:
    rows = [
        scan_cost_row("manual", scans=4, reused=2, failed=1, spend=D("0.02")),
        scan_cost_row("monitor", scans=0, reused=0, failed=0, spend=D(0)),
    ]
    gate = scan_cost_row("creation_gate", scans=1, reused=0, failed=0, spend=D("0.007"))
    return ScanCost(rows, gate, scan_cost_row(None, scans=4, reused=2, failed=1, spend=D("0.02")))


REPORT = CostReport(
    START,
    END,
    features=[
        GroupCost("creation", D("0.900000"), 9),
        GroupCost("bulk", D("0.300000"), 3),
        GroupCost("untagged", D("0.050000"), 2),
        GroupCost("fix", D("0.030000"), 3),
        GroupCost("health_scan", D("0.020000"), 4),
    ],
    marketplaces=[GroupCost("amazon", D("1.300000"), 21)],
    brands=[BrandCost(uuid4(), "acme", D("1.300000"), 21)],
    skus=[SkuCost("acme", "KTEST-1", D("1.300000"), 21)],
    scans=_scans(),
    work=WorkDone(drafts=3, rewrites=1, fixes=2),
)


def _lines(report: CostReport, today: date = TODAY) -> list[str]:
    return report_lines(report, today=today)


def test_the_totals_the_range_and_the_untagged_amount() -> None:
    lines = _lines(REPORT)
    assert lines[:4] == [
        "days (UTC)\t2026-12-01 to 2026-12-23",
        "total usd\t1.300000",
        "runs\t21",
        "untagged usd\t0.050000\t2 runs",
    ]
    assert "note\tthe last day is not over" not in lines
    assert "note\tthe last day is not over" in _lines(REPORT, today=END)
    tagged = replace(REPORT, features=REPORT.features[:2])
    assert _lines(tagged)[3] == "untagged usd\t0\t0 runs"


def test_the_cost_of_one() -> None:
    lines = _lines(REPORT)
    # creation and bulk over whole drafts and rewrites; fix over fix jobs
    assert "draft\t0.300000\t1.200000 over 4 drafts (3 whole, 1 of some sections)" in lines
    assert "fix\t0.015000\t0.030000 over 2 fix jobs" in lines
    assert "note\ta creation-gate scan counts as creation, a fix's own scans as fix" in lines
    none = _lines(replace(REPORT, work=WorkDone(0, 0, 0)))
    assert "fix\t-\t0.030000 over 0 fix jobs" in none


def test_the_scans_by_reason() -> None:
    lines = _lines(REPORT)
    assert "manual\t0.020000\t4\t2\t1\t0.005000\t0.010000" in lines
    assert "monitor\t0.000000\t0\t0\t0\t-\t-" in lines
    assert "total\t0.020000\t4\t2\t1\t0.005000\t0.010000" in lines
    assert any(line.startswith("creation gate (not in the total)\t0.007000\t1") for line in lines)


def test_a_range_older_than_the_jobs_gives_no_unit_cost() -> None:
    lines = _lines(replace(REPORT, scans=None, work=None))
    assert lines.count(NOT_ANSWERED) == 2
    before_the_cuts = lines[: lines.index("feature\tusd\truns")]
    assert not any(line.startswith(("draft\t", "fix\t", "manual\t")) for line in before_the_cuts)
    assert "creation\t0.900000\t9" in lines  # the cuts are still answered


def test_skus_past_the_top_are_one_line_and_a_sku_is_one_cell() -> None:
    skus = [SkuCost("acme", f"S{n}", D("0.010000"), 1) for n in range(TOP_SKUS)]
    skus[0] = SkuCost("acme", "A\tB\nC", D("0.010000"), 1)
    lines = _lines(replace(REPORT, skus=skus, features=[GroupCost("creation", D("2.000000"), 60)]))
    assert lines[-1] == "every other SKU\t1.500000\t10"
    assert "acme / A?B?C\t0.010000\t1" in lines
    assert not any(line.startswith("every other SKU") for line in _lines(REPORT))


# ---- the statements ----


class _Session:
    def __init__(self) -> None:
        self.sql: list[Any] = []

    async def execute(self, stmt: Any) -> Any:
        self.sql.append(stmt.compile(dialect=DIALECT))

        class Rows:
            def all(self) -> list[Any]:
                return []

            def one(self) -> tuple[int, int, int]:
                return 0, 0, 0

        return Rows()


async def test_every_cut_reads_the_whole_range_once() -> None:
    session: Any = _Session()
    got = await module.cost_report(session, START, END, today=TODAY)
    assert (got.total, got.runs) == (D("0.000000"), 0)
    # four cuts, two for the scans, one for the work done
    assert len(session.sql) == 7
    for compiled in session.sql:
        days = {v.isoformat() for v in compiled.params.values() if hasattr(v, "hour")}
        assert days == {"2026-12-01T00:00:00+00:00", "2026-12-24T00:00:00+00:00"}
    old: Any = _Session()
    report = await module.cost_report(old, date(2026, 6, 1), date(2026, 6, 2), today=TODAY)
    assert (report.scans, report.work, len(old.sql)) == (None, None, 4)


async def test_the_work_done_counts_no_job_that_calls_no_model() -> None:
    session: Any = _Session()
    await rollup.work_done(session, START, until=END)
    (compiled,) = session.sql
    text = str(compiled)
    assert "checked_event_id" in str(compiled.params) and "IS NULL" in text
    assert "auto_fix" in str(compiled.params)


async def test_a_range_that_ends_before_it_starts_is_refused() -> None:
    session: Any = _Session()
    for read in (
        rollup.cost_by_feature,
        rollup.cost_by_marketplace,
        rollup.cost_by_brand,
        rollup.cost_by_sku,
        rollup.work_done,
    ):
        with pytest.raises(ValueError, match="end must not be before day"):
            await read(session, END, until=START)
    assert session.sql == []


# ---- the command ----


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("--from", "2026-12-01"),
        ("--to", "2026-12-01"),
        ("--from", "yesterday", "--to", "2026-12-01"),
        ("--from", "2026-13-01", "--to", "2026-12-01"),
        ("--from", "2026-12-02", "--to", "2026-12-01"),
        ("--from", "2026-12-01", "--to", "2999-01-01"),
        ("--from", "2024-12-01", "--to", "2026-12-01"),
    ],
)
def test_bad_arguments_exit_2(args: tuple[str, ...], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as stopped:
        cli.main(["ops", "cost-report", *args])
    assert stopped.value.code == 2
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("start", "end", "why"),
    [
        (TODAY, TODAY, None),
        (date(2025, 12, 24), TODAY, None),
        (date(2025, 12, 23), TODAY, "more than 366 days"),
        (TODAY, END, "before --from"),
        (TODAY, date(2026, 12, 25), "after today"),
    ],
)
def test_the_range_rule(start: date, end: date, why: str | None) -> None:
    got = cli._bad_range(start, end, TODAY)
    assert (got is None) if why is None else (got is not None and why in got)


def _scope(monkeypatch: pytest.MonkeyPatch, result: Any) -> list[Any]:
    from app.db import session as db_session

    seen: list[Any] = []

    @asynccontextmanager
    async def scope() -> AsyncIterator[str]:
        yield "platform-session"

    async def read(session: Any, start: date, end: date, *, today: date) -> Any:
        seen.append((session, start, end, today))
        if isinstance(result, Exception):
            raise result
        return result

    async def dispose() -> None:
        seen.append("disposed")

    monkeypatch.setattr(rollup, "rollup_session", scope)
    monkeypatch.setattr(db_session, "dispose_engine", dispose)
    monkeypatch.setattr(module, "cost_report", read)
    return seen


async def test_it_reads_through_the_rollup_session(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _scope(monkeypatch, REPORT)
    assert await cli.run_cost_report(START, END, today=TODAY) == cli.EXIT_OK
    out = capsys.readouterr()
    assert out.out.splitlines() == _lines(REPORT)
    assert out.err == "ops cost-report: 21 run(s), 1.300000 usd\n"
    assert seen == [("platform-session", START, END, TODAY), "disposed"]


async def test_a_failure_names_the_class_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen = _scope(monkeypatch, RuntimeError("postgresql://user:secret@host/db"))
    assert await cli.run_cost_report(START, END, today=TODAY) == cli.EXIT_FAILED
    out = capsys.readouterr()
    assert out.err.startswith("ops cost-report: failed (RuntimeError") and "secret" not in out.err
    assert out.out == "" and seen[-1] == "disposed"
