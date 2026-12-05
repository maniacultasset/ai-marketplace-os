"""v2-2 T15 (AC19; B8, B9): the live-import cap and the Home feed count only spreadsheet imports
(`bulk_import` on an `import` entity); a bulk draft driver shares the kind but never counts.
Compiled without a database; the DB proofs are `tests/integration/test_import_cap_entity.py`."""

from __future__ import annotations

from typing import Any
from uuid import UUID

from app.db.guard import TENANT_INFO_KEY
from app.repositories.imports import ImportRepository
from sqlalchemy.dialects import postgresql

TENANT = UUID("11111111-1111-1111-1111-111111111111")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]


class _Result:
    def scalar_one(self) -> int:
        return 0


class _Session:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: TENANT}
        self.executed: list[Any] = []

    async def execute(self, stmt: Any, *args: Any) -> _Result:
        self.executed.append(stmt)
        return _Result()


async def test_the_cap_counts_import_entities_only() -> None:
    session = _Session()
    assert await ImportRepository(session, TENANT).count_live_bulk_imports() == 0  # type: ignore[arg-type]
    compiled = session.executed[0].compile(dialect=DIALECT)
    text, params = str(compiled), dict(compiled.params)
    assert "job_runs.entity_type = " in text
    assert "import" in params.values() and "bulk_import" in params.values()
