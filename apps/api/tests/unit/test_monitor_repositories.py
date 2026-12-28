"""v2-4 T5-T7, T9 (AC1, AC3-AC5, AC7, AC9, AC11; B1, B7, CD1, CD2, CD8): the monitor's repository
reads, without a database. Each names the tenant (on every table it joins), filters as the plan
says and maps its rows; the DB legs are `tests/integration/test_monitor_repos_db.py`."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from app.db.guard import TENANT_INFO_KEY
from app.repositories.jobs import JobRunRepository
from app.repositories.listing_health import (
    HealthScanRepository,
    ListingSnapshotRepository,
    monitor_targets,
)
from app.repositories.listing_issues import ListingIssueRepository
from app.repositories.submissions import ListingItemRepository
from sqlalchemy.dialects import postgresql

TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
ACCOUNT = uuid.UUID("22222222-2222-2222-2222-222222222222")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
T0 = datetime(2026, 12, 20, 21, 0, tzinfo=UTC)


class _Result:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows

    def all(self) -> list[Any]:
        return list(self.rows)

    def scalars(self) -> _Result:
        return _Result([r[0] if isinstance(r, tuple) else r for r in self.rows])

    def first(self) -> Any:
        return self.rows[0] if self.rows else None

    def __iter__(self) -> Any:
        return iter(self.rows)

    def scalar_one_or_none(self) -> Any:
        return self.scalars().first()

    def scalar_one(self) -> Any:
        return self.scalars().first()


class _Session:
    """Records each statement and answers the next queued result (empty when none is left)."""

    def __init__(self, *answers: list[Any]) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: TENANT}
        self.statements: list[Any] = []
        self.answers = list(answers)

    async def execute(self, stmt: Any, *args: Any, **kw: Any) -> _Result:
        self.statements.append(stmt)
        return _Result(self.answers.pop(0) if self.answers else [])


def _sql(stmt: Any) -> str:
    return str(stmt.compile(dialect=DIALECT, compile_kwargs={"literal_binds": True}))


def _repo(cls: Any, session: _Session) -> Any:
    return cls(session, TENANT)


# ---- T5: job reads ----


async def test_publishes_between_matches_each_pair_half_open() -> None:
    a, b = uuid.uuid4(), uuid.uuid4()
    start, end = T0 - timedelta(days=1), T0
    session = _Session([(a, end), (b, start)])
    got = await _repo(JobRunRepository, session).publishes_between(
        [(a, start, end), (b, start, end), (a, end, end + timedelta(hours=1))]
    )
    # a publish at the end bound is in; one at the start bound is out
    assert got == {(a, start, end)}
    sql = _sql(session.statements[0])
    assert f"job_runs.tenant_id = '{TENANT}'" in sql
    assert "job_runs.kind IN ('listing_publish')" in sql
    assert "job_runs.status IN ('succeeded', 'partial')" in sql


async def test_publishes_between_with_no_pairs_runs_nothing() -> None:
    session = _Session()
    assert await _repo(JobRunRepository, session).publishes_between([]) == set()
    assert session.statements == []


async def test_last_publish_at_groups_by_listing() -> None:
    a = uuid.uuid4()
    session = _Session([(a, T0)])
    assert await _repo(JobRunRepository, session).last_publish_at([a]) == {a: T0}
    sql = _sql(session.statements[0])
    assert "max(job_runs.finished_at)" in sql and "GROUP BY job_runs.listing_id" in sql
    assert f"job_runs.tenant_id = '{TENANT}'" in sql


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (T0.isoformat(), T0),
        ("2026-12-20T21:00:00", T0),
        ("not a time", None),
        (None, None),
    ],
)
async def test_latest_monitor_watermark(raw: Any, want: datetime | None) -> None:
    session = _Session([(raw,)] if raw is not None else [])
    got = await _repo(JobRunRepository, session).latest_monitor_watermark(ACCOUNT)
    assert got == want
    sql = _sql(session.statements[0])
    assert "job_runs.kind = 'monitor_pass'" in sql
    assert "job_runs.entity_type = 'monitor_pass'" in sql
    assert "job_runs.status = 'succeeded'" in sql
    assert "job_runs.result_json ? 'watermark'" in sql


async def test_latest_monitor_pending_reads_the_same_pass() -> None:
    stored = [{"seller_sku": "S", "snapshot_id": str(uuid.uuid4()), "severity": "high"}]
    session = _Session([(stored,)])
    got = await _repo(JobRunRepository, session).latest_monitor_pending(ACCOUNT)
    assert got == stored
    sql = _sql(session.statements[0])
    assert "job_runs.result_json['pending_rescans']" in sql
    assert "job_runs.result_json ? 'watermark'" in sql  # the pass the watermark comes from
    assert "job_runs.status = 'succeeded'" in sql
    assert f"job_runs.tenant_id = '{TENANT}'" in sql
    assert f"job_runs.tenant_id = '{TENANT}'" in sql


async def test_published_skus_scopes_both_tables_and_keeps_the_newest_listing() -> None:
    first, second = uuid.uuid4(), uuid.uuid4()
    session = _Session([("SKU-1", first), ("SKU-1", second), ("SKU-2", second)])
    got = await _repo(ListingItemRepository, session).published_skus(ACCOUNT)
    assert got == {"SKU-1": first, "SKU-2": second}
    sql = _sql(session.statements[0])
    assert f"listing_items.tenant_id = '{TENANT}'" in sql
    assert f"listings.tenant_id = '{TENANT}'" in sql
    assert "listings.archived_at IS NULL" in sql
    assert "listings.last_published_at IS NOT NULL" in sql
    assert "listings.last_published_at DESC NULLS LAST" in sql


# ---- T6: snapshot reads ----


async def test_monitored_latest_orders_oldest_first_and_caps() -> None:
    kuinn = {"K-NEW": uuid.uuid4(), "K-OLD": uuid.uuid4()}
    session = _Session(
        [
            ("IMP-1", None, T0 - timedelta(days=2)),
            ("K-OLD", None, T0 - timedelta(days=40)),
            ("IMP-2", None, T0 - timedelta(days=1)),
        ]
    )
    repo = _repo(ListingSnapshotRepository, session)
    got = await repo.monitored_latest(ACCOUNT, 30, kuinn, limit=3)
    assert [m.seller_sku for m in got] == ["K-NEW", "K-OLD", "IMP-1"]
    assert got[0].latest_created_at is None and got[0].listing_id == kuinn["K-NEW"]
    assert got[1].listing_id == kuinn["K-OLD"]
    sql = _sql(session.statements[0])
    assert "DISTINCT ON (listing_snapshots.seller_sku)" in sql
    assert f"listing_snapshots.tenant_id = '{TENANT}'" in sql
    assert "listing_snapshots.seller_sku IN ('K-NEW', 'K-OLD')" in sql


async def test_monitored_latest_without_kuinn_skus_filters_by_age_only() -> None:
    session = _Session([])
    assert (
        await _repo(ListingSnapshotRepository, session).monitored_latest(ACCOUNT, 30, {}, limit=10)
        == []
    )
    assert "seller_sku IN" not in _sql(session.statements[0])


def _price(offers: Any) -> Decimal | None:
    return Decimal(str(offers[0])) if offers else None


def _side_cols(
    snap: uuid.UUID | None,
    at: datetime | None,
    *,
    digests: Any = None,
    errors: Any = None,
    suppressed: bool = False,
    offers: Any = (),
    asin: Any = None,
    missing: Any = None,
) -> tuple[Any, ...]:
    end = (list(offers), asin, missing)
    return (snap, at, at, b"d", digests, errors, ["BUYABLE"], suppressed, *end)


async def test_changed_since_reads_every_window_row_with_its_previous_side() -> None:
    snap, prev, listing = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    digests = {"title": "a" * 64}
    errors = [{"raw_code": "90220", "severity": "error"}, "junk"]
    new_cols = _side_cols(snap, T0, digests=digests, errors=errors, offers=[499])
    prev_cols = _side_cols(prev, T0 - timedelta(days=1))
    session = _Session([(ACCOUNT, "SKU-1", listing, *new_cols, *prev_cols, "monitor")])
    repo = _repo(ListingSnapshotRepository, session)
    (row,) = await repo.changed_since(ACCOUNT, T0 - timedelta(hours=26), T0, price_of=_price)
    assert (row.snapshot_id, row.listing_id, row.created_at) == (snap, listing, T0)
    assert row.origin == "monitor"  # T40: the pass starts no paid scan for a watched read
    assert row.new.field_digests == digests
    # a non-dict item of a stored list is dropped, never raised on
    assert row.new.normalised_errors == ({"raw_code": "90220", "severity": "error"},)
    assert row.new.price == "499"
    assert row.previous is not None and row.previous.snapshot_id == prev
    # NULL stays NULL: unknown, never "changed"
    assert row.previous.field_digests is None and row.previous.normalised_errors is None
    sql = _sql(session.statements[0])
    # guard-must-fail: no `changes` prefilter (a new error on another field must still count)
    assert "changes" not in sql.split("WHERE", 1)[1]  # it is only read (T51)
    assert "LEFT OUTER JOIN LATERAL" in sql
    assert "listing_snapshots.created_at >" in sql and "listing_snapshots.created_at <=" in sql
    # the previous-row LATERAL names the tenant too
    assert sql.count(f"tenant_id = '{TENANT}'") >= 2
    assert "ORDER BY listing_snapshots.created_at, listing_snapshots.id" in sql


async def test_changed_since_a_first_row_has_no_previous_side() -> None:
    cols = _side_cols(uuid.uuid4(), T0, digests=["not", "a", "map"], errors={"x": 1})
    session = _Session([(ACCOUNT, "S", None, *cols, *([None] * len(cols)), "status_sync")])
    repo = _repo(ListingSnapshotRepository, session)
    (row,) = await repo.changed_since(ACCOUNT, T0, T0, price_of=_price)
    assert row.previous is None
    # a malformed stored value reads as unknown
    assert row.new.field_digests is None and row.new.normalised_errors is None


async def test_latest_suppressed_returns_first_rows() -> None:
    snap = uuid.uuid4()
    cols = _side_cols(snap, T0, suppressed=True)
    session = _Session([("SKU-1", None, *cols)])
    repo = _repo(ListingSnapshotRepository, session)
    (got,) = await repo.latest_suppressed(ACCOUNT, price_of=_price)
    assert (got.snapshot_id, got.previous, got.suppressed) == (snap, None, True)
    sql = _sql(session.statements[0])
    assert "DISTINCT ON (listing_snapshots.seller_sku)" in sql
    assert "suppressed IS true" in sql
    assert f"listing_snapshots.tenant_id = '{TENANT}'" in sql


async def test_latest_sides_one_row_per_sku() -> None:
    snap = uuid.uuid4()
    session = _Session([("SKU-1", *_side_cols(snap, T0))])
    repo = _repo(ListingSnapshotRepository, session)
    got = await repo.latest_sides(ACCOUNT, ["SKU-1", "SKU-1"], price_of=_price)
    assert got["SKU-1"].snapshot_id == snap
    sql = _sql(session.statements[0])
    assert "DISTINCT ON (listing_snapshots.seller_sku)" in sql
    assert f"listing_snapshots.tenant_id = '{TENANT}'" in sql
    assert await repo.latest_sides(ACCOUNT, [], price_of=_price) == {}
    assert len(session.statements) == 1


async def test_drift_baselines_first_row_after_the_publish_else_the_oldest() -> None:
    old, after, later, only = (uuid.uuid4() for _ in range(4))
    published = T0 - timedelta(days=2)
    session = _Session(
        [
            ("SKU-1", None, *_side_cols(old, T0 - timedelta(days=5))),
            ("SKU-1", None, *_side_cols(after, T0 - timedelta(days=1))),
            ("SKU-1", None, *_side_cols(later, T0)),
            ("SKU-2", None, *_side_cols(only, T0 - timedelta(days=9))),
        ]
    )
    repo = _repo(ListingSnapshotRepository, session)
    got = await repo.drift_baselines(
        ACCOUNT, {"SKU-1": published, "SKU-2": None}, price_of=_price, landing_s=172_800
    )
    assert got["SKU-1"].snapshot_id == after
    # published before snapshots began (or never): the oldest row
    assert got["SKU-2"].snapshot_id == only
    sql = _sql(session.statements[0])
    assert "ORDER BY listing_snapshots.seller_sku, listing_snapshots.created_at" in sql


async def test_drift_baselines_of_an_adopted_listing_start_at_the_adopted_read() -> None:
    """Bring into Kuinn: a catalog read A before the adopted read B is content Kuinn never
    adopted. With no own publish yet the baseline is B, not the SKU's oldest row A, so a return
    to B is our content and a return to A is still drift."""
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    adopted_from = T0 - timedelta(days=8)
    session = _Session(
        [
            ("SKU-1", adopted_from, *_side_cols(a, T0 - timedelta(days=11))),
            ("SKU-1", adopted_from, *_side_cols(b, adopted_from)),
            ("SKU-1", adopted_from, *_side_cols(c, T0 - timedelta(days=2))),
        ]
    )
    repo = _repo(ListingSnapshotRepository, session)
    got = await repo.drift_baselines(ACCOUNT, {"SKU-1": None}, price_of=_price, landing_s=600)
    assert got["SKU-1"].snapshot_id == b
    sql = _sql(session.statements[0])
    # the floor: an import-rooted listing of the SKU on the account, tenant-scoped
    assert "LEFT OUTER JOIN" in sql and "adopt_floors" in sql
    assert "listing_versions.origin = 'import'" in sql
    assert "listing_versions.parent_version_id IS NULL" in sql
    assert f"listings.tenant_id = '{TENANT}'" in sql
    assert f"listing_versions.tenant_id = '{TENANT}'" in sql
    assert f"listings.marketplace_account_id = '{ACCOUNT}'" in sql


async def test_monitored_count() -> None:
    session = _Session([(7,)])
    assert await _repo(ListingSnapshotRepository, session).monitored_count(ACCOUNT, 30) == 7
    sql = _sql(session.statements[0])
    assert "count(*)" in sql and f"listing_snapshots.tenant_id = '{TENANT}'" in sql


async def test_monitor_targets_amazon_active_live_tenants_only() -> None:
    session = _Session([(TENANT, ACCOUNT)])
    assert await monitor_targets(session, ("amazon", "flipkart")) == [(TENANT, ACCOUNT)]
    sql = _sql(session.statements[0])
    assert "marketplace_accounts.status = 'active'" in sql
    assert "marketplace_accounts.marketplace = 'amazon'" in sql
    assert "tenants.status IN ('trial', 'active')" in sql
    assert "listings.last_published_at IS NOT NULL" in sql and "listing_snapshots" in sql
    # ids only: no credential column
    assert "token" not in sql.split("FROM")[0]


async def test_monitor_targets_amazon_off_reads_nothing() -> None:
    session = _Session()
    assert await monitor_targets(session, ("flipkart",)) == []
    assert session.statements == []


# ---- T7: scan reads ----


async def test_scanned_snapshot_ids_reads_rows_and_scan_jobs() -> None:
    """Guard-must-fail: read rows only and the snapshot named by a queued scan job is missing."""
    by_row, by_job = uuid.uuid4(), uuid.uuid4()
    session = _Session([(by_row,)], [(str(by_job),), ("not-a-uuid",)])
    got = await _repo(HealthScanRepository, session).scanned_snapshot_ids(
        [by_row, by_job, uuid.uuid4()]
    )
    assert got == {by_row, by_job}
    rows_sql, jobs_sql = (_sql(s) for s in session.statements)
    assert f"health_scans.tenant_id = '{TENANT}'" in rows_sql
    assert "job_runs.kind = 'health_scan'" in jobs_sql
    assert "job_runs.payload_json ->> 'snapshot_id'" in jobs_sql
    assert "job_runs.status" not in jobs_sql  # any job status counts
    assert f"job_runs.tenant_id = '{TENANT}'" in jobs_sql


async def test_scanned_snapshot_ids_by_reason_reads_that_reason_only() -> None:
    """Guard-must-fail: drop either reason filter and a manual scan of the row hides a monitor
    rescan of it."""
    session = _Session([], [])
    await _repo(HealthScanRepository, session).scanned_snapshot_ids(
        [uuid.uuid4()], reason="monitor"
    )
    rows_sql, jobs_sql = (_sql(s) for s in session.statements)
    assert "health_scans.reason = 'monitor'" in rows_sql
    assert "job_runs.payload_json ->> 'reason') = 'monitor'" in jobs_sql


async def test_scanned_snapshot_ids_empty_runs_nothing() -> None:
    session = _Session()
    assert await _repo(HealthScanRepository, session).scanned_snapshot_ids([]) == set()
    assert session.statements == []


async def test_by_job() -> None:
    session = _Session()
    assert await _repo(HealthScanRepository, session).by_job(uuid.uuid4()) is None
    assert "health_scans.job_run_id =" in _sql(session.statements[0])


async def test_previous_for_sku_unknown_scan_is_none() -> None:
    session = _Session()
    repo = _repo(HealthScanRepository, session)
    assert await repo.previous_for_sku(ACCOUNT, "SKU-1", uuid.uuid4()) is None
    assert len(session.statements) == 1


async def test_previous_for_sku_scopes_both_tables_and_needs_a_snapshot() -> None:
    before = SimpleNamespace(
        id=uuid.uuid4(),
        created_at=T0,
        checks_version=3,
        engine_version="health-1.0",
        category_pack_version=2,
        snapshot_id=uuid.uuid4(),
    )
    session = _Session([before], [])
    repo = _repo(HealthScanRepository, session)
    assert await repo.previous_for_sku(ACCOUNT, "SKU-1", before.id) is None
    sql = _sql(session.statements[1])
    # a rateable baseline of other content (guard-must-fail: drop any of the three and a manual
    # scan of the same content, or a thin scan, hides a drop)
    assert "health_scans.score IS NOT NULL" in sql
    assert "health_scans.band IS DISTINCT FROM 'insufficient_data'" in sql
    assert "listing_snapshots.content_digest IS DISTINCT FROM (SELECT" in sql
    assert f"listing_snapshots_1.id = '{before.snapshot_id}'" in sql
    assert f"health_scans.tenant_id = '{TENANT}'" in sql
    assert f"listing_snapshots.tenant_id = '{TENANT}'" in sql
    assert "JOIN listing_snapshots ON listing_snapshots.id = health_scans.snapshot_id" in sql
    assert "health_scans.status = 'succeeded'" in sql
    assert "listing_snapshots.seller_sku = 'SKU-1'" in sql
    # the same rubric only: a pin move is never a drop
    assert "health_scans.checks_version = 3" in sql
    assert "health_scans.engine_version = 'health-1.0'" in sql
    assert "health_scans.category_pack_version IS NOT DISTINCT FROM 2" in sql


async def test_monitor_scans_since_maps_baseline() -> None:
    scan = SimpleNamespace(id=uuid.uuid4())
    from decimal import Decimal

    session = _Session([(scan, ACCOUNT, "SKU-1", None, Decimal("80.00"))])
    repo = _repo(HealthScanRepository, session)
    (row,) = await repo.monitor_scans_since(
        ACCOUNT, since=T0, seller_sku="SKU-1", after=(T0, uuid.uuid4()), limit=5
    )
    assert (row.scan, row.seller_sku, row.baseline) == (scan, "SKU-1", Decimal("80.00"))
    sql = _sql(session.statements[0])
    assert "health_scans.reason = 'monitor'" in sql
    assert f"health_scans.tenant_id = '{TENANT}'" in sql
    assert f"listing_snapshots.tenant_id = '{TENANT}'" in sql
    assert "LIMIT 5" in sql
    assert "health_scans_1.checks_version = health_scans.checks_version" in sql
    assert "health_scans_1.engine_version = health_scans.engine_version" in sql
    same_pack = "category_pack_version IS NOT DISTINCT FROM health_scans.category_pack_version"
    assert f"health_scans_1.{same_pack}" in sql


# ---- T9: issue reads ----


async def test_open_for_source() -> None:
    session = _Session()
    repo = _repo(ListingIssueRepository, session)
    assert await repo.open_for_source([], "monitor") == []
    assert session.statements == []
    await repo.open_for_source([uuid.uuid4()], "monitor")
    sql = _sql(session.statements[0])
    assert "listing_issues.source = 'monitor'" in sql and "listing_issues.status = 'open'" in sql
    assert f"listing_issues.tenant_id = '{TENANT}'" in sql


async def test_seen_at_prefers_the_open_row_then_the_newest_closed() -> None:
    session = _Session([("monitor|listing|LISTING_SUPPRESSED|sku:S", T0)])
    got = await _repo(ListingIssueRepository, session).seen_at(
        uuid.uuid4(), ["monitor|listing|LISTING_SUPPRESSED|sku:S"]
    )
    assert got == {"monitor|listing|LISTING_SUPPRESSED|sku:S": T0}
    sql = _sql(session.statements[0])
    assert "DISTINCT ON (listing_issues.dedupe_key)" in sql
    assert "listing_issues.last_seen_at" in sql and "resolved_at" not in sql
    assert f"listing_issues.tenant_id = '{TENANT}'" in sql


# ---- V2 week 2, T40: the watched listings with no next read ----


async def test_watched_without_slot_mirrors_the_rule_and_the_scheduler() -> None:
    from app.repositories.listings import watched_without_slot

    listing = uuid.uuid4()
    session = _Session([SimpleNamespace(tenant_id=TENANT, id=listing)])
    got = await watched_without_slot(
        session, limit=7, marketplaces=("amazon",), tenants=frozenset({TENANT})
    )
    assert got == [(TENANT, listing)]
    sql = _sql(session.statements[0])
    for part in (
        "listings.next_sync_at IS NULL",
        "listings.live_confirmed_at IS NOT NULL",
        "listings.paused_at IS NULL",
        "listings.archived_at IS NULL",
        "listings.status NOT IN ('published', 'publishing')",
        "listings.status_reason IS DISTINCT FROM 'publish_partial'",
        "tenants.status IN ('trial', 'active')",
        "marketplace_accounts.status = 'active'",
        "listings.marketplace IN ('amazon')",
        "job_runs.kind = 'listing_status_sync'",
        "job_runs.status IN ('queued', 'running')",
        "LIMIT 7",
        str(TENANT),
    ):
        assert part in sql, part
    session = _Session([])
    await watched_without_slot(session, limit=7, marketplaces=("amazon",), tenants=None)
    assert str(TENANT) not in _sql(session.statements[0])


async def test_lock_watched_without_slot_asks_the_same_rule_again() -> None:
    from app.repositories.listings import ListingRepository

    session = _Session([])
    assert await _repo(ListingRepository, session).lock_watched_without_slot(uuid.uuid4()) is None
    sql = _sql(session.statements[0])
    assert "FOR UPDATE SKIP LOCKED" in sql and f"tenant_id = '{TENANT}'" in sql
    assert "listings.next_sync_at IS NULL" in sql and "job_runs.kind" in sql
    assert "listings.live_confirmed_at IS NOT NULL" in sql


# ---- V2 week 2, T42: the saved actions, only for a caller that asks ----


async def test_the_saved_actions_are_loaded_only_when_asked() -> None:
    issues, before = [{"code": "1"}], [{"code": "0"}]
    new = (*_side_cols(uuid.uuid4(), T0), issues)
    old = (*_side_cols(uuid.uuid4(), T0 - timedelta(days=1)), before)

    def read(value: Any) -> dict[str, str]:
        return {"seen": value[0]["code"]}

    session = _Session(
        [(ACCOUNT, "S", None, *new, *old, "status_sync")],
        [("S", *new)],
        [("S", None, *new)],
        [(ACCOUNT, "S", None, *new, *old)],
        [("S", *new[:-1])],
    )
    repo = _repo(ListingSnapshotRepository, session)
    ask: dict[str, Any] = {"price_of": _price, "enforced_of": read}
    (row,) = await repo.changed_since(ACCOUNT, T0, T0, **ask)
    assert row.new.enforced == {"seen": "1"} and row.origin == "status_sync"
    assert row.previous is not None and row.previous.enforced == {"seen": "0"}
    assert (await repo.latest_sides(ACCOUNT, ["S"], **ask))["S"].enforced == {"seen": "1"}
    (first,) = await repo.latest_suppressed(ACCOUNT, **ask)
    assert first.new.enforced == {"seen": "1"}
    (pair,), _more = await repo.pairs_for_listing(uuid.uuid4(), before=None, limit=5, **ask)
    assert pair.previous is not None and pair.previous.enforced == {"seen": "0"}
    assert (await repo.latest_sides(ACCOUNT, ["S"], price_of=_price))["S"].enforced is None
    asked = ["listing_snapshots.issues" in _sql(s) for s in session.statements]
    assert asked == [True, True, True, True, False]


# ---- V2 week 2, T52: the ASIN of a row, and its history ----


async def test_each_side_carries_the_asin_of_its_row() -> None:
    new = _side_cols(uuid.uuid4(), T0, asin="B0NEW")
    old = _side_cols(uuid.uuid4(), T0 - timedelta(days=1), asin="B0OLD")
    session = _Session(
        [(ACCOUNT, "S", None, *new, *old, "status_sync")],
        [("S", *new)],
        [(ACCOUNT, "S", None, *new, *old)],
    )
    repo = _repo(ListingSnapshotRepository, session)
    (row,) = await repo.changed_since(ACCOUNT, T0, T0, price_of=_price)
    assert row.previous is not None and (row.previous.asin, row.new.asin) == ("B0OLD", "B0NEW")
    assert (await repo.latest_sides(ACCOUNT, ["S"], price_of=_price))["S"].asin == "B0NEW"
    (pair,), _more = await repo.pairs_for_listing(
        uuid.uuid4(), before=None, limit=5, price_of=_price
    )
    assert pair.previous is not None and (pair.previous.asin, pair.new.asin) == ("B0OLD", "B0NEW")


async def test_asin_history_of_the_asked_skus_of_one_account() -> None:
    day = timedelta(days=1)
    session = _Session([("S", T0 - day, "B0A"), ("S", T0, None), ("T", T0, "B0T")])
    repo = _repo(ListingSnapshotRepository, session)
    got = await repo.asin_history(ACCOUNT, ["T", "S", "S"])
    assert got == {"S": [(T0 - day, "B0A"), (T0, None)], "T": [(T0, "B0T")]}
    sql = _sql(session.statements[0])
    assert f"listing_snapshots.tenant_id = '{TENANT}'" in sql
    assert f"listing_snapshots.marketplace_account_id = '{ACCOUNT}'" in sql
    assert "listing_snapshots.seller_sku IN ('S', 'T')" in sql
    # the order in which each row finds the row before it
    order = "listing_snapshots.seller_sku, listing_snapshots.fetched_at, listing_snapshots.id"
    assert f"ORDER BY {order}" in sql
    assert await repo.asin_history(ACCOUNT, []) == {} and len(session.statements) == 1


async def test_monitor_watermarks_of_the_finished_passes() -> None:
    session = _Session([(T0.isoformat(),), ("not a time",), ("2026-12-19T21:00:00",)])
    got = await _repo(JobRunRepository, session).monitor_watermarks(
        ACCOUNT, since=T0 - timedelta(days=2)
    )
    assert got == [T0, T0 - timedelta(days=1)]
    sql = _sql(session.statements[0])
    assert f"job_runs.tenant_id = '{TENANT}'" in sql and "job_runs.kind = 'monitor_pass'" in sql
    assert f"job_runs.entity_id = '{ACCOUNT}'" in sql and "job_runs.status = 'succeeded'" in sql
    assert "job_runs.finished_at >=" in sql and "job_runs.result_json ? 'watermark'" in sql


# ---- V2 week 2, T51: the facts the write rule noted as gone ----


async def test_each_side_carries_its_missing_facts() -> None:
    note = {"fabric": {"had": 1, "since": T0.isoformat(), "confirmed": True}}
    new = _side_cols(uuid.uuid4(), T0, missing=note)
    old = _side_cols(uuid.uuid4(), T0 - timedelta(days=1), missing="not a map")
    session = _Session([(ACCOUNT, "S", None, *new, *old, "status_sync")])
    repo = _repo(ListingSnapshotRepository, session)
    (row,) = await repo.changed_since(ACCOUNT, T0, T0, price_of=_price)
    assert row.new.missing_facts == note
    assert row.previous is not None and row.previous.missing_facts == {}
    assert "listing_snapshots.changes['missing_facts']" in _sql(session.statements[0])


async def test_missing_facts_history_of_the_asked_skus_of_one_account() -> None:
    note = {"other_images": {"had": 3}}
    session = _Session([("S", T0, note), ("S", T0, None)])
    repo = _repo(ListingSnapshotRepository, session)
    assert await repo.missing_facts_history(ACCOUNT, ["S", "S"]) == {"S": [(T0, note), (T0, {})]}
    sql = _sql(session.statements[0])
    assert f"listing_snapshots.tenant_id = '{TENANT}'" in sql
    assert f"listing_snapshots.marketplace_account_id = '{ACCOUNT}'" in sql
    assert "listing_snapshots.changes ? 'missing_facts'" in sql
    order = "listing_snapshots.seller_sku, listing_snapshots.fetched_at, listing_snapshots.id"
    assert f"ORDER BY {order}" in sql
    assert await repo.missing_facts_history(ACCOUNT, []) == {} and len(session.statements) == 1


# ---- V2 week 2, T53: what the marketplace itself shows ----


async def test_what_the_marketplace_shows_is_read_only_when_asked() -> None:
    new = _side_cols(uuid.uuid4(), T0, offers=["B"])
    old = _side_cols(uuid.uuid4(), T0 - timedelta(days=1), offers=["A"])

    def shown_of(offers: Any) -> dict[str, str]:
        return {"title": offers[0]}

    session = _Session(
        [(ACCOUNT, "S", None, *new, *old, "status_sync")],
        [("S", *new)],
        [(ACCOUNT, "S", None, *new, *old)],
        [("S", *new)],
    )
    repo = _repo(ListingSnapshotRepository, session)
    ask: dict[str, Any] = {"price_of": lambda _o: None, "shown_of": shown_of}
    (row,) = await repo.changed_since(ACCOUNT, T0, T0, **ask)
    assert row.previous is not None
    assert (row.previous.shown, row.new.shown) == ({"title": "A"}, {"title": "B"})
    assert (await repo.latest_sides(ACCOUNT, ["S"], **ask))["S"].shown == {"title": "B"}
    (pair,), _more = await repo.pairs_for_listing(uuid.uuid4(), before=None, limit=5, **ask)
    assert pair.previous is not None and pair.previous.shown == {"title": "A"}
    plain = await repo.latest_sides(ACCOUNT, ["S"], price_of=lambda _o: None)
    assert plain["S"].shown == {}


async def test_shown_history_of_the_asked_skus_of_one_account() -> None:
    session = _Session([("S", T0, ["A"]), ("S", T0, [])])
    repo = _repo(ListingSnapshotRepository, session)
    assert await repo.shown_history(ACCOUNT, ["S", "S"], shown_of=len) == {"S": [(T0, 1), (T0, 0)]}
    sql = _sql(session.statements[0])
    assert f"listing_snapshots.tenant_id = '{TENANT}'" in sql
    assert f"listing_snapshots.marketplace_account_id = '{ACCOUNT}'" in sql
    order = "listing_snapshots.seller_sku, listing_snapshots.fetched_at, listing_snapshots.id"
    assert f"ORDER BY {order}" in sql
    assert await repo.shown_history(ACCOUNT, [], shown_of=len) == {}
    assert len(session.statements) == 1


async def test_own_history_of_the_asked_skus_of_one_account() -> None:
    """The seller's own values as digests and the product number; a read without any attribute
    says nothing of the values."""
    session = _Session(
        [("S", T0, "B0A", True, "d1", None), ("S", T0 + timedelta(days=1), None, False, "d2", "d3")]
    )
    repo = _repo(ListingSnapshotRepository, session)
    paths = {"title": "title", "image": "attributes.main_image"}
    assert await repo.own_history(ACCOUNT, ["S", "S"], paths=paths) == {
        "S": {
            T0: ({"title": "d1", "image": None}, "B0A"),
            T0 + timedelta(days=1): ({"title": None, "image": None}, None),
        }
    }
    asked = session.statements[0].compile(dialect=DIALECT)
    sql = " ".join(str(asked).split())
    assert "listing_snapshots.tenant_id = " in sql and "marketplace_account_id = " in sql
    assert sql.count("listing_snapshots.field_digests ->> ") == 2
    assert {TENANT, ACCOUNT, "title", "attributes.main_image"} <= {
        v for v in asked.params.values() if isinstance(v, str | uuid.UUID)
    }
    assert await repo.own_history(ACCOUNT, [], paths=paths) == {}
    assert len(session.statements) == 1


async def test_the_alert_page_narrows_its_sources_and_never_widens_them() -> None:
    """V2 week 2 T45: the kind filter reads only the sources that can hold the kind; a source that
    is no alert stays out whatever is asked."""
    for asked, want in (
        (None, ["amazon_adapter", "flipkart_adapter", "monitor"]),
        (("amazon_adapter", "health"), ["amazon_adapter"]),
    ):
        db = _Session()
        kw: dict[str, Any] = {} if asked is None else {"sources": asked}
        await ListingIssueRepository(db, TENANT).alerts_page(  # type: ignore[arg-type]
            listing_id=None, open_only=True, after=None, limit=5, **kw
        )
        params = db.statements[0].compile(dialect=DIALECT).params
        assert params["source_1"] == want
