"""v2-1 B9: which finished catalog imports start the per-account request cooldown.

A stopped import ends `succeeded` and never resumes, so an import that stopped on a switch
turned off or on an account that left `active` must not hold the seller off for a day; an import
that stopped on its time budget spent its reads and does count. The DB suite proves the 429/202
answers over HTTP; this pins the read's SQL and the stop reasons it names."""

from __future__ import annotations

import uuid
from typing import Any, get_args

from app.db.guard import TENANT_INFO_KEY
from app.repositories.jobs import JobRunRepository
from app.services.catalog_imports import COOLDOWN_FREE_STOPS
from app.workers.catalog_import import Stopped
from mkos_schemas.enums import JobKind
from sqlalchemy.dialects import postgresql

TENANT = uuid.UUID("00000000-0000-4000-8000-00000000c001")
ACCOUNT = uuid.UUID("00000000-0000-4000-8000-00000000c002")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]


class _Result:
    def scalar_one_or_none(self) -> Any:
        return None


class _Session:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: TENANT}
        self.statements: list[Any] = []

    async def execute(self, stmt: Any, *args: Any, **kw: Any) -> _Result:
        self.statements.append(stmt)
        return _Result()


def _sql(stmt: Any) -> str:
    return str(stmt.compile(dialect=DIALECT, compile_kwargs={"literal_binds": True}))


def test_the_free_stops_are_the_switch_and_the_account_never_the_budget() -> None:
    assert set(COOLDOWN_FREE_STOPS) == {"switch_off", "account_inactive"}
    assert set(COOLDOWN_FREE_STOPS) < set(get_args(Stopped))
    assert "budget" not in COOLDOWN_FREE_STOPS


async def test_a_free_stop_is_left_out_of_the_cooldown_read() -> None:
    session = _Session()
    repo = JobRunRepository(session, TENANT)  # type: ignore[arg-type]
    got = await repo.last_succeeded_at(
        JobKind.BULK_IMPORT, "catalog_import", ACCOUNT, free_stops=COOLDOWN_FREE_STOPS
    )
    assert got is None
    sql = _sql(session.statements[0])
    assert "job_runs.status = 'succeeded'" in sql
    assert "coalesce((job_runs.result_json ->> 'stopped'), '') NOT IN" in sql
    assert "'account_inactive', 'switch_off'" in sql
    assert f"job_runs.tenant_id = '{TENANT}'" in sql


async def test_without_free_stops_every_succeeded_job_counts() -> None:
    """Guard-must-fail: the read as it was counts a stopped import."""
    session = _Session()
    repo = JobRunRepository(session, TENANT)  # type: ignore[arg-type]
    await repo.last_succeeded_at(JobKind.BULK_IMPORT, "catalog_import", ACCOUNT)
    assert "stopped" not in _sql(session.statements[0])
