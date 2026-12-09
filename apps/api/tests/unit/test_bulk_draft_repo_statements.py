"""v2-2 T13 + T24 5(b) (AC5): every new bulk draft read names this tenant in its own statement.

RLS alone would hide a dropped `tenant_id` criterion (the isolation file under `app_rw` sees no
foreign row either way), so each repository read is compiled here, without a database, and every
statement must carry the base criterion (`tenant_id = <this tenant>`) for each tenant table it
reads. The guard-must-fail pair: a statement built without the criterion fails the same check.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.db.guard import TENANT_INFO_KEY
from app.db.models.ops import JobRun
from app.repositories.batches import BatchRepository
from app.repositories.budget import DRAFTING_KINDS, RESERVING_KINDS, global_unstarted
from app.repositories.jobs import JobRunRepository
from app.repositories.listings import ListingRepository
from app.repositories.products import ProductRepository
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

TENANT = UUID("11111111-1111-1111-1111-111111111111")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
PAIRS = [(uuid4(), "amazon"), (uuid4(), "flipkart")]


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def all(self) -> list[Any]:
        return self.rows

    def scalar_one_or_none(self) -> Any:
        return None

    def scalars(self) -> list[Any]:
        return []


class _Session:
    """Records the statements a repository executes; the import rows read answers one id so
    the product read runs too."""

    def __init__(self) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: TENANT}
        self.executed: list[Any] = []

    async def execute(self, stmt: Any, *args: Any, **kwargs: Any) -> _Result:
        self.executed.append(stmt)
        text = str(stmt.compile(dialect=DIALECT))
        if "FROM import_rows" in text:
            return _Result([(uuid4(),)])
        return _Result([])


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return str(compiled), dict(compiled.params)


def carries_tenant(stmt: Any) -> bool:
    """The compiled WHERE names `tenant_id` bound to this tenant."""
    text, params = _sql(stmt)
    bound = [name for name, value in params.items() if value == TENANT]
    return "tenant_id = " in text and any(f"%({name})s" in text for name in bound)


Read = Callable[[_Session], Awaitable[Any]]
READS: dict[str, Read] = {
    "sent_in_batch": lambda s: JobRunRepository(s, TENANT).sent_in_batch(uuid4()),  # type: ignore[arg-type]
    "batch_state_counts": lambda s: JobRunRepository(s, TENANT).batch_state_counts(uuid4()),  # type: ignore[arg-type]
    "count_unstarted_reserving": lambda s: JobRunRepository(s, TENANT).count_unstarted_reserving(),  # type: ignore[arg-type]
    "live_draft_run": lambda s: JobRunRepository(s, TENANT).live_draft_run(),  # type: ignore[arg-type]
    "draft_facts_for_import": lambda s: ProductRepository(s, TENANT).draft_facts_for_import(uuid4()),  # type: ignore[arg-type]
    "draft_facts_for_ids": lambda s: ProductRepository(s, TENANT).draft_facts_for_ids([uuid4()]),  # type: ignore[arg-type]
    "statuses_for_pairs": lambda s: ListingRepository(s, TENANT).statuses_for_pairs(PAIRS),  # type: ignore[arg-type]
    "lock_pairs": lambda s: ListingRepository(s, TENANT).lock_pairs(PAIRS),  # type: ignore[arg-type]
}  # fmt: skip


@pytest.mark.parametrize("name", list(READS))
async def test_every_new_read_carries_the_tenant_criterion(name: str) -> None:
    session = _Session()
    await READS[name](session)
    assert session.executed, name
    for stmt in session.executed:
        assert carries_tenant(stmt), (name, _sql(stmt)[0])


def test_a_statement_without_the_criterion_fails_the_check() -> None:
    """Guard-must-fail: the same read built without the base criterion is caught."""
    bare = select(JobRun.listing_id).where(JobRun.batch_id == uuid4())
    assert not carries_tenant(bare)


async def test_lock_pairs_is_for_update_in_id_order() -> None:
    session = _Session()
    await ListingRepository(session, TENANT).lock_pairs(PAIRS)  # type: ignore[arg-type]
    text, _ = _sql(session.executed[0])
    assert "FOR UPDATE OF listings" in text and "ORDER BY listings.id" in text


async def test_empty_inputs_read_nothing() -> None:
    session = _Session()
    assert await ListingRepository(session, TENANT).statuses_for_pairs([]) == {}  # type: ignore[arg-type]
    assert await ListingRepository(session, TENANT).lock_pairs([]) == {}  # type: ignore[arg-type]
    assert await ProductRepository(session, TENANT).draft_facts_for_ids([]) == []  # type: ignore[arg-type]
    assert session.executed == []


async def test_batch_counts_split_waiting_from_queued() -> None:
    session = _Session()
    await JobRunRepository(session, TENANT).batch_state_counts(uuid4())  # type: ignore[arg-type]
    text, params = _sql(session.executed[0])
    assert "queue_job_id IS NULL" in text and "GROUP BY" in text
    assert "waiting" in params.values()


async def test_unstarted_counts_every_drafting_kind_unstarted() -> None:
    """Week 1 item 7: a brand's unstarted count is its drafting kinds; a queued scan draws on
    the scan budget, so it never shrinks the bulk draft allowance."""
    session = _Session()
    await JobRunRepository(session, TENANT).count_unstarted_reserving()  # type: ignore[arg-type]
    text, params = _sql(session.executed[0])
    assert "started_at IS NULL" in text
    assert "GROUP BY job_runs.kind, job_runs.entity_type" in text
    bound = {v for p in params.values() for v in (p if isinstance(p, list) else [p])}
    assert set(DRAFTING_KINDS) <= bound
    assert "health_scan" not in bound
    assert set(RESERVING_KINDS) - set(DRAFTING_KINDS) == {"health_scan"}


async def test_global_unstarted_is_counts_only() -> None:
    """The one intended cross-tenant read (T24 10): counts per kind, no ids, no tenant."""
    session = _Session()
    await global_unstarted(session)
    text, _ = _sql(session.executed[0])
    assert text.startswith("SELECT job_runs.kind, job_runs.entity_type, count(*)")
    assert "job_runs.id" not in text and "tenant_id" not in text


async def test_batch_insert_reads_the_import_first() -> None:
    """T13 7: a missing or foreign import is `NotFoundError`, and nothing is added."""
    from app.core.errors import NotFoundError

    session = _Session()
    added: list[Any] = []
    repo = BatchRepository(session, TENANT)  # type: ignore[arg-type]

    async def add(row: Any) -> Any:
        added.append(row)
        return row

    setattr(repo, "add", add)  # noqa: B010 - a test double for the ORM add
    with pytest.raises(NotFoundError):
        await repo.insert("generate", 2, uuid4(), import_id=uuid4())
    assert added == []
    (stmt,) = session.executed
    assert carries_tenant(stmt) and "FROM imports" in _sql(stmt)[0]
    await repo.insert("generate", 2, uuid4())
    assert len(added) == 1 and added[0].import_id is None
