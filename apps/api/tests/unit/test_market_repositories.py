"""v2-6 T18 (0047, 0050, 0051, 0054): the thin keyword-set, comparable-set and fee-table repositories,
without a database. Every read and delete names the tenant; the writes refuse another tenant's unit of work
(and a keyword set with no version); nothing issues an UPDATE; a comparable add names one owner
(a listing or a product) and prunes it to the newest 10 in the same session; a fee-table save is one statement fenced on the expected
version; the unit of work carries all three."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.models.market import Comparable, FeeTable, ListingKeywordSet
from app.repositories import market
from app.repositories.market import (
    KEEP_COMPARABLE_SETS,
    ComparableRepository,
    FeeTableRepository,
    ListingKeywordSetRepository,
)
from app.repositories.uow import repositories_on
from sqlalchemy.dialects import postgresql

TENANT = UUID("11111111-1111-1111-1111-111111111111")
OTHER = UUID("22222222-2222-2222-2222-222222222222")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]


class _Result:
    def scalar_one_or_none(self) -> None:
        return None

    def scalars(self) -> list[Any]:
        return []


class _Session:
    """Records what a repository executes; `info` names the unit of work's tenant."""

    def __init__(self, tenant: UUID = TENANT) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: tenant}
        self.executed: list[Any] = []
        self.added: list[Any] = []

    async def execute(self, stmt: Any, **_kw: Any) -> _Result:
        self.executed.append(stmt)
        return _Result()

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return str(compiled), dict(compiled.params)


def _sets(session: _Session) -> ListingKeywordSetRepository:
    return ListingKeywordSetRepository(session, TENANT)  # type: ignore[arg-type]


def _new_set(**columns: Any) -> ListingKeywordSet:
    values: dict[str, Any] = {
        "listing_id": uuid4(),
        "scan_id": uuid4(),
        "listing_version_id": uuid4(),
        "engine_version": "health-1.0",
        "clusters": [],
        "coverage": [],
        **columns,
    }
    return ListingKeywordSet(**values)


async def test_latest_set_is_one_tenant_read_newest_first() -> None:
    session = _Session()
    listing = uuid4()
    assert await _sets(session).latest(listing) is None
    (stmt,) = session.executed
    text, params = _sql(stmt)
    assert "listing_keyword_sets.tenant_id = " in text
    assert "ORDER BY listing_keyword_sets.created_at DESC, listing_keyword_sets.id DESC" in text
    assert TENANT in params.values() and listing in params.values()
    assert "LIMIT" in text


@pytest.mark.parametrize("method", ["get", "for_scan", "latest"])
async def test_every_set_read_names_the_tenant(method: str) -> None:
    session = _Session()
    await getattr(_sets(session), method)(uuid4())
    text, params = _sql(session.executed[-1])
    assert "listing_keyword_sets.tenant_id = " in text
    assert TENANT in params.values()


async def test_add_set_stamps_the_tenant() -> None:
    session = _Session()
    row = await _sets(session).add(_new_set())
    assert row.tenant_id == TENANT and session.added == [row]


async def test_add_set_refuses_another_tenants_unit_of_work_and_rows() -> None:
    with pytest.raises(CrossTenantQueryError):
        await _sets(_Session(OTHER)).add(_new_set())
    with pytest.raises(ValueError, match="another tenant"):
        await _sets(_Session()).add(_new_set(tenant_id=OTHER))
    with pytest.raises(ValueError, match="listing version"):
        await _sets(_Session()).add(_new_set(listing_version_id=None))


async def test_no_update_is_ever_issued() -> None:
    session = _Session()
    with pytest.raises(TypeError, match="append-only"):
        await _sets(session).update_one(uuid4(), engine_version="x")
    assert session.executed == []


@pytest.mark.parametrize("method", ["get", "for_scan", "latest"])
async def test_reads_refuse_a_non_uuid(method: str) -> None:
    with pytest.raises(ValueError, match="UUID"):
        await getattr(_sets(_Session()), method)("x")


def test_unit_of_work_carries_the_keyword_sets() -> None:
    uow = repositories_on(_Session(), TENANT)  # type: ignore[arg-type]
    assert isinstance(uow.keyword_sets, ListingKeywordSetRepository)
    assert uow.keyword_sets.tenant_id == TENANT


def test_model_is_the_repositorys_model() -> None:
    assert ListingKeywordSetRepository.model is ListingKeywordSet
    assert ComparableRepository.model is Comparable
    assert FeeTableRepository.model is FeeTable
    assert set(market.__all__) == {
        "KEEP_COMPARABLE_SETS",
        "ComparableRepository",
        "FeeTableRepository",
        "ListingKeywordSetRepository",
    }


# ---- comparables (0050, W3CA-13) ----


def _comparables(session: _Session) -> ComparableRepository:
    return ComparableRepository(session, TENANT)  # type: ignore[arg-type]


def _new_comparable(**columns: Any) -> Comparable:
    values: dict[str, Any] = {
        "listing_id": uuid4(),
        "marketplace_account_id": uuid4(),
        "anchor_sku": "SKU-1",
        "items": [],
        "pricing": "ok",
        "fetched_at": datetime(2026, 12, 14, tzinfo=UTC),
        **columns,
    }
    return Comparable(**values)


def test_keep_is_the_plans_ten() -> None:
    assert KEEP_COMPARABLE_SETS == 10


@pytest.mark.parametrize("method", ["get", "latest", "latest_for_product"])
async def test_every_comparable_read_names_the_tenant(method: str) -> None:
    session = _Session()
    await getattr(_comparables(session), method)(uuid4())
    text, params = _sql(session.executed[-1])
    assert "comparables.tenant_id = " in text
    assert TENANT in params.values()


async def test_latest_comparable_set_is_newest_fetched_first() -> None:
    session = _Session()
    await _comparables(session).latest(uuid4())
    text, _ = _sql(session.executed[-1])
    assert "ORDER BY comparables.fetched_at DESC, comparables.id DESC" in text
    assert "LIMIT" in text


async def test_prune_deletes_only_this_tenants_older_sets_of_the_listing() -> None:
    session = _Session()
    listing = uuid4()
    await _comparables(session).prune(listing, keep=3)
    (stmt,) = session.executed
    text, params = _sql(stmt)
    assert text.startswith("DELETE FROM comparables WHERE comparables.tenant_id = ")
    assert "comparables.id NOT IN (SELECT comparables.id" in text
    # both the delete and the kept-set subquery name the tenant and the listing
    assert text.count("comparables.tenant_id = ") == 2
    assert text.count("comparables.listing_id = ") == 2
    assert "ORDER BY comparables.fetched_at DESC, comparables.id DESC" in text
    assert list(params.values()).count(TENANT) == 2 and 3 in params.values()


@pytest.mark.parametrize("keep", [0, -1, True, 1.5])
async def test_prune_always_keeps_the_newest(keep: Any) -> None:
    session = _Session()
    with pytest.raises(ValueError, match="keep"):
        await _comparables(session).prune(uuid4(), keep=keep)
    assert session.executed == []


async def test_add_comparable_prunes_the_listing_in_the_same_session() -> None:
    session = _Session()
    row = await _comparables(session).add(_new_comparable())
    assert row.tenant_id == TENANT and session.added == [row]
    (stmt,) = session.executed
    text, params = _sql(stmt)
    assert text.startswith("DELETE FROM comparables")
    assert row.listing_id in params.values() and KEEP_COMPARABLE_SETS in params.values()


# ---- a product as the owner (0054) ----


async def test_a_set_names_one_owner() -> None:
    session = _Session()
    product = uuid4()
    row = await _comparables(session).add(_new_comparable(listing_id=None, product_id=product))
    assert row.tenant_id == TENANT and row.product_id == product and row.listing_id is None
    assert session.added == [row]
    for owners in ({"listing_id": None}, {"product_id": product}):  # none, then both
        refused = _Session()
        with pytest.raises(ValueError, match="one owner"):
            await _comparables(refused).add(_new_comparable(**owners))
        assert refused.added == [] and refused.executed == []


async def test_add_for_a_product_prunes_that_product_only() -> None:
    session = _Session()
    row = await _comparables(session).add(_new_comparable(listing_id=None, product_id=uuid4()))
    (stmt,) = session.executed
    text, params = _sql(stmt)
    assert text.startswith("DELETE FROM comparables WHERE comparables.tenant_id = ")
    assert text.count("comparables.product_id = ") == 2
    assert "comparables.listing_id = " not in text
    assert row.product_id in params.values() and KEEP_COMPARABLE_SETS in params.values()


async def test_latest_for_a_product_is_its_newest_set() -> None:
    session = _Session()
    product = uuid4()
    assert await _comparables(session).latest_for_product(product) is None
    text, params = _sql(session.executed[-1])
    assert "comparables.product_id = " in text and product in params.values()
    assert "ORDER BY comparables.fetched_at DESC, comparables.id DESC" in text
    assert "LIMIT" in text


@pytest.mark.parametrize("keep", [0, -1, True, 1.5])
async def test_prune_of_a_product_always_keeps_the_newest(keep: Any) -> None:
    session = _Session()
    with pytest.raises(ValueError, match="keep"):
        await _comparables(session).prune_product(uuid4(), keep=keep)
    assert session.executed == []


async def test_add_comparable_refuses_another_tenants_unit_of_work_and_rows() -> None:
    with pytest.raises(CrossTenantQueryError):
        await _comparables(_Session(OTHER)).add(_new_comparable())
    with pytest.raises(ValueError, match="another tenant"):
        await _comparables(_Session()).add(_new_comparable(tenant_id=OTHER))


async def test_no_comparable_update_is_ever_issued() -> None:
    session = _Session()
    with pytest.raises(TypeError, match="never updated"):
        await _comparables(session).update_one(uuid4(), pricing="partial")
    assert session.executed == []


@pytest.mark.parametrize(
    "method", ["get", "latest", "prune", "latest_for_product", "prune_product"]
)
async def test_comparable_calls_refuse_a_non_uuid(method: str) -> None:
    with pytest.raises(ValueError, match="UUID"):
        await getattr(_comparables(_Session()), method)("x")


def test_unit_of_work_carries_the_comparables() -> None:
    uow = repositories_on(_Session(), TENANT)  # type: ignore[arg-type]
    assert isinstance(uow.comparables, ComparableRepository)
    assert uow.comparables.tenant_id == TENANT


# ---- fee tables (0051, PROFIT-07) ----

# opaque rules: the repository stores what the service gives it and never reads a value
RULES: dict[str, Any] = {"shape": "opaque"}
MEMBER = UUID("33333333-3333-3333-3333-333333333333")


class _Rows:
    def one_or_none(self) -> None:
        return None

    def __iter__(self) -> Any:
        return iter(())


class _RowResult(_Result):
    def scalars(self) -> Any:
        return _Rows()


class _FeeSession(_Session):
    async def execute(self, stmt: Any, **_kw: Any) -> _RowResult:
        self.executed.append(stmt)
        return _RowResult()


def _fees(session: _Session) -> FeeTableRepository:
    return FeeTableRepository(session, TENANT)  # type: ignore[arg-type]


def _save(**overrides: Any) -> dict[str, Any]:
    return {
        "fee_table_id": uuid4(),
        "marketplace": "amazon",
        "category": "kurta",
        "rules": RULES,
        "expected_version": 0,
        "updated_by": MEMBER,
        **overrides,
    }


@pytest.mark.parametrize(
    ("method", "args"), [("get", (uuid4(),)), ("for_pair", ("amazon", "kurta")),
                         ("list_for_tenant", ())],
)  # fmt: skip
async def test_every_fee_table_read_names_the_tenant(method: str, args: tuple[Any, ...]) -> None:
    session = _FeeSession()
    await getattr(_fees(session), method)(*args)
    text, params = _sql(session.executed[-1])
    assert "fee_tables.tenant_id = " in text
    assert TENANT in params.values()


async def test_list_is_ordered_by_pair() -> None:
    session = _FeeSession()
    assert await _fees(session).list_for_tenant() == []
    text, _ = _sql(session.executed[-1])
    assert "ORDER BY fee_tables.marketplace, fee_tables.category" in text


async def test_first_save_is_an_insert_at_version_one_that_does_nothing_on_conflict() -> None:
    session = _FeeSession()
    values = _save()
    assert await _fees(session).upsert(**values) is None
    (stmt,) = session.executed
    text, params = _sql(stmt)
    assert text.startswith("INSERT INTO fee_tables ")
    assert "ON CONFLICT DO NOTHING RETURNING" in text
    assert "UPDATE" not in text
    assert params["version"] == 1 and params["tenant_id"] == TENANT
    assert params["id"] == values["fee_table_id"] and params["updated_by"] == MEMBER
    assert params["rules"] == RULES


async def test_a_later_save_updates_only_where_the_version_is_still_expected() -> None:
    session = _FeeSession()
    values = _save(expected_version=3)
    assert await _fees(session).upsert(**values) is None
    (stmt,) = session.executed
    text, params = _sql(stmt)
    assert text.startswith("UPDATE fee_tables SET ")
    assert "WHERE fee_tables.tenant_id = " in text and "fee_tables.version = " in text
    assert "RETURNING" in text
    assert TENANT in params.values() and values["fee_table_id"] in params.values()
    # the fence is the expected version; the new one is one more
    assert params["version_1"] == 3 and params["version"] == 4
    set_clause = text[text.index(" SET ") + 5 : text.index(" WHERE ")]
    assert set(re.findall(r"(\w+)=", set_clause.replace(" ", ""))) == {
        "rules", "version", "updated_by", "updated_at",
    }  # fmt: skip


@pytest.mark.parametrize(
    ("override", "match"),
    [
        ({"expected_version": -1}, "expected_version"),
        ({"expected_version": True}, "expected_version"),
        ({"expected_version": 1.0}, "expected_version"),
        ({"marketplace": "amazon_in"}, "marketplace"),
        ({"category": ""}, "category"),
        ({"rules": []}, "rules"),
        ({"fee_table_id": "x"}, "UUID"),
        ({"updated_by": None}, "UUID"),
    ],
)
async def test_save_refuses_bad_input_before_any_statement(
    override: dict[str, Any], match: str
) -> None:
    session = _FeeSession()
    with pytest.raises(ValueError, match=match):
        await _fees(session).upsert(**_save(**override))
    assert session.executed == []


async def test_save_refuses_another_tenants_unit_of_work() -> None:
    session = _FeeSession(OTHER)
    with pytest.raises(CrossTenantQueryError):
        await _fees(session).upsert(**_save())
    assert session.executed == []


async def test_no_fee_table_update_one_or_delete() -> None:
    session = _FeeSession()
    with pytest.raises(TypeError, match="upsert"):
        await _fees(session).update_one(uuid4(), version=2)
    assert session.executed == []
    assert not hasattr(FeeTableRepository, "delete")


def test_unit_of_work_carries_the_fee_tables() -> None:
    uow = repositories_on(_Session(), TENANT)  # type: ignore[arg-type]
    assert isinstance(uow.fee_tables, FeeTableRepository)
    assert uow.fee_tables.tenant_id == TENANT
