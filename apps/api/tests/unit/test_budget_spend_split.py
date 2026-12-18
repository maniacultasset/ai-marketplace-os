"""W3 SPEND-01: `BudgetRepository.spend_by_day` and `.spend_by_agent` without a database.

Both name the tenant on every tenant table they read (`agent_runs`, and the `job_runs` of the
scan rule), split each run by one CASE on `_scan_job_ids` (never `NOT IN`, which would drop a
job-less run from both parts), read the half-open UTC bounds of the range, and refuse a reversed
range or one past `MAX_SPEND_DAYS` before any SQL. The sums over real rows are the [DB] file
`tests/integration/test_budget_spend_split_db.py`.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from app.core.spend_view import MAX_SPEND_DAYS
from app.repositories.budget import (
    AgentSpendRow,
    BudgetRepository,
    DaySpendRow,
    spend_bounds,
)
from sqlalchemy.dialects import postgresql

TENANT = UUID("11111111-1111-1111-1111-111111111111")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
D = date(2026, 12, 14)
START = date(2026, 12, 8)


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows


class _Session:
    def __init__(self, rows: list[tuple[Any, ...]] | None = None) -> None:
        self.info: dict[str, Any] = {}
        self.rows = rows or []
        self.executed: list[Any] = []

    async def execute(self, stmt: Any) -> _Rows:
        self.executed.append(stmt)
        return _Rows(self.rows)


def _repo(session: _Session | None = None) -> BudgetRepository:
    return BudgetRepository(session or _Session(), TENANT)  # type: ignore[arg-type]


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return str(compiled), dict(compiled.params)


def _bound(sql: str, params: dict[str, Any], column: str) -> list[Any]:
    """The bound values compared to `column` (`column = %(name)s`)."""
    return [params[part.split(")s", 1)[0]] for part in sql.split(f"{column} = %(")[1:]]


def _statements() -> list[tuple[str, Any]]:
    return [
        ("by_day", _repo().spend_by_day_stmt(START, D)),
        ("by_agent", _repo().spend_by_agent_stmt(START, D)),
    ]


@pytest.mark.parametrize(("name", "stmt"), _statements())
def test_names_the_tenant_on_both_tables(name: str, stmt: Any) -> None:
    sql, params = _sql(stmt)
    # agent_runs once (the outer read); job_runs once per CASE (drafting, scan)
    assert _bound(sql, params, "agent_runs.tenant_id") == [TENANT]
    assert set(_bound(sql, params, "job_runs.tenant_id")) == {TENANT}
    assert set(_bound(sql, params, "job_runs.kind")) == {"health_scan"}


@pytest.mark.parametrize(("name", "stmt"), _statements())
def test_split_is_one_case_never_not_in(name: str, stmt: Any) -> None:
    sql, _ = _sql(stmt)
    assert "NOT IN" not in sql
    assert "NOT EXISTS" not in sql
    assert sql.count("CASE WHEN (agent_runs.job_id IN (SELECT job_runs.id") == 2
    # the drafting part is the ELSE of the scan predicate: a NULL job_id lands there
    assert "ELSE agent_runs.cost_usd END" in sql


@pytest.mark.parametrize(("name", "stmt"), _statements())
def test_reads_the_half_open_utc_bounds(name: str, stmt: Any) -> None:
    _, params = _sql(stmt)
    bounds = sorted(v.isoformat() for v in params.values() if hasattr(v, "tzinfo"))
    assert bounds == ["2026-12-08T00:00:00+00:00", "2026-12-15T00:00:00+00:00"]


def test_by_day_groups_by_the_utc_day() -> None:
    sql, params = _sql(_repo().spend_by_day_stmt(START, D))
    assert "CAST(timezone(%(timezone_2)s, agent_runs.started_at) AS DATE)" in sql
    assert params["timezone_2"] == "UTC"
    assert "GROUP BY CAST(" in sql and "ORDER BY CAST(" in sql


def test_by_agent_orders_by_spend_then_name() -> None:
    sql, _ = _sql(_repo().spend_by_agent_stmt(START, D))
    assert "GROUP BY agent_runs.agent_name" in sql
    order = sql.split("ORDER BY", 1)[1]
    assert "DESC" in order and order.strip().endswith("agent_runs.agent_name")


@pytest.mark.parametrize("which", ["by_day", "by_agent"])
def test_range_limits(which: str) -> None:
    def build(start: date, end: date) -> Any:
        repo = _repo()
        if which == "by_day":
            return repo.spend_by_day_stmt(start, end)
        return repo.spend_by_agent_stmt(start, end)

    assert MAX_SPEND_DAYS == 31
    build(D, D)  # one day
    build(D - timedelta(days=MAX_SPEND_DAYS - 1), D)  # 31 days inclusive
    with pytest.raises(ValueError, match="31"):
        build(D - timedelta(days=MAX_SPEND_DAYS), D)
    with pytest.raises(ValueError, match="after"):
        build(D, D - timedelta(days=1))


async def test_a_refused_range_reads_nothing() -> None:
    session = _Session()
    with pytest.raises(ValueError):
        await _repo(session).spend_by_day(D, START)
    with pytest.raises(ValueError):
        await _repo(session).spend_by_agent(D - timedelta(days=40), D)
    assert session.executed == []


def test_spend_bounds() -> None:
    lo, hi = spend_bounds(D, D)
    assert (lo.isoformat(), hi.isoformat()) == (
        "2026-12-14T00:00:00+00:00",
        "2026-12-15T00:00:00+00:00",
    )


async def test_rows_become_decimal_dataclasses() -> None:
    session = _Session([(D, "0.120000", "0.020000")])
    assert await _repo(session).spend_by_day(START, D) == [
        DaySpendRow(D, Decimal("0.120000"), Decimal("0.020000"))
    ]
    session.rows = [("health", "0.010000", "0.030000", 4)]
    assert await _repo(session).spend_by_agent(START, D) == [
        AgentSpendRow("health", Decimal("0.010000"), Decimal("0.030000"), 4)
    ]


async def test_nothing_spent_is_an_empty_list() -> None:
    assert await _repo(_Session([])).spend_by_day(START, D) == []
    assert await _repo(_Session([])).spend_by_agent(START, D) == []
