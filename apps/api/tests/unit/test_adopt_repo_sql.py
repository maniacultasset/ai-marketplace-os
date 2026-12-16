"""v2-5 W2-A (T11 part): `ListingRepository.import_rooted` and `is_adopted`, without a database.
The read is one tenant-scoped SELECT on `listing_versions` for the listing's root version
(`parent_version_id IS NULL`) with origin `import`; `is_adopted` reads no switch."""

from __future__ import annotations

import ast
import inspect
from typing import Any
from uuid import UUID, uuid4

from app.core.flags import V2_SWITCHES
from app.db.guard import TENANT_INFO_KEY
from app.repositories.listings import ListingRepository
from app.services.listing_health import adopt
from sqlalchemy.dialects import postgresql

TENANT = UUID("11111111-1111-1111-1111-111111111111")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]


class _Result:
    def __init__(self, row: Any) -> None:
        self.row = row

    def first(self) -> Any:
        return self.row


class _Session:
    def __init__(self, row: Any = None) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: TENANT}
        self.executed: list[Any] = []
        self.row = row

    async def execute(self, stmt: Any) -> _Result:
        self.executed.append(stmt)
        return _Result(self.row)


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return " ".join(str(compiled).split()), dict(compiled.params)


async def test_import_rooted_is_one_tenant_scoped_root_origin_read() -> None:
    session = _Session(row=(uuid4(),))
    repo = ListingRepository(session, TENANT)  # type: ignore[arg-type]
    listing = uuid4()
    assert await repo.import_rooted(listing) is True
    (stmt,) = session.executed
    sql, params = _sql(stmt)
    assert sql.startswith("SELECT listing_versions.id FROM listing_versions WHERE")
    assert "listing_versions.tenant_id = %(tenant_id_1)s" in sql
    assert "listing_versions.parent_version_id IS NULL" in sql
    assert "LIMIT" in sql
    assert params["tenant_id_1"] == TENANT
    assert listing in params.values()
    assert "import" in params.values()
    assert not any(k in sql for k in ("UPDATE", "INSERT", "DELETE"))


async def test_import_rooted_false_without_a_row() -> None:
    repo = ListingRepository(_Session(row=None), TENANT)  # type: ignore[arg-type]
    assert await repo.import_rooted(uuid4()) is False


class _Uow:
    def __init__(self, rooted: bool) -> None:
        self.asked: list[UUID] = []
        self.rooted = rooted
        self.listings = self

    async def import_rooted(self, listing_id: UUID) -> bool:
        self.asked.append(listing_id)
        return self.rooted


async def test_is_adopted_is_the_root_read_once() -> None:
    listing = uuid4()
    for rooted in (True, False):
        uow = _Uow(rooted)
        assert await adopt.is_adopted(uow, listing) is rooted
        assert uow.asked == [listing]


def test_is_adopted_reads_no_switch() -> None:
    """CD14: an adopted listing stays patch-only whatever any V2 switch says."""
    source = inspect.getsource(adopt)
    tree = ast.parse(source)
    imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert "app.core.flags" not in imported and "app.core.config" not in imported
    body = ast.unparse(tree.body[-1])
    assert "v2_feature_on" not in body and "settings" not in body
    for name in V2_SWITCHES:
        assert name.lower() not in body
