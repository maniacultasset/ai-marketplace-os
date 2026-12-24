"""Readiness Q7: the listing-health retention prune (`app.repositories.health_retention`) and its
maintenance step (`periodic.prune_listing_health`). The SQL itself runs in
tests/integration/test_health_retention_prune.py; here: the windows and their floor, the
statements' tenant and batch pins, the guard GUC before every DELETE, the run order, the batch
loops, the drift-baseline keep rule against `pick_drift_baseline`, the step's isolation, and its
switch (`LISTING_HEALTH_PRUNE_ENABLED`, off by default: off, nothing is read or deleted)."""

from __future__ import annotations

import random
import re
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.repositories import health_retention as hr
from app.repositories import retention
from app.repositories.listing_health import SnapshotSide, adopted_rows, pick_drift_baseline
from app.services.monitoring.events import MONITOR_PUBLISH_GRACE_S
from app.workers import periodic
from pydantic import ValidationError
from sqlalchemy.sql.elements import TextClause

DELETES = {
    "listing_keyword_sets": hr.KEYWORD_SETS,
    "health_check_results": hr.SCAN_RESULTS,
    "health_issues": hr.SCAN_ISSUES,
    "health_scans": hr.SCANS,
    "listing_snapshots": hr.SNAPSHOTS,
}
TENANT_STATEMENTS = (
    hr.KEYWORD_SETS,
    hr.DOOMED_SCANS,
    hr.SCAN_RESULTS,
    hr.SCAN_ISSUES,
    hr.SCANS,
    hr.ACCOUNTS,
    hr.SNAPSHOT_SKUS,
    hr.SNAPSHOTS,
)


# ---- windows ----


def test_windows_refuse_less_than_the_floor() -> None:
    assert hr.FLOOR_DAYS == 90
    hr.Windows(keyword_sets=90, scans=90, snapshots=90)
    for name in ("keyword_sets", "scans", "snapshots"):
        with pytest.raises(ValueError, match="at least 90"):
            hr.Windows(**{name: 89})


def test_default_landing_is_the_monitor_grace() -> None:
    assert hr.Windows().landing_s == MONITOR_PUBLISH_GRACE_S


def test_settings_default_to_400_days() -> None:
    from app.core.config import Settings

    s = Settings(_env_file=None, app_env="local")
    assert s.listing_snapshot_retention_days == hr.DEFAULT_DAYS == 400
    assert s.health_scan_retention_days == 400
    assert s.listing_keyword_set_retention_days == 400


@pytest.mark.parametrize(
    "field",
    [
        "listing_snapshot_retention_days",
        "health_scan_retention_days",
        "listing_keyword_set_retention_days",
    ],
)
@pytest.mark.parametrize("value", [0, 89, 3651])
def test_settings_refuse_a_window_outside_90_to_3650(field: str, value: int) -> None:
    from app.core.config import Settings

    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env="local", **{field: value})  # type: ignore[arg-type]


def test_windows_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    class S:
        listing_keyword_set_retention_days = 100
        health_scan_retention_days = 200
        listing_snapshot_retention_days = 300

    monkeypatch.setattr(hr, "get_settings", lambda: S())
    assert hr.windows_from_settings(60) == hr.Windows(
        keyword_sets=100, scans=200, snapshots=300, landing_s=60
    )


# ---- the SQL pins ----


def _sql(stmt: TextClause) -> str:
    return " ".join(stmt.text.split())


@pytest.mark.parametrize("stmt", TENANT_STATEMENTS, ids=lambda s: _sql(s)[:40])
def test_every_statement_names_the_tenant(stmt: TextClause) -> None:
    sql = _sql(stmt)
    assert ":t" in sql
    # every read of a tenant table carries a tenant filter (the integration suite proves the
    # other tenant is untouched); the CTE names are not tables
    ctes = {"ranked", "targets", "seeds", "kept", "doomed", "sku_rows", "sku_listings", "cuts",
            "baseline", "LATERAL", "adopt_floors", "drops"}  # fmt: skip
    reads = [t for t in re.findall(r"(?:FROM|JOIN) (\w+)", sql) if t not in ctes]
    assert reads
    assert sql.count("tenant_id") >= len(reads), sql


@pytest.mark.parametrize("table", list(DELETES))
def test_each_delete_is_tenant_scoped_and_bounded(table: str) -> None:
    sql = _sql(DELETES[table])
    assert sql.count("DELETE FROM") == 1
    assert f"DELETE FROM {table} WHERE tenant_id = :t AND " in sql  # noqa: S608 - a pin
    assert "LIMIT :batch" in sql or "= ANY(:ids)" in sql


def test_scans_are_picked_in_chunks_referrer_first() -> None:
    sql = _sql(hr.DOOMED_SCANS)
    assert "LIMIT :chunk" in sql
    assert "c.previous_scan_id = r.id" in sql  # never a scan another scan still names
    assert "WITH RECURSIVE" in sql and "JOIN kept ON h.id = kept.id" in sql  # the reuse chain


def test_scan_keep_rule_names_fixes_keyword_sets_and_open_alerts() -> None:
    sql = _sql(hr.DOOMED_SCANS)
    for needle in (
        "o.before_scan_id",
        "o.after_scan_id",
        "o.verify_scan_id",
        "k.scan_id FROM listing_keyword_sets",
        "l.status = 'open'",
        "newest = 1",
        "status = 'succeeded' AND newest_of_kind = 1",
        "created_at >= now() - make_interval(days => :days)",
    ):
        assert needle in sql, needle


def test_scan_keep_rule_keeps_an_open_score_drop_and_its_baseline() -> None:
    """An open monitor `HEALTH_SCORE_DROP` closes against the baseline of the scan that dropped
    (`score_drop._drop_baseline`: its job's scan, then `previous_for_sku`). Neither is the newest
    scan of its target once a later scan exists, so both are seeds; the baseline pick mirrors
    `previous_for_sku` and `_rateable_baseline`."""
    from app.services.monitoring.inbox import MONITOR_SOURCE
    from mkos_schemas.codes import ErrorCode
    from mkos_schemas.health import INSUFFICIENT_DATA

    sql = _sql(hr.DOOMED_SCANS)
    for needle in (
        f"l.source = '{MONITOR_SOURCE}'",
        f"l.error_code = '{ErrorCode.HEALTH_SCORE_DROP.value}'",
        "h.job_run_id = l.job_id",
        "SELECT d.id FROM drops d",
        # previous_for_sku: same SKU on the account, succeeded, same rubric, earlier, newest
        "bs.marketplace_account_id = d.account_id AND bs.seller_sku = d.seller_sku",
        "b.status = 'succeeded' AND b.id <> d.id",
        "b.checks_version = d.checks_version AND b.engine_version = d.engine_version",
        "b.category_pack_version IS NOT DISTINCT FROM d.category_pack_version",
        "(b.created_at < d.created_at OR (b.created_at = d.created_at AND b.id < d.id))",
        "ORDER BY b.created_at DESC, b.id DESC LIMIT 1",
        # _rateable_baseline: a score, not insufficient data, other content
        f"b.score IS NOT NULL AND b.band IS DISTINCT FROM '{INSUFFICIENT_DATA}'",
        "bs.content_digest IS DISTINCT FROM d.content_digest",
    ):
        assert needle in sql, needle


def test_snapshot_keep_rule() -> None:
    sql = _sql(hr.SNAPSHOTS)
    for needle in (
        "r.by_fetched > 1 AND r.by_created > 1 AND r.in_band > 1",
        "h.snapshot_id = r.id",
        "k.snapshot_id = r.id",
        "j.kind = 'health_scan'",
        "j.payload_json ->> 'snapshot_id' = r.id::text",
        "j.kind = 'listing_publish' AND j.status IN ('succeeded', 'partial')",
        "make_interval(secs => :landing_s)",
        # an adopted listing's baseline: the first row fetched at or after its adopt read
        "v.origin = 'import' AND v.parent_version_id IS NULL",
        "r.fetched_at >= a.floor ORDER BY r.created_at, r.id LIMIT 1",
    ):
        assert needle in sql, needle


def test_live_job_statuses_match_the_job_retention() -> None:
    terminal = ", ".join(f"'{s}'" for s in hr.TERMINAL_JOB_STATUSES)
    assert f"NOT IN ({terminal})" in _sql(hr.SNAPSHOTS)
    assert f"NOT IN ({terminal})" in _sql(retention._JOB_CHAINS)


def test_publish_kinds_match_the_monitor() -> None:
    from app.repositories.jobs import MONITOR_PUBLISH_DONE, MONITOR_PUBLISH_KINDS

    assert MONITOR_PUBLISH_KINDS == ("listing_publish",)
    assert MONITOR_PUBLISH_DONE == ("succeeded", "partial")


def test_the_v2_tables_stay_out_of_the_app_rw_retention() -> None:
    assert set(hr.PRUNED_TABLES).isdisjoint(retention.PRUNED_TABLES)


# ---- the runner, on a fake migrator ----


@dataclass
class FakeDb:
    respond: Callable[[TextClause, dict[str, Any]], Any]
    log: list[tuple[str, TextClause, dict[str, Any]]] = field(default_factory=list)
    transactions: int = 0

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[FakeDb]:
        self.transactions += 1
        self.log.append(("begin", hr._LOCK_TIMEOUT, {}))
        yield self

    async def execute(self, stmt: TextClause, params: Any) -> int:
        self.log.append(("execute", stmt, dict(params)))
        if stmt in (hr._LOCK_TIMEOUT, hr._STATEMENT_TIMEOUT, hr._PRUNE_TABLE):
            return 1
        return int(self.respond(stmt, dict(params)))

    async def fetch(self, stmt: TextClause, params: Any) -> list[tuple[Any, ...]]:
        self.log.append(("fetch", stmt, dict(params)))
        return list(self.respond(stmt, dict(params)))


def _deletes(db: FakeDb) -> list[tuple[str, dict[str, Any]]]:
    """Each DELETE run, with the table the prune GUC named just before it."""
    out: list[tuple[str, dict[str, Any]]] = []
    for i, (kind, stmt, params) in enumerate(db.log):
        if kind == "execute" and stmt in DELETES.values():
            _, prev_stmt, prev_params = db.log[i - 1]
            assert prev_stmt is hr._PRUNE_TABLE, "the GUC is set right before each DELETE"
            out.append((prev_params["table"], params))
    return out


def _world(scan_chunks: list[list[uuid.UUID]], skus: list[list[str]]) -> FakeDb:
    chunks, pages = list(scan_chunks), list(skus)
    account = uuid.uuid4()

    def respond(stmt: TextClause, params: dict[str, Any]) -> Any:
        if stmt is hr.DOOMED_SCANS:
            return [(i,) for i in (chunks.pop(0) if chunks else [])]
        if stmt is hr.ACCOUNTS:
            return [(account,)]
        if stmt is hr.SNAPSHOT_SKUS:
            return [(s,) for s in (pages.pop(0) if pages else [])]
        if stmt in (hr.SCAN_RESULTS, hr.SCAN_ISSUES, hr.SCANS):
            return len(params["ids"])
        return 2  # a short batch

    return FakeDb(respond)


async def test_prune_tenant_runs_children_first_with_the_guc_naming_each_table() -> None:
    tenant = uuid.uuid4()
    db = _world([[uuid.uuid4(), uuid.uuid4()]], [["sku-a"]])
    counts = await hr.prune_tenant(db.begin, tenant, hr.Windows())
    assert list(counts) == list(hr.PRUNED_TABLES)
    assert counts == {
        "listing_keyword_sets": 2,
        "health_check_results": 2,
        "health_issues": 2,
        "health_scans": 2,
        "listing_snapshots": 2,
    }
    tables = [table for table, _ in _deletes(db)]
    assert tables == [f"public.{t}" for t in hr.PRUNED_TABLES]
    for _, params in _deletes(db):
        assert params["t"] == tenant


async def test_every_transaction_sets_its_timeouts_first() -> None:
    db = _world([[uuid.uuid4()]], [["sku-a"]])
    await hr.prune_tenant(db.begin, uuid.uuid4(), hr.Windows())
    for i, (kind, _, _) in enumerate(db.log):
        if kind == "begin":
            assert db.log[i + 1][1] is hr._LOCK_TIMEOUT
            assert db.log[i + 2][1] is hr._STATEMENT_TIMEOUT
    assert "SET LOCAL lock_timeout = '5s'" in hr._LOCK_TIMEOUT.text


async def test_a_drain_runs_until_a_short_batch() -> None:
    sizes = [hr.BATCH, hr.BATCH, 3]
    db = FakeDb(lambda stmt, params: sizes.pop(0))
    assert await hr.prune_keyword_sets(db.begin, uuid.uuid4(), 400) == 2 * hr.BATCH + 3
    assert db.transactions == 3
    assert all(p["batch"] == hr.BATCH and p["days"] == 400 for _, p in _deletes(db))


async def test_a_drain_stops_at_the_batch_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "MAX_BATCHES", 4)
    db = FakeDb(lambda stmt, params: hr.BATCH)
    assert await hr.prune_keyword_sets(db.begin, uuid.uuid4(), 400) == 4 * hr.BATCH
    assert db.transactions == 4


async def test_scans_go_chunk_by_chunk_until_none_is_left() -> None:
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    db = _world([[a, b], [c]], [])
    out = await hr.prune_scans(db.begin, uuid.uuid4(), 180)
    assert out == {"health_check_results": 3, "health_issues": 3, "health_scans": 3}
    fetched = [p for kind, stmt, p in db.log if stmt is hr.DOOMED_SCANS]
    assert len(fetched) == 3  # the third finds nothing and stops
    assert all(p["chunk"] == hr.SCAN_CHUNK and p["days"] == 180 for p in fetched)
    # results, issues, then the scans, in the chunk's own transaction
    first = [t for t, _ in _deletes(db)][:3]
    assert first == ["public.health_check_results", "public.health_issues", "public.health_scans"]


async def test_snapshot_pages_follow_the_sku_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "SKU_PAGE", 2)
    db = _world([], [["a", "b"], ["c"]])
    windows = hr.Windows(snapshots=120, landing_s=60)
    await hr.prune_snapshots(db.begin, uuid.uuid4(), windows)
    pages = [p for kind, stmt, p in db.log if stmt is hr.SNAPSHOT_SKUS]
    assert [p["after"] for p in pages] == ["", "b"]
    assert all(p["days"] == 120 and p["page"] == 2 for p in pages)
    deletes = [p for t, p in _deletes(db)]
    assert [d["skus"] for d in deletes] == [["a", "b"], ["c"]]
    assert all(d["landing_s"] == 60 and d["days"] == 120 for d in deletes)


def test_pruner_needs_the_migrator_url(monkeypatch: pytest.MonkeyPatch) -> None:
    class S:
        alembic_database_url = None

    monkeypatch.setattr(hr, "get_settings", lambda: S())

    async def open_it() -> None:
        async with hr.pruner():
            pass

    import asyncio

    with pytest.raises(RuntimeError, match="ALEMBIC_DATABASE_URL"):
        asyncio.run(open_it())


# ---- the drift baseline keep rule vs the monitor's pick ----

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def _side(i: int, at: datetime, digest: int) -> SnapshotSide:
    return SnapshotSide(
        snapshot_id=uuid.UUID(int=i + 1),
        created_at=at,
        fetched_at=at,
        content_digest=bytes([digest]) * 32,
        field_digests=None,
        normalised_errors=None,
        statuses=(),
        suppressed=False,
        price=None,
    )


def test_drift_keep_rule_leaves_the_monitor_baseline_unchanged() -> None:
    rng = random.Random(7)  # noqa: S311 - a seeded test sequence, not a secret
    landing = timedelta(hours=48)
    for _ in range(3000):
        n = rng.randint(1, 12)
        times = sorted(T0 + timedelta(hours=rng.randint(0, 24 * 20)) for _ in range(n))
        sides = [_side(i, at, rng.randint(0, 2)) for i, at in enumerate(times)]
        cuts: list[datetime | None] = [
            rng.choice([None, T0 + timedelta(hours=rng.randint(-24, 24 * 21))])
            for _ in range(rng.randint(1, 3))
        ]
        kept = hr.drift_rows_kept([s.created_at for s in sides], cuts, landing)
        removable = [i for i in range(n) if i not in kept]
        gone = {i for i in removable if rng.random() < 0.7}
        left = [s for i, s in enumerate(sides) if i not in gone]
        for cut in cuts:
            assert pick_drift_baseline(left, cut, landing) == pick_drift_baseline(
                sides, cut, landing
            ), (times, cut, kept, gone)


def _fetched_side(i: int, at: datetime, fetched: datetime, digest: int) -> SnapshotSide:
    return SnapshotSide(
        snapshot_id=uuid.UUID(int=i + 1),
        created_at=at,
        fetched_at=fetched,
        content_digest=bytes([digest]) * 32,
        field_digests=None,
        normalised_errors=None,
        statuses=(),
        suppressed=False,
        price=None,
    )


def test_drift_keep_rule_of_an_adopted_listing_leaves_its_baseline_unchanged() -> None:
    """Bring into Kuinn: the baseline reads from the adopted read on (`adopted_rows`); the keep
    rule keeps that row, so the pick is the same once any other row is gone."""
    rng = random.Random(13)  # noqa: S311 - a seeded test sequence, not a secret
    landing = timedelta(hours=48)
    for _ in range(3000):
        n = rng.randint(1, 12)
        times = sorted(T0 + timedelta(hours=rng.randint(0, 24 * 20)) for _ in range(n))
        sides = [
            _fetched_side(i, at, at - timedelta(hours=rng.randint(0, 30)), rng.randint(0, 2))
            for i, at in enumerate(times)
        ]
        floor = rng.choice([None, T0 + timedelta(hours=rng.randint(-24, 24 * 21))])
        cuts: list[datetime | None] = [
            rng.choice([None, T0 + timedelta(hours=rng.randint(-24, 24 * 21))])
            for _ in range(rng.randint(1, 3))
        ]
        kept = hr.drift_rows_kept(
            [s.created_at for s in sides],
            cuts,
            landing,
            fetched=[s.fetched_at for s in sides],
            floor=floor,
        )
        gone = {i for i in range(n) if i not in kept and rng.random() < 0.7}
        left = [s for i, s in enumerate(sides) if i not in gone]
        for cut in cuts:
            assert pick_drift_baseline(adopted_rows(left, floor), cut, landing) == (
                pick_drift_baseline(adopted_rows(sides, floor), cut, landing)
            ), (times, floor, cut, kept, gone)


def test_drift_keep_rule_of_no_rows() -> None:
    assert hr.drift_rows_kept([], [T0], timedelta(hours=1)) == set()


# ---- the maintenance step ----


def _wire_step(
    monkeypatch: pytest.MonkeyPatch,
    due: list[uuid.UUID],
    bad: set[uuid.UUID],
    *,
    enabled: bool = True,
) -> list[str]:
    """The step's seams, recording each one entered: `scope` (the platform read), `due` (the
    tenant query), `prune` (a tenant's prune) and `pruner` (the migrator connection)."""
    opened: list[str] = []

    @asynccontextmanager
    async def scope() -> AsyncIterator[object]:
        opened.append("scope")
        yield object()

    async def fake_due(session: Any, windows: hr.Windows) -> list[uuid.UUID]:
        assert windows.landing_s == MONITOR_PUBLISH_GRACE_S
        opened.append("due")
        return due

    async def fake_prune(begin: Any, tenant_id: uuid.UUID, windows: hr.Windows) -> dict[str, int]:
        opened.append("prune")
        if tenant_id in bad:
            raise RuntimeError("lock timeout")
        return dict.fromkeys(hr.PRUNED_TABLES, 1)

    @asynccontextmanager
    async def fake_pruner() -> AsyncIterator[object]:
        opened.append("pruner")
        yield object()

    monkeypatch.setattr(
        periodic, "get_settings", lambda: SimpleNamespace(listing_health_prune_enabled=enabled)
    )
    monkeypatch.setattr(periodic, "platform_scope", scope)
    monkeypatch.setattr(hr, "windows_from_settings", lambda landing: hr.Windows(landing_s=landing))
    monkeypatch.setattr(hr, "due_tenants", fake_due)
    monkeypatch.setattr(hr, "prune_tenant", fake_prune)
    monkeypatch.setattr(hr, "pruner", fake_pruner)
    return opened


async def test_one_failing_tenant_never_stops_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    bad, good = uuid.uuid4(), uuid.uuid4()
    opened = _wire_step(monkeypatch, [bad, good], {bad})
    totals = await periodic.prune_listing_health()
    assert totals == {**dict.fromkeys(hr.PRUNED_TABLES, 1), "tenants_failed": 1}
    assert opened == ["scope", "due", "pruner", "prune", "prune"]


async def test_nothing_due_opens_no_migrator_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = _wire_step(monkeypatch, [], set())
    totals = await periodic.prune_listing_health()
    assert totals == {**dict.fromkeys(hr.PRUNED_TABLES, 0), "tenants_failed": 0}
    assert opened == ["scope", "due"]


# ---- the step's switch (LISTING_HEALTH_PRUNE_ENABLED) ----


def test_the_prune_switch_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import Settings

    monkeypatch.delenv("LISTING_HEALTH_PRUNE_ENABLED", raising=False)
    assert Settings(_env_file=None, app_env="local").listing_health_prune_enabled is False


async def test_switch_off_reads_and_deletes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard-must-fail: a tenant is due, yet with the switch off the step enters no seam (no
    platform read, no tenant query, no migrator connection, no prune) and reports zero counts.
    Without the guard the same world prunes the tenant (the test below)."""
    opened = _wire_step(monkeypatch, [uuid.uuid4()], set(), enabled=False)
    totals = await periodic.prune_listing_health()
    assert totals == {**dict.fromkeys(hr.PRUNED_TABLES, 0), "tenants_failed": 0}
    assert opened == []


async def test_switch_on_prunes_the_same_world(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = _wire_step(monkeypatch, [uuid.uuid4()], set(), enabled=True)
    totals = await periodic.prune_listing_health()
    assert totals == {**dict.fromkeys(hr.PRUNED_TABLES, 1), "tenants_failed": 0}
    assert opened == ["scope", "due", "pruner", "prune"]


@pytest.mark.parametrize(("raw", "want"), [("true", True), ("false", False)])
def test_the_prune_switch_reads_its_env_name(
    monkeypatch: pytest.MonkeyPatch, raw: str, want: bool
) -> None:
    from app.core.config import Settings

    monkeypatch.setenv("LISTING_HEALTH_PRUNE_ENABLED", raw)
    assert Settings(_env_file=None, app_env="local").listing_health_prune_enabled is want
