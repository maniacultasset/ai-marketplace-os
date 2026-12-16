"""Readiness Q7: the listing-health retention prune (`app.repositories.health_retention`) on the
real schema, as `migrator` (`SET SESSION AUTHORIZATION`, as the maintenance job's login), inside
the test's rolled-back transaction. Each keep rule has a case: the newest keyword set of a listing;
the newest and the newest `succeeded` scan of a target, a scan a fix, a keyword set or an open
Inbox mirror names, and the reused source a kept scan names; the newest snapshot rows of a SKU, a
row a scan or a live `health_scan` job names, and the drift-baseline rows around a listing's last
publish. app_rw can delete none of these rows, a migrator DELETE without the prune GUC is refused
on the guarded tables, another tenant is never touched, and a batch boundary loses nothing."""

from __future__ import annotations

import random
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import psycopg
import pytest
from app.repositories import health_retention as hr
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.sql.elements import TextClause

from . import factories as f
from .conftest import expect_sqlstate
from .integrity_support import as_app_rw, as_migrator, scalar, set_gucs
from .ops_support import job_run, make_publishable, seed_tenant

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

Conn = psycopg.Connection[tuple[Any, ...]]
NOW = datetime.now(UTC)
OLD = NOW - timedelta(days=200)  # past the 90-day windows below
WINDOWS = hr.Windows(keyword_sets=90, scans=90, snapshots=90, landing_s=172_800)
SUMMARY: dict[str, Any] = {
    "status": "succeeded",
    "report": {"band": "healthy"},
    "engine_version": "stub-1",
    "checks_version": 3,
    "band": "healthy",
    "coverage": "0.9",
    "confidence": "high",
}
_DIALECT = PGDialect_psycopg()  # type: ignore[no-untyped-call]


class _Tx:
    def __init__(self, conn: Conn) -> None:
        self._conn = conn

    @staticmethod
    def _sql(stmt: TextClause) -> str:
        return str(stmt.compile(dialect=_DIALECT))

    async def execute(self, stmt: TextClause, params: Mapping[str, Any]) -> int:
        return self._conn.execute(self._sql(stmt), dict(params)).rowcount

    async def fetch(self, stmt: TextClause, params: Mapping[str, Any]) -> list[tuple[Any, ...]]:
        return [tuple(r) for r in self._conn.execute(self._sql(stmt), dict(params)).fetchall()]


def _begin(conn: Conn) -> Any:
    @asynccontextmanager
    async def begin() -> AsyncIterator[_Tx]:
        yield _Tx(conn)

    return begin


async def _prune(db: Conn, tenant: UUID, windows: hr.Windows = WINDOWS) -> dict[str, int]:
    with as_migrator(db):
        return await hr.prune_tenant(_begin(db), tenant, windows)


def _exists(db: Conn, table: str, row: UUID) -> bool:
    return bool(scalar(db, f"SELECT count(*) FROM {table} WHERE id = %s", (row,)))  # noqa: S608


def _at(days: float) -> datetime:
    return NOW - timedelta(days=days)


def _listing_row(
    db: Conn, tenant: UUID, account: UUID, listing: UUID, sku: str, at: datetime
) -> UUID:
    return f.listing_snapshot(
        db, tenant, account, seller_sku=sku, listing_id=listing, created_at=at, fetched_at=at
    )


def _sku_row(db: Conn, tenant: UUID, account: UUID, sku: str, days: float) -> UUID:
    return f.listing_snapshot(
        db, tenant, account, seller_sku=sku, created_at=_at(days), fetched_at=_at(days)
    )


# ---- privileges ----


def test_app_rw_deletes_none_of_the_rows_and_the_guard_wants_the_prune_guc(db: Conn) -> None:
    side = seed_tenant(db)
    snapshot = f.listing_snapshot(db, side.tenant_id, side.account_id)
    scan = f.health_scan(db, side.tenant_id, snapshot_id=snapshot)
    with as_app_rw(db, side.tenant_id):
        for table, row in (("listing_snapshots", snapshot), ("health_scans", scan)):
            expect_sqlstate(db, "42501", f"DELETE FROM {table} WHERE id = %s", (row,))  # noqa: S608
    with as_migrator(db):
        set_gucs(db, purge_tenant=None, prune_table=None)
        expect_sqlstate(db, "GRD01", "DELETE FROM health_scans WHERE id = %s", (scan,))
        set_gucs(db, prune_table="public.listing_snapshots")  # the wrong table
        expect_sqlstate(db, "GRD01", "DELETE FROM health_scans WHERE id = %s", (scan,))
        set_gucs(db, prune_table="public.health_scans")
        db.execute("DELETE FROM health_scans WHERE id = %s", (scan,))
    assert not _exists(db, "health_scans", scan)


# ---- keyword sets ----


async def test_keyword_sets_keep_the_newest_of_each_listing(db: Conn) -> None:
    side = seed_tenant(db)
    t, listing, version = side.tenant_id, side.listing_id, side.version_id
    old_a = f.listing_keyword_set(db, t, listing, version, created_at=_at(300))
    old_b = f.listing_keyword_set(db, t, listing, version, created_at=_at(200))
    newest_old = f.listing_keyword_set(db, t, listing, version, created_at=_at(150))
    other = f.listing(db, t)
    alone = f.listing_keyword_set(db, t, other, f.version(db, t, other), created_at=_at(300))
    counts = await _prune(db, t)
    assert counts["listing_keyword_sets"] == 2
    assert not _exists(db, "listing_keyword_sets", old_a)
    assert not _exists(db, "listing_keyword_sets", old_b)
    assert _exists(db, "listing_keyword_sets", newest_old)
    assert _exists(db, "listing_keyword_sets", alone)


# ---- scans ----


async def test_scans_keep_the_newest_and_the_newest_succeeded_of_a_target(db: Conn) -> None:
    side = seed_tenant(db)
    t, listing, version = side.tenant_id, side.listing_id, side.version_id
    draft = {"listing_id": listing, "listing_version_id": version}
    gone = f.health_scan(db, t, created_at=_at(300), **draft)
    result = f.health_check_result(db, t, gone)
    issue = f.health_issue(db, t, gone)
    ok_old = f.health_scan(db, t, created_at=_at(250), **draft, **SUMMARY)
    ok_new = f.health_scan(db, t, created_at=_at(200), **draft, **SUMMARY)
    newest = f.health_scan(db, t, created_at=_at(150), **draft)  # unavailable, but the newest
    other = f.listing(db, t)
    young = f.health_scan(
        db, t, created_at=_at(10), listing_id=other, listing_version_id=f.version(db, t, other)
    )
    counts = await _prune(db, t)
    assert counts["health_scans"] == 2 and counts["health_check_results"] == 1
    assert counts["health_issues"] == 1
    for row in (gone, ok_old):
        assert not _exists(db, "health_scans", row)
    assert not _exists(db, "health_check_results", result)
    assert not _exists(db, "health_issues", issue)
    for row in (ok_new, newest, young):
        assert _exists(db, "health_scans", row)


async def test_scans_named_by_a_fix_a_keyword_set_or_an_open_alert_stay(db: Conn) -> None:
    side = seed_tenant(db)
    t, listing, version = side.tenant_id, side.listing_id, side.version_id
    draft = {"listing_id": listing, "listing_version_id": version}
    by_fix = f.health_scan(db, t, created_at=_at(400), **draft)
    f.optimization_version(db, t, listing, version, by_fix)
    by_set = f.health_scan(db, t, created_at=_at(390), **draft)
    f.listing_keyword_set(db, t, listing, version, scan_id=by_set, created_at=_at(1))
    by_alert = f.health_scan(db, t, created_at=_at(380), **draft)
    inbox = f.listing_issue(db, t, listing)
    f.health_issue(db, t, by_alert, listing_issue_id=inbox)
    plain = f.health_scan(db, t, created_at=_at(370), **draft)
    f.health_issue(db, t, plain)  # an issue with no Inbox mirror does not pin its scan
    f.health_scan(db, t, created_at=_at(5), **draft)  # the newest
    await _prune(db, t)
    for row in (by_fix, by_set, by_alert):
        assert _exists(db, "health_scans", row)
    assert not _exists(db, "health_scans", plain)


async def test_a_kept_reuse_pins_its_source_and_a_doomed_chain_goes_whole(
    db: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hr, "SCAN_CHUNK", 1)  # one scan per transaction: the chain order matters
    side = seed_tenant(db)
    t, listing, version = side.tenant_id, side.listing_id, side.version_id
    draft = {"listing_id": listing, "listing_version_id": version}
    source = f.health_scan(db, t, created_at=_at(500), **draft, **SUMMARY)
    f.health_scan(db, t, created_at=_at(5), previous_scan_id=source, **draft, **SUMMARY)
    other = f.listing(db, t)
    other_draft = {"listing_id": other, "listing_version_id": f.version(db, t, other)}
    first = f.health_scan(db, t, created_at=_at(400), **other_draft, **SUMMARY)
    second = f.health_scan(
        db, t, created_at=_at(300), previous_scan_id=first, **other_draft, **SUMMARY
    )
    third = f.health_scan(
        db, t, created_at=_at(200), previous_scan_id=second, **other_draft, **SUMMARY
    )
    f.health_scan(db, t, created_at=_at(1), **other_draft, **SUMMARY)  # the newest of `other`
    counts = await _prune(db, t)
    assert _exists(db, "health_scans", source)
    for row in (first, second, third):
        assert not _exists(db, "health_scans", row)
    assert counts["health_scans"] == 3


async def test_snapshot_scans_are_ranked_per_seller_sku(db: Conn) -> None:
    side = seed_tenant(db)
    t = side.tenant_id
    rows = [
        f.listing_snapshot(
            db, t, side.account_id, seller_sku="SKU-R", created_at=_at(d), fetched_at=_at(d)
        )
        for d in (300, 250, 5)
    ]
    older = f.health_scan(db, t, snapshot_id=rows[0], created_at=_at(300), **SUMMARY)
    newer = f.health_scan(db, t, snapshot_id=rows[1], created_at=_at(250), **SUMMARY)
    await _prune(db, t)
    assert not _exists(db, "health_scans", older)
    assert _exists(db, "health_scans", newer)  # the newest scan of the SKU
    assert not _exists(db, "listing_snapshots", rows[0])  # its scan went first
    assert _exists(db, "listing_snapshots", rows[1])  # a kept scan names it (and the newest old)


async def test_an_open_score_drop_keeps_its_scan_and_that_scans_baseline(db: Conn) -> None:
    """The drop closes against the baseline of the scan that dropped (its job's scan, then the
    newest earlier same-rubric scan of other content). A later scan of the same content makes
    the dropping scan neither the newest nor the newest succeeded; both still stay."""
    side = seed_tenant(db)
    t, account, listing = side.tenant_id, side.account_id, side.listing_id
    sku = "SKU-DROP"

    def row(days: float, digest: int) -> UUID:
        return f.listing_snapshot(
            db, t, account, seller_sku=sku, listing_id=listing, created_at=_at(days),
            fetched_at=_at(days), content_digest=bytes([digest]) * 32,
        )  # fmt: skip

    def scan(snapshot: UUID, days: float, score: int, **columns: Any) -> UUID:
        return f.health_scan(
            db, t, snapshot_id=snapshot, created_at=_at(days), reason="monitor", score=score,
            **{**SUMMARY, **columns},
        )  # fmt: skip

    older = scan(row(320, 1), 320, 95)  # an older baseline the pick passes over
    baseline = scan(row(300, 2), 300, 90)
    same = scan(row(260, 3), 260, 88, checks_version=4)  # another rubric: never the baseline
    job = job_run(db, t)
    dropping = scan(row(200, 5), 200, 70, job_run_id=job)
    scan(row(150, 5), 150, 70)  # the same content again: the newest, no other content
    f.listing_issue(
        db, t, listing, source="monitor", field_path="listing", error_code="HEALTH_SCORE_DROP",
        error_class="content_error", severity="warning", job_id=job,
        dedupe_key=f"monitor|listing|HEALTH_SCORE_DROP|sku:{sku}",
    )  # fmt: skip
    await _prune(db, t)
    assert _exists(db, "health_scans", dropping)
    assert _exists(db, "health_scans", baseline)
    for gone in (older, same):
        assert not _exists(db, "health_scans", gone), gone


async def test_a_closed_score_drop_keeps_nothing(db: Conn) -> None:
    side = seed_tenant(db)
    t, account, listing = side.tenant_id, side.account_id, side.listing_id
    snaps = [
        f.listing_snapshot(
            db, t, account, seller_sku="SKU-SHUT", listing_id=listing, created_at=_at(d),
            fetched_at=_at(d), content_digest=bytes([d % 250]) * 32,
        )
        for d in (300, 200, 150)
    ]  # fmt: skip
    job = job_run(db, t)
    baseline = f.health_scan(db, t, snapshot_id=snaps[0], created_at=_at(300), score=90, **SUMMARY)
    dropping = f.health_scan(
        db, t, snapshot_id=snaps[1], created_at=_at(200), score=70, job_run_id=job, **SUMMARY
    )
    f.health_scan(db, t, snapshot_id=snaps[2], created_at=_at(150), score=72, **SUMMARY)
    f.listing_issue(
        db, t, listing, source="monitor", field_path="listing", error_code="HEALTH_SCORE_DROP",
        error_class="content_error", severity="warning", job_id=job, status="resolved",
        resolution="revalidated_clean", resolved_at=_at(100),
        dedupe_key="monitor|listing|HEALTH_SCORE_DROP|sku:SKU-SHUT",
    )  # fmt: skip
    await _prune(db, t)
    for gone in (baseline, dropping):
        assert not _exists(db, "health_scans", gone), gone


# ---- snapshots ----


async def test_snapshots_keep_the_newest_rows_and_the_rows_others_name(db: Conn) -> None:
    side = seed_tenant(db)
    t, account = side.tenant_id, side.account_id

    def row(days: float) -> UUID:
        return f.listing_snapshot(
            db, t, account, seller_sku="SKU-S", created_at=_at(days), fetched_at=_at(days)
        )

    r1, r2, r3, r4, r5, r6 = row(400), row(350), row(300), row(250), row(200), row(10)
    f.health_scan(db, t, snapshot_id=r2, created_at=_at(1))  # a young scan names r2
    job_run(
        db, t, kind="health_scan", entity_type="health_scan", status="queued",
        payload_json={"scan_id": None, "snapshot_id": str(r3), "reason": "manual"},
    )  # fmt: skip
    job_run(
        db, t, kind="health_scan", entity_type="health_scan", status="succeeded", attempt=1,
        started_at=NOW, finished_at=NOW,
        payload_json={"scan_id": None, "snapshot_id": str(r4), "reason": "manual"},
    )  # fmt: skip
    counts = await _prune(db, t)
    assert not _exists(db, "listing_snapshots", r1)
    assert _exists(db, "listing_snapshots", r2)  # named by a scan
    assert _exists(db, "listing_snapshots", r3)  # named by a live job
    assert not _exists(db, "listing_snapshots", r4)  # the job naming it is finished
    assert _exists(db, "listing_snapshots", r5)  # the newest row older than the window
    assert _exists(db, "listing_snapshots", r6)  # the newest row
    assert counts["listing_snapshots"] == 2


async def test_snapshots_keep_the_drift_baseline_around_the_last_publish(db: Conn) -> None:
    side = seed_tenant(db)
    t, account, listing = side.tenant_id, side.account_id, side.listing_id
    cut = _at(300)

    def row(at: datetime) -> UUID:
        return f.listing_snapshot(
            db, t, account, seller_sku="SKU-D", listing_id=listing, created_at=at, fetched_at=at
        )

    oldest = row(cut - timedelta(days=50))
    before_gone = row(cut - timedelta(days=20))
    last_before = row(cut - timedelta(days=1))
    first_after = row(cut + timedelta(hours=1))
    in_landing = row(cut + timedelta(hours=30))
    after_gone = row(cut + timedelta(days=10))
    newest_old = row(cut + timedelta(days=100))
    row(_at(1))  # the newest
    make_publishable(db, side)  # 0004's publish gate
    job_run(
        db, t, kind="listing_publish", entity_type="listing", entity_id=listing,
        listing_id=listing, created_by=side.user_id, status="succeeded", attempt=1,
        started_at=cut, finished_at=cut, payload_json={"listing_id": str(listing)},
    )  # fmt: skip
    await _prune(db, t)
    for kept in (oldest, last_before, first_after, in_landing, newest_old):
        assert _exists(db, "listing_snapshots", kept), kept
    for gone in (before_gone, after_gone):
        assert not _exists(db, "listing_snapshots", gone), gone


async def test_the_baseline_sql_keeps_every_row_the_python_rule_keeps(db: Conn) -> None:
    """The `baseline` CTE against `drift_rows_kept` (whose answer the unit suite holds to
    `pick_drift_baseline`), over seeded layouts with ties on `created_at`, one publish cut."""
    side = seed_tenant(db)
    t, account, listing = side.tenant_id, side.account_id, side.listing_id
    cut = _at(300)
    make_publishable(db, side)
    job_run(
        db, t, kind="listing_publish", entity_type="listing", entity_id=listing,
        listing_id=listing, created_by=side.user_id, status="succeeded", attempt=1,
        started_at=cut, finished_at=cut, payload_json={"listing_id": str(listing)},
    )  # fmt: skip
    rng = random.Random(11)  # noqa: S311 - a seeded test layout
    layouts: dict[str, list[tuple[datetime, UUID]]] = {}
    for n in range(8):
        sku = f"SKU-L{n}"
        offsets = [rng.choice([-30, -2, 0, 0, 1, 20, 40, 60, 90]) for _ in range(rng.randint(2, 9))]
        rows = []
        for hours in offsets:
            at = cut + timedelta(hours=hours)
            rows.append((at, _listing_row(db, t, account, listing, sku, at)))
        _listing_row(db, t, account, listing, sku, _at(1))  # the newest, young
        layouts[sku] = sorted(rows, key=lambda r: (r[0], str(r[1])))
    await _prune(db, t)
    landing = timedelta(seconds=WINDOWS.landing_s)
    for sku, rows in layouts.items():
        kept = hr.drift_rows_kept([at for at, _ in rows], [cut], landing)
        for i in kept:
            assert _exists(db, "listing_snapshots", rows[i][1]), (sku, i, rows)


async def test_an_adopted_listing_keeps_the_read_it_was_adopted_from(db: Conn) -> None:
    """Bring into Kuinn: the drift baseline of an import-rooted listing with no own publish is the
    first row fetched at or after its `first_published_at` (`adopted_rows`), not the SKU's oldest
    row, so the prune keeps that row too."""
    side = seed_tenant(db)
    t, account = side.tenant_id, side.account_id
    sku = "SKU-ADOPTED"
    adopted_from = _at(180)
    listing = f.listing(
        db, t, marketplace_account_id=account, marketplace_sku=sku,
        first_published_at=adopted_from, last_published_at=adopted_from,
    )  # fmt: skip
    f.version(db, t, listing, generated_by_user_id=side.user_id, origin="import")
    before = _sku_row(db, t, account, sku, 200)  # a catalog read Kuinn never adopted
    adopted = _sku_row(db, t, account, sku, 180)  # the read adopted (fetched at the floor)
    between = _sku_row(db, t, account, sku, 170)
    after = _listing_row(db, t, account, listing, sku, _at(150))
    _listing_row(db, t, account, listing, sku, _at(1))  # the newest, young
    await _prune(db, t)
    for kept in (before, adopted, after):  # the oldest, the adopt floor, the newest old row
        assert _exists(db, "listing_snapshots", kept), kept
    assert not _exists(db, "listing_snapshots", between)


async def test_a_batch_boundary_loses_nothing(db: Conn, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hr, "BATCH", 2)
    monkeypatch.setattr(hr, "SKU_PAGE", 1)
    side = seed_tenant(db)
    t, account = side.tenant_id, side.account_id
    doomed = []
    for sku in ("SKU-1", "SKU-2"):
        doomed += [
            f.listing_snapshot(db, t, account, seller_sku=sku, created_at=_at(d), fetched_at=_at(d))
            for d in (500, 450, 400, 350, 300)
        ]
        f.listing_snapshot(db, t, account, seller_sku=sku, created_at=_at(200), fetched_at=_at(200))
    counts = await _prune(db, t)
    assert counts["listing_snapshots"] == len(doomed) == 10
    assert not any(_exists(db, "listing_snapshots", r) for r in doomed)


# ---- isolation ----


async def test_another_tenant_is_never_touched(db: Conn) -> None:
    a, b = seed_tenant(db), seed_tenant(db)
    rows = {}
    for side in (a, b):
        t = side.tenant_id
        draft = {"listing_id": side.listing_id, "listing_version_id": side.version_id}
        rows[t] = (
            f.health_scan(db, t, created_at=_at(300), **draft),
            _sku_row(db, t, side.account_id, "SKU-I", 300),
        )
        f.health_scan(db, t, created_at=_at(1), **draft)
        _sku_row(db, t, side.account_id, "SKU-I", 250)
        _sku_row(db, t, side.account_id, "SKU-I", 1)
    await _prune(db, a.tenant_id)
    scan_a, snap_a = rows[a.tenant_id]
    scan_b, snap_b = rows[b.tenant_id]
    assert not _exists(db, "health_scans", scan_a)
    assert not _exists(db, "listing_snapshots", snap_a)
    assert _exists(db, "health_scans", scan_b)
    assert _exists(db, "listing_snapshots", snap_b)


async def test_due_tenants_reads_only_rows_past_their_window(db: Conn) -> None:
    old, young = seed_tenant(db), seed_tenant(db)
    _sku_row(db, old.tenant_id, old.account_id, "SKU-O", 200)
    _sku_row(db, young.tenant_id, young.account_id, "SKU-Y", 5)

    class _Rows:
        def __init__(self, rows: list[Any]) -> None:
            self._rows = rows

        def all(self) -> list[Any]:
            return self._rows

    class _Session:  # what `platform_scope()` hands the step, on the read-only platform role
        async def execute(self, stmt: TextClause, params: Mapping[str, Any]) -> _Rows:
            return _Rows(db.execute(_Tx._sql(stmt), dict(params)).fetchall())

    db.execute("SET ROLE app_platform_ro")
    try:
        due = await hr.due_tenants(_Session(), WINDOWS)
    finally:
        db.execute("RESET ROLE")
    assert old.tenant_id in due
    assert young.tenant_id not in due
