"""v2-4 T5-T7, T9 (AC1, AC3-AC5, AC7, AC9, AC11; B1, B7, CD1, CD2, CD8) as app_rw: the monitor's
repository reads against real rows. Rows are aged at insert time (the admin login sets
`created_at` / `finished_at`; app_rw has no UPDATE on the append-only tables, T0 F7). Another
tenant reads nothing."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from app.db.session import platform_scope
from app.repositories.listing_health import monitor_targets
from app.repositories.uow import tenant_uow
from psycopg.types.json import Jsonb

from . import factories as f
from .auth_support import add_tenant
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, insert_job, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

NOW = datetime.now(UTC)
FAILED_REPORT = {"status": "failed", "error_code": "PUBLISH_FAILED"}
# `ck_health_scans_succeeded`: a succeeded row carries its report and summary
STORED: dict[str, Any] = {
    "report": Jsonb({"band": "healthy"}),
    "engine_version": "stub-1",
    "checks_version": 3,
    "band": "healthy",
    "coverage": Decimal("0.9"),
    "confidence": "high",
}


def _revoke(jw: JobWorld, account: uuid.UUID) -> None:
    jw.conn.execute(
        "UPDATE marketplace_accounts SET status = 'revoked', token_enc = NULL, "
        "kms_key_version = NULL, revoked_at = now() WHERE id = %s",
        (account,),
    )


def _account(jw: JobWorld, slug: str = "acme", **columns: Any) -> tuple[uuid.UUID, uuid.UUID]:
    tenant = jw.tenant(slug)
    return tenant, f.marketplace_account(
        jw.conn, tenant, connected_by_user_id=jw.owner(slug), **columns
    )


def _kuinn(
    jw: JobWorld, tenant: uuid.UUID, account: uuid.UUID, *, published: datetime | None = NOW
) -> tuple[uuid.UUID, str]:
    product = f.product(jw.conn, tenant)
    # `ck_listings_published_at`: a published listing names its first publish too
    listing = f.listing(
        jw.conn,
        tenant,
        product,
        marketplace_account_id=account,
        first_published_at=published,
        last_published_at=published,
    )
    f.listing_item(jw.conn, tenant, listing, product)
    sku = jw.conn.execute("SELECT sku FROM products WHERE id = %s", (product,)).fetchone()
    assert sku is not None
    return listing, str(sku[0])


def _snap(
    jw: JobWorld, tenant: uuid.UUID, account: uuid.UUID, sku: str, at: datetime, **columns: Any
) -> uuid.UUID:
    if columns.get("suppressed") and "suppressed_signal" not in columns:
        # `ck_listing_snapshots_suppressed`: a suppressed row names its signal
        columns["suppressed_signal"] = "listing_suppressed"
    return f.listing_snapshot(
        jw.conn, tenant, account, seller_sku=sku, created_at=at, fetched_at=at, **columns
    )


def _publish(
    jw: JobWorld, tenant: uuid.UUID, listing: uuid.UUID, at: datetime, status: str = "succeeded"
) -> uuid.UUID:
    """A finished publish in the listing's history. `ck_job_runs_no_auto_publish` needs a person
    as `created_by`; the publish gate trigger (which checks the listing is approved *now*) is
    skipped for this one seeded row, as the other history seeds do."""
    publisher = f.member(jw.conn, tenant)
    with jw.conn.transaction():
        jw.conn.execute("SET LOCAL session_replication_role = replica")
        job = insert_job(
            jw.conn,
            tenant,
            kind="listing_publish",
            queue="publish",  # set by the skipped routing trigger otherwise
            entity_type="listing",
            entity_id=listing,
            listing_id=listing,
            created_by=publisher,
            status=status,
            finished_at=at,
            **({"error_report_json": FAILED_REPORT} if status == "failed" else {}),
        )
        jw.conn.execute("SET LOCAL session_replication_role = origin")
    return job


# ---- T5 ----


async def test_publishes_between_bounds_and_status(jobs_db: JobWorld) -> None:
    tenant, account = _account(jobs_db)
    listing, _ = _kuinn(jobs_db, tenant, account)
    other, _ = _kuinn(jobs_db, tenant, account)
    start, end = NOW - timedelta(days=2), NOW - timedelta(days=1)
    _publish(jobs_db, tenant, listing, end)  # at the end bound: in
    _publish(jobs_db, tenant, other, start)  # at the start bound: out
    failed, _ = _kuinn(jobs_db, tenant, account)
    _publish(jobs_db, tenant, failed, end - timedelta(hours=1), status="failed")
    async with tenant_uow(tenant) as uow:
        got = await uow.job_runs.publishes_between(
            [(listing, start, end), (other, start, end), (failed, start, end)]
        )
        assert got == {(listing, start, end)}
        assert (await uow.job_runs.last_publish_at([listing, failed])) == {listing: end}
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.job_runs.publishes_between([(listing, start, end)]) == set()


async def test_latest_monitor_watermark_skips_a_stopped_pass(jobs_db: JobWorld) -> None:
    tenant, account = _account(jobs_db)
    older = NOW - timedelta(days=1)
    for finished, result in (
        (NOW - timedelta(days=1), {"watermark": older.isoformat()}),
        (NOW, {"stopped": "switch_off"}),  # newer, but stores no watermark
    ):
        insert_job(
            jobs_db.conn,
            tenant,
            kind="monitor_pass",
            entity_type="monitor_pass",
            entity_id=account,
            status="succeeded",
            finished_at=finished,
            result_json=result,
        )
    async with tenant_uow(tenant) as uow:
        assert await uow.job_runs.latest_monitor_watermark(account) == older
        assert await uow.job_runs.latest_monitor_watermark(uuid.uuid4()) is None
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.job_runs.latest_monitor_watermark(account) is None


async def test_published_skus_skips_archived_and_unpublished(jobs_db: JobWorld) -> None:
    tenant, account = _account(jobs_db)
    live, live_sku = _kuinn(jobs_db, tenant, account)
    _, draft_sku = _kuinn(jobs_db, tenant, account, published=None)
    archived, archived_sku = _kuinn(jobs_db, tenant, account)
    jobs_db.conn.execute("UPDATE listings SET archived_at = now() WHERE id = %s", (archived,))
    async with tenant_uow(tenant) as uow:
        got = await uow.listing_items.published_skus(account)
    assert got == {live_sku: live}
    assert draft_sku not in got and archived_sku not in got


# ---- T6 ----


async def test_monitored_latest_window_kuinn_and_cap(jobs_db: JobWorld) -> None:
    tenant, account = _account(jobs_db)
    listing, kuinn_sku = _kuinn(jobs_db, tenant, account)
    _snap(jobs_db, tenant, account, "OLD-31", NOW - timedelta(days=31))
    _snap(jobs_db, tenant, account, "NEW-29", NOW - timedelta(days=29))
    async with tenant_uow(tenant) as uow:
        got = await uow.listing_snapshots.monitored_latest(
            account, 30, {kuinn_sku: listing}, limit=10
        )
        assert [m.seller_sku for m in got] == [kuinn_sku, "NEW-29"]
        assert got[0].latest_created_at is None and got[0].listing_id == listing
        capped = await uow.listing_snapshots.monitored_latest(
            account, 30, {kuinn_sku: listing}, limit=1
        )
        assert [m.seller_sku for m in capped] == [kuinn_sku]
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.listing_snapshots.monitored_latest(account, 30, {}, limit=10) == []


def _price(offers: Any) -> Decimal | None:
    return None


async def test_changed_since_window_and_previous_side(jobs_db: JobWorld) -> None:
    """Every row in `(after, until]` is returned (no `changes` prefilter, design 6.4), oldest
    first, each with the SKU's row before it; a first row has none."""
    tenant, account = _account(jobs_db)
    after, until = NOW - timedelta(hours=26), NOW
    first = _snap(jobs_db, tenant, account, "A", after - timedelta(days=1))
    digests = {"title": "a" * 64, "price": "b" * 64, "status": "c" * 64}
    changed = _snap(jobs_db, tenant, account, "A", until, field_digests=Jsonb(digests))
    on_edge = _snap(jobs_db, tenant, account, "B", after)  # `after` is out
    daily = _snap(jobs_db, tenant, account, "C", until - timedelta(hours=1), changes={})
    plain_first = _snap(jobs_db, tenant, account, "D", until - timedelta(hours=2))
    async with tenant_uow(tenant) as uow:
        rows = await uow.listing_snapshots.changed_since(account, after, until, price_of=_price)
    ids = [r.snapshot_id for r in rows]
    assert ids == [plain_first, daily, changed]
    assert first not in ids and on_edge not in ids
    by_id = {r.snapshot_id: r for r in rows}
    assert by_id[plain_first].previous is None
    prev = by_id[changed].previous
    assert prev is not None and prev.snapshot_id == first
    assert prev.field_digests is None  # a NULL column stays unknown
    assert by_id[changed].new.field_digests == digests
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        got = await uow.listing_snapshots.changed_since(account, after, until, price_of=_price)
        assert got == []


async def test_changed_since_uses_the_account_created_index(jobs_db: JobWorld) -> None:
    """Design 6.4: the event window reads `ix_listing_snapshots_account_created` (0047). The
    repository's own statement (`changed_since_statement`, the LATERAL pair query, tenant
    scoped) is compiled for psycopg and EXPLAINed with seq scans off."""
    from sqlalchemy.dialects.postgresql import psycopg as pg_psycopg

    tenant, account = _account(jobs_db)
    _, other = _account(jobs_db, "bharat")
    async with tenant_uow(tenant) as uow:
        stmt = uow.listing_snapshots.changed_since_statement(
            account, NOW - timedelta(hours=26), NOW
        )
    compiled = stmt.compile(dialect=pg_psycopg.dialect())  # type: ignore[no-untyped-call]
    jobs_db.conn.execute("SET enable_seqscan = off")
    try:
        plan = jobs_db.conn.execute(f"EXPLAIN {compiled}", dict(compiled.params)).fetchall()
    finally:
        jobs_db.conn.execute("SET enable_seqscan = on")
    text = "\n".join(str(r[0]) for r in plan)
    assert "ix_listing_snapshots_account_created" in text
    assert other  # the second account exists


async def test_latest_suppressed_and_baselines(jobs_db: JobWorld) -> None:
    tenant, account = _account(jobs_db)
    now_sup = _snap(jobs_db, tenant, account, "S", NOW, suppressed=True)
    _snap(jobs_db, tenant, account, "T", NOW - timedelta(days=1), suppressed=True)
    later = _snap(jobs_db, tenant, account, "T", NOW)  # suppressed earlier, not now
    async with tenant_uow(tenant) as uow:
        snaps = uow.listing_snapshots
        rows = await snaps.latest_suppressed(account, price_of=_price)
        assert [r.snapshot_id for r in rows] == [now_sup]
        assert rows[0].previous is None
        assert await snaps.monitored_count(account, 30) == 2
        latest = await snaps.latest_sides(account, ["S", "T"], price_of=_price)
        assert latest["T"].snapshot_id == later
        base = await snaps.drift_baselines(
            account, {"T": NOW - timedelta(hours=1), "S": None}, price_of=_price, landing_s=172_800
        )
        assert base["T"].snapshot_id == later and base["S"].snapshot_id == now_sup


async def test_drift_baselines_of_an_adopted_listing_start_at_the_adopted_read(
    jobs_db: JobWorld,
) -> None:
    """Bring into Kuinn: an import-rooted listing of the SKU floors the baseline at its
    `first_published_at`; a Kuinn-created listing of another SKU keeps the oldest row."""
    tenant, account = _account(jobs_db)
    adopted_from = NOW - timedelta(days=7)
    listing = f.listing(
        jobs_db.conn,
        tenant,
        marketplace_account_id=account,
        marketplace_sku="ADOPTED",
        first_published_at=adopted_from,
        last_published_at=adopted_from,
    )
    f.version(jobs_db.conn, tenant, listing, generated_by_user_id=jobs_db.owner("acme"),
              origin="import")  # fmt: skip
    _snap(jobs_db, tenant, account, "ADOPTED", NOW - timedelta(days=10))  # before adoption
    adopted = _snap(jobs_db, tenant, account, "ADOPTED", adopted_from)
    _snap(jobs_db, tenant, account, "ADOPTED", NOW - timedelta(days=1))
    own, _ = _kuinn(jobs_db, tenant, account)
    oldest = _snap(jobs_db, tenant, account, "OWN", NOW - timedelta(days=10))
    _snap(jobs_db, tenant, account, "OWN", NOW - timedelta(days=1))
    jobs_db.conn.execute(
        "UPDATE listings SET marketplace_sku = 'OWN' WHERE id = %s", (own,)
    )  # a Kuinn-created listing with the same SKU column: no import root, no floor
    async with tenant_uow(tenant) as uow:
        base = await uow.listing_snapshots.drift_baselines(
            account, {"ADOPTED": None, "OWN": None}, price_of=_price, landing_s=600
        )
    assert base["ADOPTED"].snapshot_id == adopted
    assert base["OWN"].snapshot_id == oldest


async def test_monitor_targets_skip_revoked_flipkart_and_suspended(jobs_db: JobWorld) -> None:
    conn = jobs_db.conn
    tenant, account = _account(jobs_db)
    _kuinn(jobs_db, tenant, account)
    flipkart = f.marketplace_account(conn, tenant, marketplace="flipkart")
    other_tenant, snap_only = _account(jobs_db, "bharat")
    _snap(jobs_db, other_tenant, snap_only, "X", NOW)
    gone = add_tenant(conn, "gone")
    revoked = f.marketplace_account(conn, gone)
    _kuinn(jobs_db, gone, revoked)
    _revoke(jobs_db, revoked)
    idle = f.marketplace_account(conn, add_tenant(conn, "idle"))  # nothing published or seen
    stopped = add_tenant(conn, "stopped", status="suspended")
    suspended = f.marketplace_account(conn, stopped)
    _snap(jobs_db, stopped, suspended, "Y", NOW)
    async with platform_scope() as session:
        targets = await monitor_targets(session, ("amazon", "flipkart"))
        assert (tenant, account) in targets and (other_tenant, snap_only) in targets
        assert not {flipkart, revoked, idle, suspended} & {a for _, a in targets}
        assert await monitor_targets(session, ("flipkart",)) == []


# ---- T7 ----


async def test_scanned_snapshot_ids_rows_and_queued_jobs(jobs_db: JobWorld) -> None:
    tenant, account = _account(jobs_db)
    with_row = _snap(jobs_db, tenant, account, "A", NOW)
    queued_only = _snap(jobs_db, tenant, account, "B", NOW)
    untouched = _snap(jobs_db, tenant, account, "C", NOW)
    f.health_scan(jobs_db.conn, tenant, snapshot_id=with_row, reason="monitor")
    insert_job(
        jobs_db.conn,
        tenant,
        kind="health_scan",
        entity_type="health_scan",
        payload_json={"scan_id": str(uuid.uuid4()), "snapshot_id": str(queued_only)},
    )
    async with tenant_uow(tenant) as uow:
        got = await uow.health_scans.scanned_snapshot_ids([with_row, queued_only, untouched])
        assert got == {with_row, queued_only}
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.health_scans.scanned_snapshot_ids([with_row, queued_only]) == set()


async def test_scanned_snapshot_ids_monitor_only_ignores_a_manual_scan(jobs_db: JobWorld) -> None:
    """A manual scan's fresh read can write the drifted row first: the monitor pass asks for its
    own scans only, so it still re-scores that row (a free digest reuse) and can raise a drop."""
    tenant, account = _account(jobs_db)
    manual_row = _snap(jobs_db, tenant, account, "D", NOW)
    manual_job = _snap(jobs_db, tenant, account, "E", NOW)
    monitor_job = _snap(jobs_db, tenant, account, "F", NOW)
    f.health_scan(jobs_db.conn, tenant, snapshot_id=manual_row, reason="manual")
    for snap, reason in ((manual_job, "manual"), (monitor_job, "monitor")):
        insert_job(
            jobs_db.conn,
            tenant,
            kind="health_scan",
            entity_type="health_scan",
            payload_json={
                "scan_id": str(uuid.uuid4()),
                "snapshot_id": str(snap),
                "reason": reason,
            },
        )
    ids = [manual_row, manual_job, monitor_job]
    async with tenant_uow(tenant) as uow:
        assert await uow.health_scans.scanned_snapshot_ids(ids) == set(ids)
        assert await uow.health_scans.scanned_snapshot_ids(ids, reason="monitor") == {monitor_job}


async def test_global_queued_health_scans_counts_every_tenant(jobs_db: JobWorld) -> None:
    """The monitor's platform share reads queued scan jobs of every tenant, as
    `app_platform_ro` (whole-table read of `job_runs`)."""
    from app.repositories.budget import global_queued_health_scans

    for slug in ("acme", "bharat"):
        insert_job(
            jobs_db.conn,
            jobs_db.tenant(slug),
            kind="health_scan",
            entity_type="health_scan",
            payload_json={"scan_id": str(uuid.uuid4()), "snapshot_id": str(uuid.uuid4())},
        )
    async with platform_scope() as session:
        assert await global_queued_health_scans(session) >= 2


async def test_previous_for_sku_baseline_rules(jobs_db: JobWorld) -> None:
    tenant, account = _account(jobs_db)
    s1 = _snap(jobs_db, tenant, account, "A", NOW - timedelta(days=3))
    s2 = _snap(jobs_db, tenant, account, "A", NOW - timedelta(days=2))
    s3 = _snap(jobs_db, tenant, account, "A", NOW - timedelta(days=1))
    other = _snap(jobs_db, tenant, account, "B", NOW - timedelta(days=1))
    baseline = f.health_scan(
        jobs_db.conn,
        tenant,
        snapshot_id=s1,
        status="succeeded",
        score=Decimal("80"),
        **STORED,
        cost_usd=Decimal(0),  # a reused scan is a valid baseline
        created_at=NOW - timedelta(days=3),
    )
    f.health_scan(
        jobs_db.conn, tenant, snapshot_id=s2, status="failed", created_at=NOW - timedelta(days=2)
    )
    f.health_scan(
        jobs_db.conn,
        tenant,
        snapshot_id=other,
        status="succeeded",
        score=Decimal("10"),
        **STORED,
        created_at=NOW - timedelta(hours=30),
    )
    dropping = f.health_scan(
        jobs_db.conn,
        tenant,
        snapshot_id=s3,
        reason="monitor",
        status="succeeded",
        score=Decimal("60"),
        **STORED,
        created_at=NOW - timedelta(days=1),
    )
    async with tenant_uow(tenant) as uow:
        found = await uow.health_scans.previous_for_sku(account, "A", dropping)
        assert found is not None and found.id == baseline
        rows = await uow.health_scans.monitor_scans_since(account, seller_sku="A")
        assert [(r.scan.id, r.baseline) for r in rows] == [(dropping, Decimal("80.00"))]
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.health_scans.previous_for_sku(account, "A", dropping) is None


async def test_a_manual_fresh_read_row_keeps_the_older_baseline(jobs_db: JobWorld) -> None:
    """A manual scan's fresh read wrote the drifted row Y and scored it (78), and a status sync
    stored the same content again as Y2; the monitor's rescan of Y2 must compare with the older
    content X (92), never with the manual scan of the same content, so the drop still opens. A thin scan
    (`insufficient_data`) and a scan with no score are never the baseline either."""
    tenant, account = _account(jobs_db)
    x = _snap(jobs_db, tenant, account, "A", NOW - timedelta(days=3))
    thin = _snap(jobs_db, tenant, account, "A", NOW - timedelta(days=2, hours=12))
    y = _snap(jobs_db, tenant, account, "A", NOW - timedelta(days=2), content_digest=b"y" * 32)
    # a later status sync stored the same content again as its own row
    y2 = _snap(
        jobs_db, tenant, account, "A", NOW - timedelta(days=1, hours=12), content_digest=b"y" * 32
    )
    older = f.health_scan(
        jobs_db.conn,
        tenant,
        snapshot_id=x,
        status="succeeded",
        score=Decimal("92"),
        **STORED,
        created_at=NOW - timedelta(days=3),
    )
    for score in (Decimal("99"), None):
        f.health_scan(
            jobs_db.conn,
            tenant,
            snapshot_id=thin,
            status="succeeded",
            score=score,
            **{**STORED, "band": "insufficient_data"},
            created_at=NOW - timedelta(days=2, hours=12),
        )
    f.health_scan(
        jobs_db.conn,
        tenant,
        snapshot_id=y,
        reason="manual",
        status="succeeded",
        score=Decimal("78"),
        **STORED,
        created_at=NOW - timedelta(days=2),
    )
    monitor = f.health_scan(
        jobs_db.conn,
        tenant,
        snapshot_id=y2,
        reason="monitor",
        status="succeeded",
        score=Decimal("78"),
        **STORED,
        cost_usd=Decimal(0),
        created_at=NOW - timedelta(days=1),
    )
    async with tenant_uow(tenant) as uow:
        found = await uow.health_scans.previous_for_sku(account, "A", monitor)
        assert found is not None and found.id == older
        rows = await uow.health_scans.monitor_scans_since(account, seller_sku="A")
        assert [(r.scan.id, r.baseline) for r in rows] == [(monitor, Decimal("92.00"))]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ({}, {"checks_version": 4}),
        ({}, {"engine_version": "stub-2"}),
        ({}, {"category_pack_version": 1}),  # the engine pin that brings the first packs
        ({"category_pack_version": 1}, {"category_pack_version": 2}),  # a pack takes effect later
        ({"category_pack_version": 1}, {}),
    ],
)
async def test_a_baseline_on_another_rubric_is_never_used(
    jobs_db: JobWorld, old: dict[str, Any], new: dict[str, Any]
) -> None:
    """A pin move (another `checks_version`, `engine_version` or category pack version): the old
    score is no baseline, so the first scan on the new rubric opens nothing (no drop storm)."""
    tenant, account = _account(jobs_db)
    s1 = _snap(jobs_db, tenant, account, "A", NOW - timedelta(days=2))
    s2 = _snap(jobs_db, tenant, account, "A", NOW - timedelta(days=1))
    f.health_scan(
        jobs_db.conn,
        tenant,
        snapshot_id=s1,
        status="succeeded",
        score=Decimal("90"),
        **{**STORED, **old},
        created_at=NOW - timedelta(days=2),
    )
    new_rubric = f.health_scan(
        jobs_db.conn,
        tenant,
        snapshot_id=s2,
        reason="monitor",
        status="succeeded",
        score=Decimal("60"),
        **{**STORED, **new},
        created_at=NOW - timedelta(days=1),
    )
    async with tenant_uow(tenant) as uow:
        assert await uow.health_scans.previous_for_sku(account, "A", new_rubric) is None
        rows = await uow.health_scans.monitor_scans_since(account, seller_sku="A")
        assert [(r.scan.id, r.baseline) for r in rows] == [(new_rubric, None)]


# ---- T9 ----


async def test_open_for_source_and_seen_at(jobs_db: JobWorld) -> None:
    tenant, account = _account(jobs_db)
    listing, sku = _kuinn(jobs_db, tenant, account)
    key = f"monitor|listing|LISTING_SUPPRESSED|sku:{sku}"
    closed = f.listing_issue(
        jobs_db.conn,
        tenant,
        listing,
        source="monitor",
        field_path="listing",
        error_code="LISTING_SUPPRESSED",
        error_class="compliance_error",
        dedupe_key=key,
        status="resolved",
        resolution="marketplace_cleared",
        resolved_at=NOW,
        first_seen_at=NOW - timedelta(days=3),
        last_seen_at=NOW - timedelta(days=2),
    )
    assert closed
    f.listing_issue(jobs_db.conn, tenant, listing)  # a rules_engine row: another source
    async with tenant_uow(tenant) as uow:
        assert await uow.listing_issues.open_for_source([listing], "monitor") == []
        assert await uow.listing_issues.seen_at(listing, [key]) == {key: NOW - timedelta(days=2)}
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.listing_issues.seen_at(listing, [key]) == {}


# ---- tenant isolation: the same SKU strings and times in a second tenant ----


async def test_stock_side_and_the_text_of_an_open_alert(jobs_db: JobWorld) -> None:
    """V2 week 2 T43 as app_rw: the newest side carries the stored stock, and a new reason moves
    the text of the open alert alone. A closed alert and another tenant's stay as they are."""
    from app.adapters.registry import snapshot_stock

    tenant, account = _account(jobs_db)
    listing, sku = _kuinn(jobs_db, tenant, account)
    stock = [{"offerType": "STOCK", "quantity": 0}]
    _snap(jobs_db, tenant, account, sku, NOW, offers=Jsonb(stock))
    key = f"monitor|listing|LISTING_SUPPRESSED|sku:{sku}"
    alert = _suppressed_issue(jobs_db, tenant, listing, key)

    def row() -> Any:
        return jobs_db.conn.execute(
            "SELECT message, occurrences, last_seen_at FROM listing_issues WHERE id = %s", (alert,)
        ).fetchone()

    before = row()
    async with tenant_uow(tenant) as uow:
        sides = await uow.listing_snapshots.latest_sides(
            account, [sku], price_of=_price, stock_of=lambda o: snapshot_stock("amazon", o)
        )
        assert sides[sku].stock == 0
        plain = await uow.listing_snapshots.latest_sides(account, [sku], price_of=_price)
        assert plain[sku].stock is None
        assert await uow.listing_issues.set_open_message(alert, "Out of stock.") is True
    assert row() == ("Out of stock.", *before[1:])
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.listing_issues.set_open_message(alert, "Not yours.") is False
    async with tenant_uow(tenant) as uow:
        assert await uow.listing_issues.close_open(alert, "marketplace_cleared") is True
        assert await uow.listing_issues.set_open_message(alert, "Too late.") is False
    assert row()[0] == "Out of stock."


def _scan(
    jw: JobWorld, tenant: uuid.UUID, snapshot: uuid.UUID, score: str, at: datetime, **columns: Any
) -> uuid.UUID:
    return f.health_scan(
        jw.conn,
        tenant,
        snapshot_id=snapshot,
        status="succeeded",
        score=Decimal(score),
        **STORED,
        created_at=at,
        **columns,
    )


def _suppressed_issue(jw: JobWorld, tenant: uuid.UUID, listing: uuid.UUID, key: str) -> uuid.UUID:
    return f.listing_issue(
        jw.conn,
        tenant,
        listing,
        source="monitor",
        field_path="listing",
        error_code="LISTING_SUPPRESSED",
        error_class="compliance_error",
        dedupe_key=key,
        first_seen_at=NOW - timedelta(days=1),
        last_seen_at=NOW - timedelta(hours=1),
    )


async def test_tenant_a_reads_never_take_tenant_b_rows(jobs_db: JobWorld) -> None:
    """Tenant B mirrors tenant A's shape (an account, a published Kuinn listing, the same SKU
    strings, snapshots and scans at interleaved times). Every read of A takes only A's rows,
    and A asking for B's ids gets nothing. The `previous` and `baseline` subqueries also match on
    the account, which its composite FK ties to one tenant, so this pins their result, not the
    manual tenant pin alone."""
    conn = jobs_db.conn
    tenant, account = _account(jobs_db)
    listing, sku = _kuinn(jobs_db, tenant, account)
    b_tenant, b_account = _account(jobs_db, "bharat")
    b_listing, _ = _kuinn(jobs_db, b_tenant, b_account)
    conn.execute("UPDATE listing_items SET seller_sku = %s WHERE listing_id = %s", (sku, b_listing))
    after, until = NOW - timedelta(hours=26), NOW

    # changed_since: B's row of the same SKU sits between A's first and changed rows
    a_first = _snap(jobs_db, tenant, account, sku, after - timedelta(days=2))
    b_between = _snap(jobs_db, b_tenant, b_account, sku, after - timedelta(days=1))
    changed = _snap(jobs_db, tenant, account, sku, until, changes={"content_paths": ["title"]})
    _snap(jobs_db, b_tenant, b_account, sku, until, changes={"content_paths": ["title"]})

    # latest_suppressed: B's newest row of "S" is suppressed, A's is not
    _snap(jobs_db, tenant, account, "S", NOW - timedelta(days=1))
    _snap(jobs_db, b_tenant, b_account, "S", NOW, suppressed=True)

    # monitor_scans_since: A 80 -> 60; B's same-SKU scan (99) lands between them
    a_base_snap = _snap(jobs_db, tenant, account, "M", NOW - timedelta(days=3))
    a_drop_snap = _snap(jobs_db, tenant, account, "M", NOW - timedelta(days=1))
    b_snap = _snap(jobs_db, b_tenant, b_account, "M", NOW - timedelta(days=2))
    _scan(jobs_db, tenant, a_base_snap, "80", NOW - timedelta(days=3))
    _scan(jobs_db, b_tenant, b_snap, "99", NOW - timedelta(days=2), reason="monitor")
    dropping = _scan(jobs_db, tenant, a_drop_snap, "60", NOW - timedelta(days=1), reason="monitor")

    # seen_at / open_for_source: the same key on both tenants' listings
    key = f"monitor|listing|LISTING_SUPPRESSED|sku:{sku}"
    a_issue = _suppressed_issue(jobs_db, tenant, listing, key)
    _suppressed_issue(jobs_db, b_tenant, b_listing, key)

    async with tenant_uow(tenant) as uow:
        snaps = uow.listing_snapshots
        rows = await snaps.changed_since(account, after, until, price_of=_price)
        # every window row comes back now (no prefilter): pin this SKU's
        rows = [r for r in rows if r.seller_sku == sku]
        assert [r.snapshot_id for r in rows] == [changed]
        previous = rows[0].previous
        assert previous is not None and previous.snapshot_id == a_first  # never B's newer row
        assert await snaps.changed_since(b_account, after, until, price_of=_price) == []

        assert await snaps.latest_suppressed(account, price_of=_price) == []
        assert await snaps.latest_suppressed(b_account, price_of=_price) == []

        for account_id in (account, None):
            scans = await uow.health_scans.monitor_scans_since(account_id)
            assert [(r.scan.id, r.baseline) for r in scans] == [(dropping, Decimal("80.00"))]
        assert await uow.health_scans.monitor_scans_since(b_account) == []
        found = await uow.health_scans.previous_for_sku(account, "M", dropping)
        assert found is not None and found.score == Decimal("80.00")

        got = await uow.listing_issues.open_for_source([listing, b_listing], "monitor")
        assert [i.id for i in got] == [a_issue]
        assert await uow.listing_issues.seen_at(listing, [key]) == {key: NOW - timedelta(hours=1)}
        assert await uow.listing_issues.seen_at(b_listing, [key]) == {}

        assert await uow.listing_items.published_skus(account) == {sku: listing}
        assert await uow.listing_items.published_skus(b_account) == {}
    assert b_between  # B's row exists; A's reads above never took it


async def test_by_job_returns_the_scan_a_job_wrote(jobs_db: JobWorld) -> None:
    tenant, account = _account(jobs_db)
    snap = _snap(jobs_db, tenant, account, "J", NOW - timedelta(hours=2))
    job = insert_job(
        jobs_db.conn,
        tenant,
        kind="health_scan",
        entity_type="health_scan",
        payload_json={"scan_id": str(uuid.uuid4()), "snapshot_id": str(snap)},
    )
    no_row = insert_job(  # ended with no scan row
        jobs_db.conn,
        tenant,
        kind="health_scan",
        entity_type="health_scan",
        payload_json={"scan_id": str(uuid.uuid4()), "snapshot_id": str(snap)},
    )
    scan = _scan(jobs_db, tenant, snap, "70", NOW - timedelta(hours=1), job_run_id=job)
    async with tenant_uow(tenant) as uow:
        found = await uow.health_scans.by_job(job)
        assert found is not None and found.id == scan
        assert await uow.health_scans.by_job(no_row) is None
        assert await uow.health_scans.by_job(uuid.uuid4()) is None
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.health_scans.by_job(job) is None


async def test_asin_history_and_watermarks_of_one_account(jobs_db: JobWorld) -> None:
    """V2 week 2 T52: brand A never reads brand B's rows of the same SKU, nor its passes."""
    tenant, account = _account(jobs_db)
    b_tenant, b_account = _account(jobs_db, "bharat")
    first, second = NOW - timedelta(days=2), NOW - timedelta(days=1)
    _snap(jobs_db, tenant, account, "S", second, asin=None)
    _snap(jobs_db, tenant, account, "S", first, asin="B0AAAAAAAA")
    _snap(jobs_db, b_tenant, b_account, "S", NOW, asin="B0OTHERS01")
    for owner, of, at in ((tenant, account, first), (b_tenant, b_account, second)):
        insert_job(
            jobs_db.conn,
            owner,
            kind="monitor_pass",
            entity_type="monitor_pass",
            entity_id=of,
            status="succeeded",
            finished_at=at,
            result_json={"watermark": at.isoformat()},
        )
    since = NOW - timedelta(days=30)
    async with tenant_uow(tenant) as uow:
        snaps, jobs = uow.listing_snapshots, uow.job_runs
        assert await snaps.asin_history(account, ["S"]) == {
            "S": [(first, "B0AAAAAAAA"), (second, None)]
        }
        assert await snaps.asin_history(b_account, ["S"]) == {}
        assert await jobs.monitor_watermarks(account, since=since) == [first]
        assert await jobs.monitor_watermarks(account, since=second) == []
        assert await jobs.monitor_watermarks(b_account, since=since) == []


async def test_missing_facts_of_one_account(jobs_db: JobWorld) -> None:
    """V2 week 2 T51: only the rows that carry a note, and never another brand's."""
    tenant, account = _account(jobs_db)
    b_tenant, b_account = _account(jobs_db, "bharat")
    first, second = NOW - timedelta(days=2), NOW - timedelta(days=1)
    note = {"other_images": {"had": 3, "since": first.isoformat(), "confirmed": False}}
    _snap(jobs_db, tenant, account, "S", NOW - timedelta(days=3))
    _snap(jobs_db, tenant, account, "S", first, changes=Jsonb({"missing_facts": note}))
    _snap(jobs_db, tenant, account, "S", second, changes=Jsonb({"content_paths": ["title"]}))
    _snap(jobs_db, b_tenant, b_account, "S", NOW, changes=Jsonb({"missing_facts": {"size": {}}}))
    async with tenant_uow(tenant) as uow:
        snaps = uow.listing_snapshots
        assert await snaps.missing_facts_history(account, ["S"]) == {"S": [(first, note)]}
        assert await snaps.missing_facts_history(b_account, ["S"]) == {}
        since = NOW - timedelta(days=5)
        rows = await snaps.changed_since(account, since, NOW, price_of=_price)
        assert [r.new.missing_facts for r in rows] == [{}, note, {}]
        assert rows[2].previous is not None and rows[2].previous.missing_facts == note
        latest = await snaps.latest_for_skus(account, ["S"], price_of=_price)
        assert latest["S"].missing_facts == {}


async def test_last_on_sale_of_one_brand(jobs_db: JobWorld) -> None:
    """V2 week 2 T48: the newest row after the bound that shows the SKU on sale, never a stopped
    or hidden one, and never another brand's."""
    tenant, account = _account(jobs_db)
    b_tenant, b_account = _account(jobs_db, "bharat")
    both = ["BUYABLE", "DISCOVERABLE"]
    days = [NOW - timedelta(days=n) for n in range(5)]
    _snap(jobs_db, tenant, account, "S", days[4], statuses=both)
    _snap(jobs_db, tenant, account, "S", days[3], statuses=both)
    _snap(jobs_db, tenant, account, "S", days[2], statuses=both, suppressed=True)
    _snap(jobs_db, tenant, account, "S", days[1], statuses=["DISCOVERABLE"])
    _snap(jobs_db, b_tenant, b_account, "S", days[0], statuses=both)
    async with tenant_uow(tenant) as uow:
        ask = uow.listing_snapshots.last_on_sale
        accounts = [account, b_account]
        got = await ask(accounts, ["S", "T"], sold_status="BUYABLE", after=days[4])
        assert got == {(account, "S"): days[3]}
        assert await ask(accounts, ["S"], sold_status="BUYABLE", after=days[3]) == {}
