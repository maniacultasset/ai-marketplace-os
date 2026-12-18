"""W3 SPEND-02: `BudgetRepository.spend_by_tag` without a database.

- The tag picks its column from the closed `SPEND_TAG_COLUMNS` map; anything else is refused
  before SQL.
- One statement: the tenant named on `agent_runs`, the half-open UTC bounds, a ranking inside the
  tagged lines only (NULL is its own partition, so the untagged line never counts toward the
  limit), and the fold past `SPEND_SKU_LIMIT` (Q30) in SQL, for `sku` only.
- The rows become `TagSpendRow` lines, NULL kept as `None`, a real SKU called "other" kept as a
  line, and the folded line as `other`; the lines sum to the whole.

The sums over real rows are the [DB] file `tests/integration/test_budget_spend_by_tag_db.py`.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any, get_args
from uuid import UUID

import pytest
from app.core.spend_view import MAX_SPEND_DAYS, SPEND_SKU_LIMIT
from app.repositories.budget import (
    SPEND_TAG_COLUMNS,
    SPEND_TAG_LIMITS,
    SPEND_TAGS,
    BudgetRepository,
    FoldedSpend,
    SpendTag,
    TagSpend,
    TagSpendRow,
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


def _sql(tag: str, start: date = START, end: date = D) -> tuple[str, dict[str, Any]]:
    compiled = _repo().spend_by_tag_stmt(tag, start, end).compile(dialect=DIALECT)  # type: ignore[arg-type]
    return str(compiled), dict(compiled.params)


def test_the_tag_vocabulary_is_closed() -> None:
    assert set(SPEND_TAGS) == set(get_args(SpendTag)) == {"feature", "marketplace", "sku"}
    assert set(SPEND_TAG_COLUMNS) == set(SPEND_TAGS)
    assert {tag: col.key for tag, col in SPEND_TAG_COLUMNS.items()} == {
        "feature": "feature",
        "marketplace": "marketplace",
        "sku": "sku",
    }
    assert dict(SPEND_TAG_LIMITS) == {"sku": SPEND_SKU_LIMIT}
    assert SPEND_SKU_LIMIT == 50  # Q30 default


@pytest.mark.parametrize("bad", ["agent_name", "tenant_id", "sku; DROP TABLE agent_runs", ""])
async def test_an_unknown_tag_is_refused_before_sql(bad: str) -> None:
    session = _Session()
    with pytest.raises(ValueError, match="not a spend tag"):
        await _repo(session).spend_by_tag(bad, START, D)  # type: ignore[arg-type]
    assert session.executed == []


@pytest.mark.parametrize("tag", SPEND_TAGS)
def test_names_the_tenant_and_reads_the_utc_bounds(tag: str) -> None:
    sql, params = _sql(tag)
    assert sql.count("FROM agent_runs") == 1
    assert "agent_runs.tenant_id = %(tenant_id_1)s" in sql and params["tenant_id_1"] == TENANT
    assert "job_runs" not in sql
    bounds = sorted(v.isoformat() for v in params.values() if hasattr(v, "tzinfo"))
    assert bounds == ["2026-12-08T00:00:00+00:00", "2026-12-15T00:00:00+00:00"]
    assert f"GROUP BY agent_runs.{tag})" in sql


@pytest.mark.parametrize("tag", SPEND_TAGS)
def test_null_is_its_own_partition_of_the_ranking(tag: str) -> None:
    sql, _ = _sql(tag)
    assert f"row_number() OVER (PARTITION BY agent_runs.{tag} IS NULL ORDER BY" in sql


def test_sku_folds_past_the_limit_in_sql() -> None:
    sql, params = _sql("sku")
    assert "by_tag.key IS NOT NULL AND by_tag.rank > %(rank_1)s AS folded" in sql
    assert params["rank_1"] == SPEND_SKU_LIMIT
    assert "GROUP BY CASE WHEN ranked.folded THEN NULL ELSE ranked.key END, ranked.folded" in sql
    assert "LIMIT" not in sql  # the fold bounds the rows, never a cut that drops spend


@pytest.mark.parametrize("tag", ["feature", "marketplace"])
def test_closed_tags_never_fold(tag: str) -> None:
    sql, params = _sql(tag)
    assert "false AS folded" in sql
    assert "rank_1" not in params


@pytest.mark.parametrize("tag", SPEND_TAGS)
def test_range_limits(tag: SpendTag) -> None:
    _sql(tag, D - timedelta(days=MAX_SPEND_DAYS - 1), D)
    with pytest.raises(ValueError, match="31"):
        _sql(tag, D - timedelta(days=MAX_SPEND_DAYS), D)
    with pytest.raises(ValueError, match="after"):
        _sql(tag, D, D - timedelta(days=1))


async def test_rows_keep_null_and_a_real_other_sku_and_fold_separately() -> None:
    session = _Session(
        [
            ("KTEST-1", False, "0.300000", 3, 1),
            ("other", False, "0.200000", 2, 1),
            (None, False, "0.050000", 4, 1),
            (None, True, "0.010000", 5, 3),
        ]
    )
    got = await _repo(session).spend_by_tag("sku", START, D)
    assert got == TagSpend(
        [
            TagSpendRow("KTEST-1", Decimal("0.300000"), 3),
            TagSpendRow("other", Decimal("0.200000"), 2),
            TagSpendRow(None, Decimal("0.050000"), 4),
        ],
        FoldedSpend(3, Decimal("0.010000"), 5),
    )
    assert got.spent == Decimal("0.560000")


async def test_no_fold_is_none_and_nothing_spent_is_empty() -> None:
    got = await _repo(_Session([("creation", False, "0.100000", 2, 1)])).spend_by_tag(
        "feature", START, D
    )
    assert got.other is None and got.spent == Decimal("0.100000")
    empty = await _repo(_Session([])).spend_by_tag("marketplace", START, D)
    assert empty == TagSpend([], None) and empty.spent == Decimal("0")
