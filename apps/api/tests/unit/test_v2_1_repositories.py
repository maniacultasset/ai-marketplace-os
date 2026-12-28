"""v2-1 T18 (AC7; B4): the new repository statements, without a database. Every statement
names the tenant; the snapshot INSERT writes a first row's `changes` as SQL NULL (the
`ck_listing_snapshots_changes` CHECK refuses the JSON `null`), stamps the unit of work's tenant
and refuses unknown or owned columns; the latest-row read is one DISTINCT ON query."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.repositories.listing_health import ListingSnapshotRepository
from sqlalchemy.dialects import postgresql

TENANT = UUID("11111111-1111-1111-1111-111111111111")
OTHER = UUID("22222222-2222-2222-2222-222222222222")
ACCOUNT = UUID("33333333-3333-3333-3333-333333333333")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
NOW = datetime(2026, 12, 5, tzinfo=UTC)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def scalars(self) -> _Result:
        return self

    def all(self) -> list[Any]:
        return self._rows


class _Session:
    def __init__(self, tenant: UUID = TENANT, rows: list[Any] | None = None) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: tenant}
        self.executed: list[Any] = []
        self.rows = rows or []

    async def execute(self, stmt: Any) -> _Result:
        self.executed.append(stmt)
        return _Result(self.rows)


def _row(sku: str = "SKU-1", **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "marketplace_account_id": ACCOUNT,
        "marketplace": "amazon",
        "seller_sku": sku,
        "origin": "status_sync",
        "statuses": ["BUYABLE"],
        "suppressed": False,
        "suppressed_signal": None,
        "attributes": {},
        "issues": [],
        "offers": [],
        "content": {"title": "K"},
        "content_digest": b"\x01" * 32,
        "changes": None,
        "fetched_at": NOW,
    }
    row.update(over)
    return row


def _sql(stmt: Any) -> str:
    return str(stmt.compile(dialect=DIALECT, compile_kwargs={"literal_binds": False}))


async def test_add_many_stamps_the_tenant_and_writes_sql_null_changes() -> None:
    session = _Session()
    repo = ListingSnapshotRepository(session, TENANT)  # type: ignore[arg-type]
    count = await repo.add_many([_row("A"), _row("B", changes={"content_paths": ["title"]})])
    assert count == 2
    (stmt,) = session.executed
    sql = _sql(stmt)
    assert sql.startswith("INSERT INTO listing_snapshots")
    params = stmt.compile(dialect=DIALECT).params
    assert params["tenant_id_m0"] == TENANT and params["tenant_id_m1"] == TENANT
    # the first row's changes is the NULL keyword, not a bound JSON value
    assert "changes_m0" not in params
    assert params["changes_m1"] == {"content_paths": ["title"]}
    assert "NULL" in sql


async def test_add_many_nothing_is_no_statement() -> None:
    session = _Session()
    assert await ListingSnapshotRepository(session, TENANT).add_many([]) == 0  # type: ignore[arg-type]
    assert session.executed == []


@pytest.mark.parametrize("column", ["tenant_id", "id", "created_at", "not_a_column"])
async def test_add_many_refuses_owned_and_unknown_columns(column: str) -> None:
    session = _Session()
    repo = ListingSnapshotRepository(session, TENANT)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="refuses"):
        bad: dict[str, Any] = {column: OTHER}
        await repo.add_many([{**_row(), **bad}])
    assert session.executed == []


async def test_add_many_refuses_another_tenants_unit_of_work() -> None:
    session = _Session(tenant=OTHER)
    repo = ListingSnapshotRepository(session, TENANT)  # type: ignore[arg-type]
    with pytest.raises(CrossTenantQueryError):
        await repo.add_many([_row()])
    assert session.executed == []


class _Stored:
    def __init__(self, sku: str) -> None:
        self.id = UUID(int=1)
        self.seller_sku = sku
        self.asin = "B0AAAAAAAA"
        self.changes: Any = {"missing_facts": {"size": {"had": 1}}}
        self.content_digest = memoryview(b"\x02" * 32)
        self.statuses = ["BUYABLE", "DISCOVERABLE"]
        self.suppressed = False
        self.issues = [{"code": "100"}, {"code": None}, "junk"]
        self.offers = [{"amount": "9"}]
        self.fetched_at = NOW
        self.created_at = NOW
        self.content = {"title": "K"}
        self.attributes: dict[str, Any] = {"color": []}
        self.listing_id: UUID | None = None


async def test_latest_for_skus_is_one_scoped_distinct_on_query() -> None:
    session = _Session(rows=[_Stored("A")])
    repo = ListingSnapshotRepository(session, TENANT)  # type: ignore[arg-type]
    seen: list[Any] = []

    def price_of(offers: Any) -> Decimal:
        seen.append(offers)
        return Decimal("9")

    out = await repo.latest_for_skus(ACCOUNT, ["B", "A", "A"], price_of=price_of)
    (stmt,) = session.executed
    sql = _sql(stmt)
    assert "DISTINCT ON (listing_snapshots.seller_sku)" in sql
    assert "listing_snapshots.tenant_id = " in sql
    assert "listing_snapshots.marketplace_account_id = " in sql
    assert "ORDER BY listing_snapshots.seller_sku, listing_snapshots.fetched_at DESC" in sql
    latest = out["A"]
    assert latest.content_digest == b"\x02" * 32
    assert latest.statuses == ("BUYABLE", "DISCOVERABLE")
    assert latest.issue_codes == frozenset({"100"})
    assert latest.asin == "B0AAAAAAAA"  # V2 week 2 T52: the write rule compares it
    assert latest.missing_facts == {"size": {"had": 1}}  # T51: and goes on from its note
    assert latest.price == Decimal("9") and seen == [[{"amount": "9"}]]


async def test_latest_for_skus_with_no_skus_reads_nothing() -> None:
    session = _Session()
    repo = ListingSnapshotRepository(session, TENANT)  # type: ignore[arg-type]
    assert await repo.latest_for_skus(ACCOUNT, [], price_of=lambda o: None) == {}
    assert session.executed == []


# ---- the snapshot list (T28's `list_latest`) ----


class _Mapped:
    def mappings(self) -> _Mapped:
        return self

    def all(self) -> list[Any]:
        return []


class _MappedSession(_Session):
    async def execute(self, stmt: Any) -> Any:
        self.executed.append(stmt)
        return _Mapped()


async def test_list_latest_scopes_the_tenant_then_filters_the_latest_row() -> None:
    """The tenant and the account narrow the inner DISTINCT ON (the latest row of each account and
    SKU); `in_kuinn`, `suppressed` and the keyset apply to that latest row only, outside it."""
    session = _MappedSession()
    repo = ListingSnapshotRepository(session, TENANT)  # type: ignore[arg-type]
    out = await repo.list_latest(
        account_id=ACCOUNT,
        in_kuinn=True,
        suppressed=True,
        after=(ACCOUNT, "SKU-1"),
        limit=50,
        price_of=lambda _m, _o: None,
    )
    assert out == ([], False)
    (stmt,) = session.executed
    inner, outer = _sql(stmt).split(") AS anon_1", 1)
    assert (
        "DISTINCT ON (listing_snapshots.marketplace_account_id, listing_snapshots.seller_sku)"
        in inner
    )
    assert "listing_snapshots.tenant_id = " in inner
    assert "listing_snapshots.marketplace_account_id = " in inner
    for late in ("listing_id IS NOT NULL", "suppressed IS true", "seller_sku) > ("):
        assert late in outer and late not in inner, late
    assert outer.rstrip().endswith("LIMIT %(param_3)s")


# ---- the listing ids by SKU, the live job on an entity, the entity lock ----


class _Rows:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else None


class _RowSession(_Session):
    def __init__(self, rows: list[tuple[Any, ...]], tenant: UUID = TENANT) -> None:
        super().__init__(tenant)
        self._rows_out = rows

    async def execute(self, stmt: Any, params: Any = None) -> Any:
        self.executed.append((stmt, params))
        return _Rows(self._rows_out)


async def test_listing_ids_by_sku_scopes_both_tables_and_picks_the_newest(log_lines: Any) -> None:
    from app.repositories.submissions import ListingItemRepository

    capture = log_lines()
    a, b = UUID(int=10), UUID(int=11)
    session = _RowSession([("SKU-1", a), ("SKU-1", b), ("SKU-2", b)])
    repo = ListingItemRepository(session, TENANT)  # type: ignore[arg-type]
    out = await repo.listing_ids_by_sku(ACCOUNT, ["SKU-2", "SKU-1"])
    assert out == {"SKU-1": a, "SKU-2": b}
    ((stmt, _),) = session.executed
    sql = _sql(stmt)
    assert "listing_items.tenant_id = " in sql and "listings.tenant_id = " in sql
    assert "listings.marketplace_account_id = " in sql
    assert "listings.archived_at IS NULL" in sql
    assert "listings.last_published_at DESC NULLS LAST, listings.id" in sql
    (line,) = [
        x for x in capture.lines() if x.get("message") == "listing_items.sku_on_two_listings"
    ]
    assert line["shared"] == 1 and "SKU-1" not in capture.text()


async def test_listing_ids_by_sku_with_no_skus_reads_nothing() -> None:
    from app.repositories.submissions import ListingItemRepository

    session = _RowSession([])
    repo = ListingItemRepository(session, TENANT)  # type: ignore[arg-type]
    assert await repo.listing_ids_by_sku(ACCOUNT, []) == {}
    assert session.executed == []


async def test_live_for_entity_is_scoped_and_live_only() -> None:
    from app.repositories.jobs import JobRunRepository
    from mkos_schemas.enums import JobKind

    session = _RowSession([])
    repo = JobRunRepository(session, TENANT)  # type: ignore[arg-type]
    assert await repo.live_for_entity(JobKind.BULK_IMPORT, "catalog_import", ACCOUNT) is None
    ((stmt, _),) = session.executed
    sql = _sql(stmt)
    assert "job_runs.tenant_id = " in sql
    assert "job_runs.status IN" in sql and "job_runs.entity_type = " in sql
    params = stmt.compile(dialect=DIALECT).params
    assert sorted(params["status_1"]) == ["queued", "running"]


async def test_lock_entity_takes_a_transaction_lock_in_its_own_unit_of_work() -> None:
    from app.repositories.jobs import JobRunRepository

    session = _RowSession([])
    repo = JobRunRepository(session, TENANT)  # type: ignore[arg-type]
    await repo.lock_entity(f"catalog_import:{ACCOUNT}")
    ((stmt, params),) = session.executed
    assert "pg_advisory_xact_lock(hashtextextended(:k, 0))" in str(stmt)
    assert params == {"k": f"catalog_import:{ACCOUNT}"}
    for bad in ("", "  ", "x" * 201):
        with pytest.raises(ValueError):
            await repo.lock_entity(bad)
    other = JobRunRepository(_RowSession([], tenant=OTHER), TENANT)  # type: ignore[arg-type]
    with pytest.raises(CrossTenantQueryError):
        await other.lock_entity("x")
