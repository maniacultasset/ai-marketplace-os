"""v2-7 P4 (0048; CODE-PLAN T22): the category-request repository, without a database. The
upsert names the unit of work's tenant, replaces only the words, the key and `updated_at` on the
product's partial unique key, keeps `created_by`, and refuses another tenant's unit of work; a
request without a product is a plain insert; the daily count names the tenant, counts only rows
without a product and starts at UTC midnight; the tenant's daily lock is a transaction advisory
lock on the tenant's own key (refused for another tenant's unit of work); the seconds left run
to the next UTC midnight by the database clock; nothing deletes or updates outside the upsert; the
unit of work carries the repository."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError, insert_read_tables, tenant_tables
from app.repositories import category_requests
from app.repositories.category_requests import REPLACED, CategoryRequestRepository
from app.repositories.uow import repositories_on
from sqlalchemy.dialects import postgresql

TENANT = UUID("11111111-1111-1111-1111-111111111111")
OTHER = UUID("22222222-2222-2222-2222-222222222222")
MEMBER = UUID("33333333-3333-3333-3333-333333333333")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]


class _Result:
    def scalar_one_or_none(self) -> None:
        return None

    def scalar_one(self) -> int:
        return 7


class _Session:
    def __init__(self, tenant: UUID = TENANT) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: tenant}
        self.executed: list[Any] = []

    async def execute(self, stmt: Any, **_kw: Any) -> _Result:
        self.executed.append(stmt)
        return _Result()


def _repo(session: _Session | None = None) -> CategoryRequestRepository:
    return CategoryRequestRepository(session or _Session(), TENANT)  # type: ignore[arg-type]


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return " ".join(str(compiled).split()), dict(compiled.params)


def test_upsert_with_a_product_replaces_only_the_words_on_the_partial_key() -> None:
    product = uuid4()
    stmt = _repo().upsert_statement(
        product_id=product, words="Pet beds", words_key="pet beds", created_by=MEMBER
    )
    sql, params = _sql(stmt)
    assert "INSERT INTO category_requests" in sql
    assert "ON CONFLICT (tenant_id, product_id) WHERE product_id IS NOT NULL DO UPDATE SET" in sql
    _head, set_clause = sql.split("DO UPDATE SET", 1)
    set_clause = set_clause.split("RETURNING", 1)[0]
    assert set_clause.strip() == (
        "words = excluded.words, words_key = excluded.words_key, updated_at = now()"
    )
    assert REPLACED == ("words", "words_key", "updated_at")
    # the first member and the product stay: never in the SET
    for kept in ("created_by", "created_at", "product_id", "tenant_id"):
        assert f"{kept} =" not in set_clause, kept
    assert "RETURNING" in sql
    assert params["tenant_id"] == TENANT
    assert params["product_id"] == product
    assert params["created_by"] == MEMBER
    # the guard reads nothing from a tenant table in it (a plain `.values()` write)
    assert not insert_read_tables(stmt) & tenant_tables()


def test_upsert_without_a_product_is_a_plain_insert() -> None:
    sql, params = _sql(
        _repo().upsert_statement(
            product_id=None, words="Pet beds", words_key="pet beds", created_by=MEMBER
        )
    )
    assert "ON CONFLICT" not in sql
    assert params["tenant_id"] == TENANT and params["product_id"] is None


def test_upsert_refuses_another_tenants_unit_of_work() -> None:
    repo = _repo(_Session(OTHER))
    with pytest.raises(CrossTenantQueryError):
        repo.upsert_statement(product_id=None, words="x", words_key="x", created_by=MEMBER)


@pytest.mark.parametrize("field", ["product_id", "created_by"])
def test_upsert_refuses_a_non_uuid(field: str) -> None:
    values: dict[str, Any] = {"product_id": uuid4(), "created_by": MEMBER}
    values[field] = "not-a-uuid"
    with pytest.raises(ValueError, match=field):
        _repo().upsert_statement(words="x", words_key="x", **values)


def test_count_today_names_the_tenant_and_starts_at_utc_midnight() -> None:
    sql, params = _sql(_repo().count_today_statement())
    assert sql.startswith("SELECT count(*) AS count_1 FROM category_requests WHERE")
    assert "category_requests.tenant_id = %(tenant_id_1)s" in sql
    assert "category_requests.product_id IS NULL" in sql
    assert (
        "category_requests.created_at >= timezone(%(timezone_1)s, "
        "date_trunc(%(date_trunc_1)s, timezone(%(timezone_2)s, now())))" in sql
    )
    assert params["tenant_id_1"] == TENANT
    assert (params["timezone_1"], params["timezone_2"], params["date_trunc_1"]) == (
        "UTC",
        "UTC",
        "day",
    )


async def test_reads_name_the_tenant() -> None:
    session = _Session()
    repo = _repo(session)
    assert await repo.for_product(uuid4()) is None
    assert await repo.count_today_without_product() == 7
    for stmt in session.executed:
        sql, params = _sql(stmt)
        assert "category_requests.tenant_id = %(tenant_id_1)s" in sql
        assert params["tenant_id_1"] == TENANT
    with pytest.raises(ValueError, match="product_id"):
        await repo.for_product("x")  # type: ignore[arg-type]


async def test_the_daily_lock_is_a_transaction_advisory_lock_on_the_tenants_key() -> None:
    """Review finding 1: held until the transaction ends, keyed by the tenant only."""
    session = _Session()
    await _repo(session).lock_tenant_day()
    (stmt,) = session.executed
    sql, params = _sql(stmt)
    assert "pg_advisory_xact_lock(hashtextextended(" in sql
    assert list(params.values()).count(f"category_requests:{TENANT}") == 1
    assert 0 in params.values()
    with pytest.raises(CrossTenantQueryError):
        await _repo(_Session(OTHER)).lock_tenant_day()


async def test_seconds_until_utc_midnight_uses_the_database_clock() -> None:
    """Review finding 2: the same `now()` and UTC day as the count, so the cap and its end agree."""
    session = _Session()
    assert await _repo(session).seconds_until_utc_midnight() == 7
    (stmt,) = session.executed
    sql, _params = _sql(stmt)
    assert "now()" in sql and "'UTC'" in sql and "interval '1 day'" in sql
    assert "category_requests" not in sql  # reads no row


async def test_update_one_is_refused() -> None:
    with pytest.raises(TypeError, match="upsert"):
        await _repo().update_one(uuid4(), words="x")


def test_the_module_issues_no_delete_and_no_other_update() -> None:
    text = Path(category_requests.__file__).read_text(encoding="utf-8")
    # no Core delete() or update(), and no ORM session delete
    assert re.search(r"\b(delete|update)\(", text) is None
    assert ".delete(" not in text


def test_the_unit_of_work_carries_it() -> None:
    uow = repositories_on(_Session(), TENANT)  # type: ignore[arg-type]
    assert isinstance(uow.category_requests, CategoryRequestRepository)
    assert uow.category_requests.tenant_id == TENANT
