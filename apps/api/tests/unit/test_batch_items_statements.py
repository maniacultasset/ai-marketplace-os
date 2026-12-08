"""Week 1 item 5: every `BatchItemRepository` statement compiles, without a database, and names this
tenant for each tenant table it reads or writes (the `test_bulk_draft_repo_statements.py` check):
RLS alone would hide a dropped criterion. Each move is fenced on the state it leaves, the insert
is chunked, and the reaper's cross-tenant read selects columns only (no `message`)."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.db.guard import TENANT_INFO_KEY
from app.repositories.batch_items import INSERT_CHUNK, BatchItemRepository, due_batches
from sqlalchemy.dialects import postgresql

TENANT = UUID("11111111-1111-1111-1111-111111111111")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
NOW = datetime(2026, 12, 8, tzinfo=UTC)


class _Result:
    def all(self) -> list[Any]:
        return []

    def scalar_one_or_none(self) -> Any:
        return None

    def scalar_one(self) -> Any:
        return 0

    def scalars(self) -> list[Any]:
        return []


class _Session:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: TENANT}
        self.executed: list[Any] = []

    async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> _Result:
        self.executed.append(stmt)
        return _Result()


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return str(compiled), dict(compiled.params)


def tenant_bound(stmt: Any, table: str) -> bool:
    text, params = _sql(stmt)
    bound = [name for name, value in params.items() if value == TENANT]
    return any(f"{table}.tenant_id = %({name})s" in text for name in bound)


def repo(session: _Session) -> BatchItemRepository:
    return BatchItemRepository(session, TENANT)  # type: ignore[arg-type]


Call = Callable[[BatchItemRepository], Awaitable[Any]]
I = uuid4()  # noqa: E741 - an item id
CALLS: dict[str, tuple[Call, tuple[str, ...]]] = {
    "for_batch": (lambda r: r.for_batch(uuid4(), state="failed"), ("batch_items",)),
    "has_items": (lambda r: r.has_items(uuid4()), ("batch_items",)),
    "due": (lambda r: r.due(uuid4(), NOW), ("batch_items",)),
    "lock_queued": (lambda r: r.lock_queued([I]), ("batch_items",)),
    "claim": (lambda r: r.claim(I, uuid4(), uuid4()), ("batch_items",)),
    "skip": (lambda r: r.skip(I, "busy", NOW, uuid4()), ("batch_items",)),
    "for_job": (lambda r: r.for_job(uuid4()), ("batch_items",)),
    "finish": (
        lambda r: r.finish(
            I,
            uuid4(),
            state="failed",
            now=NOW,
            cost_usd=Decimal("0.1"),
            error_code="TIMEOUT",
            retryable=True,
            message="m",
        ),
        ("batch_items",),
    ),
    "park": (lambda r: r.park(uuid4()), ("batch_items",)),
    "park_ids": (lambda r: r.park(uuid4(), [I]), ("batch_items",)),
    "requeue_failed": (lambda r: r.requeue_failed(uuid4()), ("batch_items",)),
    "counts": (lambda r: r.counts(uuid4()), ("batch_items",)),
    "position_of": (lambda r: r.position_of(uuid4(), I), ("batch_items",)),
    "job_cost": (lambda r: r.job_cost(uuid4()), ("agent_runs",)),
    "failed_rows": (
        lambda r: r.failed_rows(uuid4(), after=3, limit=5),
        ("batch_items", "products"),
    ),
}


@pytest.mark.parametrize("name", list(CALLS))
async def test_every_statement_names_this_tenant(name: str) -> None:
    session = _Session()
    call, tables = CALLS[name]
    await call(repo(session))
    assert session.executed, name
    for stmt in session.executed:
        for table in tables:
            assert tenant_bound(stmt, table), (name, table, _sql(stmt)[0])


@pytest.mark.parametrize(
    ("name", "leaves"),
    [("claim", "queued"), ("skip", "queued"), ("finish", "drafting"), ("requeue_failed", "failed")],
)
async def test_each_move_is_fenced_on_the_state_it_leaves(name: str, leaves: str) -> None:
    session = _Session()
    await CALLS[name][0](repo(session))
    text, params = _sql(session.executed[0])
    assert text.startswith("UPDATE batch_items") and "batch_items.state = " in text
    assert leaves in params.values(), (name, params)


async def test_finish_is_fenced_on_the_rows_job_and_adds_the_cost() -> None:
    session = _Session()
    job = uuid4()
    await repo(session).finish(I, job, state="drafted", now=NOW, cost_usd=Decimal("0.2"))
    text, params = _sql(session.executed[0])
    assert "batch_items.job_run_id = " in text and job in params.values()
    assert "cost_usd=(batch_items.cost_usd + " in text


async def test_finish_refuses_a_state_a_drafting_row_cannot_take() -> None:
    with pytest.raises(ValueError, match="cannot end"):
        await repo(_Session()).finish(I, uuid4(), state="drafting", now=NOW, cost_usd=Decimal(0))


async def test_lock_queued_is_for_update_in_id_order() -> None:
    session = _Session()
    await repo(session).lock_queued([uuid4(), uuid4()])
    text, _ = _sql(session.executed[0])
    assert "FOR UPDATE" in text and "ORDER BY batch_items.id" in text


async def test_the_insert_is_chunked_and_ignores_any_conflict() -> None:
    session = _Session()
    items = [(n, uuid4(), "amazon") for n in range(2 * INSERT_CHUNK + 1)]
    await repo(session).add_many(uuid4(), items)
    assert len(session.executed) == 3
    text, _ = _sql(session.executed[0])
    assert "ON CONFLICT DO NOTHING" in text


async def test_empty_inputs_send_nothing() -> None:
    session = _Session()
    assert await repo(session).add_many(uuid4(), []) == 0
    assert await repo(session).lock_queued([]) == {}
    assert await repo(session).park(uuid4(), []) == 0
    assert session.executed == []


async def test_the_sweep_reads_columns_only() -> None:
    session = _Session()
    await due_batches(session, NOW)
    text, _ = _sql(session.executed[0])
    assert text.startswith("SELECT DISTINCT batch_items.tenant_id, batch_items.batch_id")
    assert "message" not in text and "next_attempt_at <= " in text
