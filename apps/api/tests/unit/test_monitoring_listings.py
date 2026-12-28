"""V2 week 2 T48: the reads around the plain answers, without a database: each names the brand, and
a page costs a fixed number of queries. The DB leg is `tests/integration/test_monitoring_api.py`."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.errors import NotFoundError
from app.db.guard import TENANT_INFO_KEY
from app.repositories.jobs import JobRunRepository
from app.repositories.listing_health import ListingSnapshotRepository
from app.repositories.listing_issues import ListingIssueRepository
from app.repositories.listings import ListingRepository
from app.repositories.marketplace_accounts import MarketplaceAccountRepository
from app.repositories.products import ProductRepository
from app.repositories.submissions import ListingItemRepository
from app.services import monitoring_listings
from app.services.monitoring.inbox import MESSAGES
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind
from sqlalchemy.dialects import postgresql

TENANT = uuid.UUID(int=1)
ACCOUNT, OTHER = uuid.UUID(int=2), uuid.UUID(int=3)
NOW = datetime.now(UTC)
READ = NOW - timedelta(hours=3)
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
PRINCIPAL: Any = SimpleNamespace(tenant_id=TENANT, user_id=uuid.uuid4())


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def all(self) -> list[Any]:
        return self.rows

    def scalars(self) -> _Result:
        return self

    def scalar_one_or_none(self) -> Any:
        return self.rows[0] if self.rows else None

    def __iter__(self) -> Any:
        return iter(self.rows)


class _Session:
    """Records each statement and answers it by the first table it names."""

    def __init__(self, tables: dict[str, list[Any]]) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: TENANT}
        self.tables = tables
        self.sql: list[str] = []

    async def execute(self, stmt: Any, *args: Any, **kw: Any) -> _Result:
        text = str(stmt.compile(dialect=DIALECT, compile_kwargs={"literal_binds": True}))
        self.sql.append(text)
        table = text.split("\nFROM ", 1)[1].split()[0].strip(",")
        if "max(listing_snapshots" in text:
            table = "on_sale"
        elif "listing_issues.status = 'open'" in text and "open_alerts" in self.tables:
            table = "open_alerts"
        return _Result(self.tables.get(table, []))


def _listing(n: int, account: uuid.UUID = ACCOUNT) -> Any:
    return SimpleNamespace(
        id=uuid.UUID(int=100 + n),
        product_id=uuid.UUID(int=500 + n),
        marketplace="amazon",
        marketplace_account_id=account,
        status="published",
        status_reason=None,
        marketplace_state="live",
        live_confirmed_at=NOW - timedelta(days=9),
        last_synced_at=READ,
        next_sync_at=READ + timedelta(hours=24),
        sync_poll_count=1,
        paused_at=None,
        archived_at=None,
        created_at=NOW - timedelta(days=n),
    )


def _item(n: int) -> Any:
    return SimpleNamespace(
        listing_id=uuid.UUID(int=100 + n),
        seller_sku=f"SKU-{n}",
        item_role="standalone",
        marketplace_state="live",
        state_changed_at=NOW - timedelta(days=9),
        live_confirmed_at=NOW - timedelta(days=9),
    )


def _snapshot(n: int, statuses: list[str], account: uuid.UUID = ACCOUNT) -> tuple[Any, ...]:
    side: tuple[Any, ...] = (
        uuid.uuid4(),
        READ,
        READ,
        b"x",
        None,
        [],
        statuses,
        False,
        [],
        None,
        None,
        [],
    )
    return (account, f"SKU-{n}", "amazon", *side)


BOTH = ["BUYABLE", "DISCOVERABLE"]
READ_GAP = timedelta(days=1)


def _put_away(n: int, raised: datetime) -> Any:
    return SimpleNamespace(
        listing_id=uuid.UUID(int=100 + n),
        source="monitor",
        error_code="LISTING_NOT_BUYABLE",
        message="Out of stock.",
        dedupe_key=f"monitor|listing|LISTING_NOT_BUYABLE|sku:SKU-{n}",
        status="dismissed",
        last_seen_at=raised,
    )


def _tables(count: int) -> dict[str, list[Any]]:
    ns = range(1, count + 1)
    return {
        "listings": [_listing(n) for n in ns],
        "products": [(uuid.UUID(int=500 + n), f"Kurta {n}") for n in ns],
        "listing_items": [_item(n) for n in ns],
        "marketplace_accounts": [ACCOUNT],
        "listing_snapshots": [_snapshot(n, BOTH) for n in ns],
    }


@pytest.fixture
def use(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(tables: dict[str, list[Any]]) -> _Session:
        session = _Session(tables)
        db: Any = session
        uow = SimpleNamespace(
            listings=ListingRepository(db, TENANT),
            products=ProductRepository(db, TENANT),
            listing_items=ListingItemRepository(db, TENANT),
            marketplace_accounts=MarketplaceAccountRepository(db, TENANT),
            listing_snapshots=ListingSnapshotRepository(db, TENANT),
            listing_issues=ListingIssueRepository(db, TENANT),
            job_runs=JobRunRepository(db, TENANT),
        )

        @asynccontextmanager
        async def tenant_uow(tenant_id: uuid.UUID, **kw: Any) -> Any:
            assert tenant_id == TENANT
            yield uow

        monkeypatch.setattr(monitoring_listings, "tenant_uow", tenant_uow)
        monkeypatch.setattr(monitoring_listings, "monitoring_on", lambda *a: True)
        return session

    return install


async def test_a_page_costs_the_same_queries_for_one_listing_and_for_many(use: Any) -> None:
    counts = []
    for count in (1, 40):
        session = use(_tables(count))
        data, cursor = await monitoring_listings.list_answers(PRINCIPAL, after=None, limit=50)
        assert len(data) == count and cursor is None
        assert {d["answer"].answer for d in data} == {"good"}
        assert data[0]["product_title"] == "Kurta 1"
        counts.append(len(session.sql))
    assert counts == [8, 8]


async def test_every_read_names_the_brand(use: Any) -> None:
    session = use(_tables(2))
    await monitoring_listings.list_answers(PRINCIPAL, after=(NOW, uuid.UUID(int=9)), limit=1)
    tables = (
        "listings",
        "products",
        "listing_items",
        "marketplace_accounts",
        "listing_snapshots",
        "listing_issues",
        "listing_issues",
        "job_runs",
    )
    assert sorted(sql.split("\nFROM ", 1)[1].split()[0].strip(",") for sql in session.sql) == (
        sorted(tables)
    )
    for sql in session.sql:
        table = sql.split("\nFROM ", 1)[1].split()[0].strip(",")
        assert f"{table}.tenant_id = '{TENANT}'" in sql, sql


async def test_the_cursor_is_the_last_row_of_the_page(use: Any) -> None:
    session = use(_tables(3))
    data, cursor = await monitoring_listings.list_answers(PRINCIPAL, after=None, limit=2)
    assert len(data) == 2 and cursor == (NOW - timedelta(days=2), uuid.UUID(int=102))
    page = session.sql[0]
    assert "listings.live_confirmed_at IS NOT NULL" in page
    assert "listings.archived_at IS NULL" in page
    assert "ORDER BY listings.created_at DESC, listings.id DESC" in page and "LIMIT 3" in page


async def test_each_listing_gets_its_own_rows(use: Any) -> None:
    """A second listing on another account that is not connected, a third with an open alert; a read
    of the same SKU on another account is not this listing's."""
    tables = _tables(4)
    tables["listings"][1].marketplace_account_id = OTHER
    tables["listing_snapshots"][3] = _snapshot(4, ["DISCOVERABLE"])
    tables["listing_snapshots"].append(_snapshot(1, ["DISCOVERABLE"], OTHER))
    tables["listing_issues"] = [
        SimpleNamespace(
            id=uuid.uuid4(),
            listing_id=uuid.UUID(int=103),
            source="monitor",
            error_code="LISTING_SUPPRESSED",
            error_class="unknown",
            field_path="listing",
            marketplace_code=None,
            severity="error",
            message=MESSAGES[ErrorCode.LISTING_SUPPRESSED],
            dedupe_key="monitor|listing|LISTING_SUPPRESSED|sku:SKU-3",
            status="open",
            created_at=READ,
            last_seen_at=READ,
        )
    ]
    use(tables)
    data, _cursor = await monitoring_listings.list_answers(PRINCIPAL, after=None, limit=50)
    assert [d["answer"].answer for d in data] == [
        "good",
        "not_read_since",
        "needs_you",
        "needs_you",
    ]


async def test_a_dismissal_asks_once_when_the_size_was_last_on_sale(use: Any) -> None:
    """Only an alert the seller put away costs the extra read, one for the whole page."""
    raised = NOW - timedelta(days=10)
    for sold, want in ((None, "good"), (NOW - timedelta(days=1), "needs_you")):
        tables = _tables(3)
        tables["listing_items"].append(_item(1))
        tables["listing_items"][-1].seller_sku = "SKU-1B"
        tables["listing_snapshots"].append((ACCOUNT, "SKU-1B", *_snapshot(1, BOTH)[2:]))
        tables["listing_snapshots"][0] = _snapshot(1, ["DISCOVERABLE"])
        tables["listing_issues"] = [_put_away(1, raised), _put_away(2, raised - READ_GAP)]
        tables["open_alerts"] = []
        # the same SKU on another account is not this listing's
        tables["on_sale"] = [(OTHER, "SKU-1", NOW), *([(ACCOUNT, "SKU-1", sold)] if sold else [])]
        session = use(tables)
        data, _cursor = await monitoring_listings.list_answers(PRINCIPAL, after=None, limit=50)
        assert [d["answer"].answer for d in data] == [want, "good", "good"]
        assert len(session.sql) == 9
        (sql,) = [one for one in session.sql if "max(" in one]
        assert f"listing_snapshots.tenant_id = '{TENANT}'" in sql
        assert "listing_snapshots.seller_sku IN ('SKU-1', 'SKU-2')" in sql
        assert f"listing_snapshots.created_at > '{raised - READ_GAP}'" in sql
        assert "'BUYABLE' = ANY (listing_snapshots.statuses)" in sql
        assert "listing_snapshots.suppressed IS false" in sql and "issues" not in sql


async def test_an_empty_page_asks_nothing_more(use: Any) -> None:
    session = use({})
    assert await monitoring_listings.list_answers(PRINCIPAL, after=None, limit=50) == ([], None)
    assert len(session.sql) == 1


async def test_the_reads_ask_for_what_the_rule_needs() -> None:
    session = _Session({})
    db: Any = session
    ids = [uuid.UUID(int=101)]
    issues = ListingIssueRepository(db, TENANT)
    await issues.open_alerts_of(ids)
    await issues.newest_of_codes(ids, "monitor", ["LISTING_NOT_BUYABLE"])
    await JobRunRepository(db, TENANT).live_listings(JobKind.LISTING_STATUS_SYNC, ids)
    await MarketplaceAccountRepository(db, TENANT).active_among([ACCOUNT])
    alerts, newest, jobs, accounts = session.sql
    assert "listing_issues.status = 'open'" in alerts and "|preview" in alerts
    assert "source IN ('amazon_adapter', 'flipkart_adapter', 'monitor')" in alerts
    assert "DISTINCT ON (listing_issues.listing_id, listing_issues.dedupe_key)" in newest
    assert "job_runs.kind = 'listing_status_sync'" in jobs
    assert "job_runs.status IN ('queued', 'running')" in jobs
    assert "marketplace_accounts.status = 'active'" in accounts


async def test_the_status_of_one_listing(use: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    use(_tables(1))
    listing, answer = await monitoring_listings.status_with_answer(PRINCIPAL, uuid.UUID(int=101))
    assert listing.id == uuid.UUID(int=101) and answer is not None and answer.answer == "good"
    never = _tables(1)
    never["listings"][0].live_confirmed_at = None
    session = use(never)
    assert (await monitoring_listings.status_with_answer(PRINCIPAL, uuid.UUID(int=101)))[1] is None
    assert len(session.sql) == 1  # a draft's status costs no more than before
    session = use(_tables(1))
    monkeypatch.setattr(monitoring_listings, "monitoring_on", lambda *a: False)
    assert (await monitoring_listings.status_with_answer(PRINCIPAL, uuid.UUID(int=101)))[1] is None
    assert len(session.sql) == 1
    use({})
    with pytest.raises(NotFoundError):
        await monitoring_listings.status_with_answer(PRINCIPAL, uuid.uuid4())
