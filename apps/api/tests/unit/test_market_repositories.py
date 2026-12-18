"""v2-6 T18 (0047, 0050): the thin keyword-set and comparable-set repositories, without a
database. Every read and delete names the tenant; the writes refuse another tenant's unit of work
(and a keyword set with no version); nothing issues an UPDATE; a comparable add prunes the listing
to the newest 10 in the same session; the unit of work carries both."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.models.market import Comparable, ListingKeywordSet
from app.repositories import market
from app.repositories.market import (
    KEEP_COMPARABLE_SETS,
    ComparableRepository,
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
    assert set(market.__all__) == {
        "KEEP_COMPARABLE_SETS",
        "ComparableRepository",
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


@pytest.mark.parametrize("method", ["get", "latest"])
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


@pytest.mark.parametrize("method", ["get", "latest", "prune"])
async def test_comparable_calls_refuse_a_non_uuid(method: str) -> None:
    with pytest.raises(ValueError, match="UUID"):
        await getattr(_comparables(_Session()), method)("x")


def test_unit_of_work_carries_the_comparables() -> None:
    uow = repositories_on(_Session(), TENANT)  # type: ignore[arg-type]
    assert isinstance(uow.comparables, ComparableRepository)
    assert uow.comparables.tenant_id == TENANT
