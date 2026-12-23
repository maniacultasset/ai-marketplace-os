"""W3C-30: the two light reads of stored definitions, by the SQL they send (no database)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

from app.repositories.product_type_definitions import ProductTypeDefinitionRepository

KEY = {
    "marketplace_id": "A21TJRUUN4KGV",
    "product_type": "SHIRT",
    "requirements": "LISTING",
    "locale": "en_IN",
}


class Db:
    def __init__(self, *digests: bytes) -> None:
        self.statements: list[Any] = []
        self.rows = [
            SimpleNamespace(
                id=uuid.uuid4(),
                product_type="SHIRT",
                product_type_version="V1",
                requirements="LISTING",
                requirements_enforced="NOT_ENFORCED",
                schema_digest=digest,
            )
            for digest in digests
        ]

    async def execute(self, statement: Any) -> Any:
        self.statements.append(statement)
        one = self.rows[0] if self.rows else None
        return SimpleNamespace(one_or_none=lambda: one, all=lambda: self.rows)


def _where(statement: Any) -> tuple[str, set[Any]]:
    compiled = statement.compile()
    assert "schema_json" not in str(compiled)
    return str(compiled).split("WHERE", 1)[1], set(compiled.params.values())


async def test_current_reads_the_current_row_of_the_key() -> None:
    db = Db(b"\xab" * 32)
    found = await ProductTypeDefinitionRepository(db).current(**KEY)  # type: ignore[arg-type]
    assert found is not None
    assert (found.definition_id, found.enforced, found.digest) == (
        db.rows[0].id,
        False,
        b"\xab" * 32,
    )
    where, params = _where(db.statements[0])
    assert "is_current IS true" in where and "product_type_version" not in where
    assert params == set(KEY.values())
    assert await ProductTypeDefinitionRepository(Db()).current(**KEY) is None  # type: ignore[arg-type]


async def test_by_version_reads_any_row_and_narrows_by_digest() -> None:
    db = Db(b"\xab" * 32, b"\xcd" * 32)
    repo = ProductTypeDefinitionRepository(db)  # type: ignore[arg-type]
    assert len(await repo.by_version(**KEY, version="V1")) == 2
    (one,) = await repo.by_version(**KEY, version="V1", digest_prefix="CDCD")
    assert one.definition_id == db.rows[1].id
    where, params = _where(db.statements[0])
    assert "is_current" not in where and "product_type_version" in where
    assert params == {*KEY.values(), "V1"}
