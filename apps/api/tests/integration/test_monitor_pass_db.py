"""v2-4 PR-2 (V2-W2 design 4, 5, 6.5, 8) as app_rw: the monitoring pass and the score-drop
store hook against real rows. Snapshot rows are seeded as status sync stores them (the pass
makes no Amazon read). Rows are aged at insert time on the admin connection.

- an unchanged daily row: no event, no monitor row, no `health_scan` job, no reservation;
- the release boundary (a NULL-era row, then a train-era row with another content digest):
  no monitor row and no scan;
- a drift on a content path: one advisory `CONTENT_DRIFT` row (inert: the
  listing's status is unchanged) and one `monitor` scan job with no user; never `agent_runs`;
- a fresh row back at the baseline closes the drift (`revalidated_clean`) and raises nothing;
- the store hook's SAVEPOINT: a refused issue write leaves the scan row and the transaction,
  called directly and through both writers (`store_report`, `copy_reused`) in one terminal
  unit of work, which still commits the scan, its results and its issues.
"""

from __future__ import annotations

import dataclasses
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.snapshots import value_digest
from app.core.config import get_settings
from app.repositories.uow import tenant_uow
from app.services.monitoring import score_drop
from app.services.resolution.reassign import category_item
from app.workers.monitor_jobs import monitor_account
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, insert_job, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

# Reset per test (`_now`): the pass windows on the DB clock, so a module-level time goes stale
# in a long suite run and "5 minutes ago" falls outside the next pass's overlap.
NOW = datetime.now(UTC)
H1, H2 = "1" * 64, "2" * 64
MAP = {"title": H1, "bullets[0]": H1, "price": H1, "status": H1}
BLOCKING = {
    "raw_code": "8541",
    "field_hint": "attributes.color",
    "severity": "error",
    "blocking": True,
    "error_code": "MARKETPLACE_REJECTED",
}
SCAN_JOBS = "SELECT count(*) FROM job_runs WHERE tenant_id = %s AND kind = 'health_scan'"
MONITOR_ROWS = "SELECT count(*) FROM listing_issues WHERE tenant_id = %s AND source = 'monitor'"


@pytest.fixture(autouse=True)
def _now() -> None:
    global NOW
    NOW = datetime.now(UTC)


class _Kuinn:
    def __init__(self, jw: JobWorld, slug: str = "acme") -> None:
        self.jw = jw
        self.tenant = jw.tenant(slug)
        self.account = f.marketplace_account(
            jw.conn, self.tenant, connected_by_user_id=jw.owner(slug)
        )
        product = f.product(jw.conn, self.tenant)
        published = NOW - timedelta(days=10)
        self.listing = f.listing(
            jw.conn,
            self.tenant,
            product,
            marketplace_account_id=self.account,
            first_published_at=published,
            last_published_at=published,
        )
        f.listing_item(jw.conn, self.tenant, self.listing, product)
        row = jw.conn.execute("SELECT sku FROM products WHERE id = %s", (product,)).fetchone()
        assert row is not None
        self.sku = str(row[0])

    def snap(self, at: datetime, *, digests: Any = MAP, **columns: Any) -> uuid.UUID:
        values: dict[str, Any] = {
            "seller_sku": self.sku,
            "listing_id": self.listing,
            "statuses": ["BUYABLE"],
            "content_digest": b"ours".ljust(32, b"\0"),
            "normalised_errors": Jsonb([]),
            "created_at": at,
            "fetched_at": at,
            **columns,
        }
        if digests is not None:
            values["field_digests"] = Jsonb(digests)
        return f.listing_snapshot(self.jw.conn, self.tenant, self.account, **values)

    def count(self, query: str) -> int:
        row = self.jw.conn.execute(query, (self.tenant,)).fetchone()
        assert row is not None
        return int(row[0])

    async def run(self) -> dict[str, Any]:
        async with tenant_uow(self.tenant) as uow:
            return await monitor_account(
                uow,
                account_id=self.account,
                marketplace="amazon",
                job_id=uuid.uuid4(),
                settings=get_settings(),
            )


async def test_an_unchanged_listing_makes_no_model_call(jobs_db: JobWorld) -> None:
    k = _Kuinn(jobs_db)
    k.snap(NOW - timedelta(hours=25))
    k.snap(NOW - timedelta(hours=1))
    result = await k.run()
    assert result["events"] == {} and result["rescans_enqueued"] == 0
    assert k.count(SCAN_JOBS) == 0 and k.count(MONITOR_ROWS) == 0
    reserved = jobs_db.conn.execute(
        "SELECT coalesce(sum(cost_reserved_usd), 0) FROM job_runs WHERE tenant_id = %s",
        (k.tenant,),
    ).fetchone()
    assert reserved is not None and reserved[0] == 0


async def test_release_boundary_gives_no_monitor_row(jobs_db: JobWorld) -> None:
    """Design 8: a NULL-era row, then a train-era row with an existing blocking marketplace
    error and another content digest. No monitor row, no `marketplace_error` (a NULL error list
    is unknown, never "new") and no drift; the only event is the timeline-only
    `content_changed` (not compared field by field), which is never re-scored."""
    k = _Kuinn(jobs_db)
    k.snap(NOW - timedelta(hours=25), digests=None, normalised_errors=None)
    k.snap(
        NOW - timedelta(hours=1),
        content_digest=b"new".ljust(32, b"\0"),
        normalised_errors=Jsonb([BLOCKING]),
    )
    result = await k.run()
    assert result["events"] == {"content_changed": 1}
    assert k.count(SCAN_JOBS) == 0 and k.count(MONITOR_ROWS) == 0


async def test_a_drift_opens_one_inert_row_and_one_monitor_scan(jobs_db: JobWorld) -> None:
    k = _Kuinn(jobs_db)
    status = jobs_db.conn.execute(
        "SELECT status FROM listings WHERE id = %s", (k.listing,)
    ).fetchone()
    k.snap(NOW - timedelta(hours=25))
    drifted = k.snap(
        NOW - timedelta(hours=1),
        digests={**MAP, "title": H2},
        content_digest=b"theirs".ljust(32, b"\0"),
    )
    result = await k.run()
    assert result["events"] == {"content_drift": 1}
    assert result["inbox_opened"] == 1 and result["rescans_enqueued"] == 1
    row = jobs_db.conn.execute(
        "SELECT error_code, severity, auto_fixable, status FROM listing_issues "
        "WHERE tenant_id = %s AND source = 'monitor'",
        (k.tenant,),
    ).fetchone()
    assert row is not None and tuple(row) == ("CONTENT_DRIFT", "warning", False, "open")
    job = jobs_db.conn.execute(
        "SELECT payload_json, created_by FROM job_runs WHERE tenant_id = %s "
        "AND kind = 'health_scan'",
        (k.tenant,),
    ).fetchone()
    assert job is not None
    assert job[0]["reason"] == "monitor" and job[0]["snapshot_id"] == str(drifted)
    assert job[1] is None
    # inert: the listing's status did not move, and no agent run was written
    after = jobs_db.conn.execute(
        "SELECT status FROM listings WHERE id = %s", (k.listing,)
    ).fetchone()
    assert after == status
    runs = jobs_db.conn.execute(
        "SELECT count(*) FROM agent_runs WHERE tenant_id = %s", (k.tenant,)
    ).fetchone()
    assert runs is not None and runs[0] == 0
    # a second pass over the same window repeats nothing new
    again = await k.run()
    assert again["rescans_enqueued"] == 0 and k.count(SCAN_JOBS) == 1


async def test_a_watched_read_starts_no_paid_scan(jobs_db: JobWorld) -> None:
    """V2 week 2, T40, the money guard: the same change on a row a watched read stored opens the
    alert, and queues no scan and reserves nothing."""
    k = _Kuinn(jobs_db)
    k.snap(NOW - timedelta(hours=25))
    k.snap(
        NOW - timedelta(hours=1),
        origin="monitor",
        digests={**MAP, "title": H2},
        content_digest=b"theirs".ljust(32, b"\0"),
    )
    result = await k.run()
    assert result["events"] == {"content_drift": 1} and result["inbox_opened"] == 1
    assert result["rescans_enqueued"] == 0 and result["pending_rescans"] == []
    assert k.count(SCAN_JOBS) == 0
    reserved = "SELECT count(*) FROM job_runs WHERE tenant_id = %s AND cost_reserved_usd > 0"
    assert k.count(reserved) == 0


async def test_the_watermark_and_pending_round_trip_through_the_job_result(
    jobs_db: JobWorld,
) -> None:
    """The pass result is the next pass's input: its `watermark` (stored on the succeeded
    `monitor_pass` job) starts the next window `MONITOR_WINDOW_OVERLAP_S` earlier, an overlap
    row is not raised again, and its `pending_rescans` are offered again."""
    from app.services.monitoring.events import MONITOR_WINDOW_OVERLAP_S

    k = _Kuinn(jobs_db)
    k.snap(NOW - timedelta(hours=25))
    k.snap(
        NOW - timedelta(minutes=5),  # inside the next pass's overlap
        digests={**MAP, "title": H2},
        content_digest=b"theirs".ljust(32, b"\0"),
    )
    first = await k.run()
    assert first["inbox_opened"] == 1 and first["rescans_enqueued"] == 1
    assert first["pending_rescans"] == []

    def store(result: dict[str, Any], finished: datetime) -> None:
        insert_job(
            jobs_db.conn,
            k.tenant,
            kind="monitor_pass",
            entity_type="monitor_pass",
            entity_id=k.account,
            status="succeeded",
            finished_at=finished,
            result_json=result,
        )

    store(first, NOW)
    second = await k.run()
    watermark = datetime.fromisoformat(first["watermark"])
    overlap = timedelta(seconds=MONITOR_WINDOW_OVERLAP_S)
    assert datetime.fromisoformat(second["window_from"]) == watermark - overlap
    assert second["events"] == {"content_drift": 1}  # the overlap row is read again
    assert second["inbox_opened"] == 0  # but not raised again
    assert k.count(MONITOR_ROWS) == 1

    # a pick the previous pass could not enqueue is offered again, on the newest snapshot (another
    # tenant's account: a tenant holds one Amazon account)
    other = _Kuinn(jobs_db, "bharat")
    newest = other.snap(NOW - timedelta(hours=2))
    insert_job(
        jobs_db.conn,
        other.tenant,
        kind="monitor_pass",
        entity_type="monitor_pass",
        entity_id=other.account,
        status="succeeded",
        finished_at=NOW - timedelta(hours=1),
        result_json={
            "watermark": (NOW - timedelta(hours=1)).isoformat(),
            "pending_rescans": [
                {
                    "seller_sku": other.sku,
                    "snapshot_id": str(uuid.uuid4()),
                    "severity": "high",
                    "kuinn": True,
                }
            ],
        },
    )
    later = await other.run()
    assert later["rescans_enqueued"] == 1 and later["pending_rescans"] == []
    job = jobs_db.conn.execute(
        "SELECT payload_json FROM job_runs WHERE tenant_id = %s AND kind = 'health_scan' "
        "AND payload_json ->> 'snapshot_id' = %s",
        (other.tenant, str(newest)),
    ).fetchone()
    assert job is not None and job[0]["reason"] == "monitor"


async def test_content_back_at_the_baseline_closes_the_drift(jobs_db: JobWorld) -> None:
    k = _Kuinn(jobs_db)
    k.snap(NOW - timedelta(days=3))  # the baseline (no publish job: the oldest row)
    k.snap(  # the drift, before this first pass's 26 h window
        NOW - timedelta(hours=27),
        digests={**MAP, "title": H2},
        content_digest=b"theirs".ljust(32, b"\0"),
    )
    drift = f.listing_issue(
        jobs_db.conn,
        k.tenant,
        k.listing,
        source="monitor",
        field_path="content.title",
        error_code="CONTENT_DRIFT",
        error_class="content_error",
        severity="warning",
        dedupe_key=f"monitor|content.title|CONTENT_DRIFT|sku:{k.sku}",
        first_seen_at=NOW - timedelta(hours=24),
        last_seen_at=NOW - timedelta(hours=24),
    )
    k.snap(NOW - timedelta(hours=1))  # back at our content, after the alert's last raise
    result = await k.run()
    assert result["events"] == {"content_changed": 1}
    assert result["inbox_closed"] == 1 and result["inbox_opened"] == 0
    row = jobs_db.conn.execute(
        "SELECT status, resolution FROM listing_issues WHERE id = %s", (drift,)
    ).fetchone()
    assert row is not None and tuple(row) == ("resolved", "revalidated_clean")


async def test_a_stale_row_never_closes_a_suppressed_alert(jobs_db: JobWorld) -> None:
    k = _Kuinn(jobs_db)
    k.snap(NOW - timedelta(hours=3))  # not suppressed, but before the alert's last raise
    alert = f.listing_issue(
        jobs_db.conn,
        k.tenant,
        k.listing,
        source="monitor",
        field_path="listing",
        error_code="LISTING_SUPPRESSED",
        error_class="compliance_error",
        dedupe_key=f"monitor|listing|LISTING_SUPPRESSED|sku:{k.sku}",
        first_seen_at=NOW - timedelta(hours=2),
        last_seen_at=NOW - timedelta(hours=2),
    )
    result = await k.run()
    assert result["inbox_closed"] == 0
    row = jobs_db.conn.execute(
        "SELECT status FROM listing_issues WHERE id = %s", (alert,)
    ).fetchone()
    assert row is not None and row[0] == "open"


async def test_the_store_hook_savepoint_keeps_the_scan(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Design 6.5: a refused issue write inside the hook is logged and skipped; the scan row
    stays and the terminal transaction goes on."""
    k = _Kuinn(jobs_db)
    # the earlier, better content: a baseline is a scan of other content (another digest)
    base = k.snap(NOW - timedelta(days=2), content_digest=b"before".ljust(32, b"\0"))
    dropped = k.snap(NOW - timedelta(hours=1))
    stored = {
        "status": "succeeded",
        "report": Jsonb({"band": "healthy"}),
        "engine_version": "stub-1",
        "checks_version": 3,
        "band": "healthy",
        "coverage": Decimal("0.9"),
        "confidence": "high",
    }
    f.health_scan(
        jobs_db.conn,
        k.tenant,
        snapshot_id=base,
        score=Decimal("80"),
        created_at=NOW - timedelta(days=2),
        **stored,
    )
    scan = f.health_scan(
        jobs_db.conn,
        k.tenant,
        snapshot_id=dropped,
        reason="monitor",
        score=Decimal("60"),
        created_at=NOW - timedelta(minutes=30),
        **stored,
    )
    real = score_drop.plan_score_drop

    def broken(**kw: Any) -> Any:
        row = real(**kw)
        assert row is not None
        return dataclasses.replace(row, severity="not-a-severity")  # the CHECK refuses it

    monkeypatch.setattr(score_drop, "plan_score_drop", broken)
    async with tenant_uow(k.tenant) as uow:
        await score_drop.on_scan_stored(uow, scan)
        assert await uow.health_scans.get(scan) is not None  # the transaction is usable
    assert k.count(MONITOR_ROWS) == 0
    monkeypatch.setattr(score_drop, "plan_score_drop", real)
    async with tenant_uow(k.tenant) as uow:
        await score_drop.on_scan_stored(uow, scan)
    assert k.count(MONITOR_ROWS) == 1


def _fixture_report() -> Any:
    import json
    from pathlib import Path

    from mkos_schemas.health import HealthReport

    fixtures = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"
    raw = json.loads((fixtures / "HealthReport.json").read_text(encoding="utf-8"))
    return HealthReport.model_validate(raw)


@pytest.mark.parametrize("writer", ["store_report", "copy_reused"])
async def test_both_writers_commit_the_scan_when_the_hook_write_is_refused(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, writer: str
) -> None:
    """Design 6.5 and 8: one DB case per writer. The hook's issue write is refused by a CHECK
    inside the writer's terminal unit of work; the new scan row, its results and its issues
    are committed, and the skip is logged `monitor.score_drop_failed`."""
    from app.services.listing_health import store
    from app.services.listing_health.findings import FindingSet
    from structlog.testing import capture_logs

    report = _fixture_report()  # Content Quality 72.5, health-1.0, checks 1
    k = _Kuinn(jobs_db)
    # the earlier, better content: a baseline is a scan of other content (another digest)
    base = k.snap(NOW - timedelta(days=2), content_digest=b"before".ljust(32, b"\0"))
    fresh = k.snap(NOW - timedelta(hours=1))
    from app.services.listing_health import report_fields as rf

    baseline = f.health_scan(  # same rubric, 17.5 points above: the new scan drops
        jobs_db.conn,
        k.tenant,
        snapshot_id=base,
        status="succeeded",
        score=Decimal("90"),
        report=Jsonb(rf.stored_report(report)),
        engine_version=report.engine_version,
        checks_version=report.checks_version,
        band="healthy",
        coverage=Decimal("0.9"),
        confidence="high",
        input_digest=b"\x01" * 32,
        created_at=NOW - timedelta(days=2),
    )
    job = insert_job(
        jobs_db.conn,
        k.tenant,
        kind="health_scan",
        entity_type="health_scan",
        payload_json={"scan_id": str(uuid.uuid4()), "snapshot_id": str(fresh)},
    )
    target = store.ScanTarget(scan_id=uuid.uuid4(), job_id=job, reason="monitor", snapshot_id=fresh)
    real = score_drop.plan_score_drop

    def broken(**kw: Any) -> Any:
        row = real(**kw)
        assert row is not None
        return dataclasses.replace(row, severity="not-a-severity")  # the CHECK refuses it

    monkeypatch.setattr(score_drop, "plan_score_drop", broken)
    with capture_logs() as logs:
        async with tenant_uow(k.tenant) as uow:  # the terminal unit of work
            if writer == "store_report":
                written = await store.store_report(
                    uow,
                    target,
                    report,
                    digest=b"\x00" * 32,
                    cost_usd=Decimal("0"),
                    found=FindingSet(findings=()),
                    mirror=None,
                    on_stored=score_drop.on_scan_stored,
                )
            else:
                source = await uow.health_scans.get(baseline)
                assert source is not None
                written = await store.copy_reused(
                    uow,
                    target,
                    source,
                    found=FindingSet(findings=()),
                    mirror=None,
                    on_stored=score_drop.on_scan_stored,
                )
    assert written is True
    assert any(e.get("event") == "monitor.score_drop_failed" for e in logs)
    scans = jobs_db.conn.execute(
        "SELECT count(*) FROM health_scans WHERE id = %s", (target.scan_id,)
    ).fetchone()
    results = jobs_db.conn.execute(
        "SELECT count(*) FROM health_check_results WHERE scan_id = %s", (target.scan_id,)
    ).fetchone()
    issues = jobs_db.conn.execute(
        "SELECT count(*) FROM health_issues WHERE scan_id = %s", (target.scan_id,)
    ).fetchone()
    assert scans is not None and scans[0] == 1
    assert results is not None and results[0] > 0
    assert issues is not None and issues[0] == len(report.issues)
    assert k.count(MONITOR_ROWS) == 0


# ---- V2 week 2, T42: what Amazon stopped, from the stored issues ----


def _acted(*actions: str) -> Jsonb:
    return Jsonb(
        [
            {
                "code": "18027",
                "severity": "ERROR",
                "enforcement_actions": list(actions),
                "exemption": None,
                "message": "Reason text",
            }
        ]
    )


def _monitor_rows(jw: JobWorld, listing: uuid.UUID) -> list[tuple[Any, ...]]:
    return jw.conn.execute(
        "SELECT error_code, field_path, severity, retry_class, status, message "
        "FROM listing_issues WHERE listing_id = %s AND source = 'monitor' ORDER BY error_code",
        (listing,),
    ).fetchall()


async def test_a_stopped_and_a_rejected_listing_open_their_own_rows(jobs_db: JobWorld) -> None:
    k = _Kuinn(jobs_db)
    k.snap(NOW - timedelta(hours=25))
    k.snap(
        NOW - timedelta(hours=1),
        statuses=[],
        suppressed=True,
        suppressed_signal="listing_suppressed",
        issues=_acted("LISTING_SUPPRESSED", "ATTRIBUTE_SUPPRESSED"),
    )
    result = await k.run()
    assert result["events"] == {"buyable_lost": 1, "enforced": 2}
    assert result["rescans_enqueued"] == 0
    stopped, value = _monitor_rows(jobs_db, k.listing)
    assert stopped[:5] == ("LISTING_NOT_BUYABLE", "listing", "warning", "ai_correct", "open")
    assert "stopped buyers" in stopped[5] and stopped[5].endswith("Amazon says: Reason text")
    assert value[:5] == ("VALUE_NOT_ALLOWED", "attributes", "warning", "ai_correct", "open")


async def test_old_rows_with_an_action_give_no_alert(jobs_db: JobWorld) -> None:
    """The row before the window already carried the actions, so the newer row says nothing new."""
    k = _Kuinn(jobs_db)
    issues = _acted("CATALOG_ITEM_REMOVED", "ATTRIBUTE_SUPPRESSED")
    k.snap(NOW - timedelta(hours=72), issues=issues)
    k.snap(NOW - timedelta(hours=1), issues=issues)
    assert (await k.run())["events"] == {}
    assert _monitor_rows(jobs_db, k.listing) == []


# ---- V2 week 2, T52: another product number (ASIN) ----


async def test_a_changed_asin_opens_one_row_and_closes_when_the_old_one_is_back(
    jobs_db: JobWorld,
) -> None:
    """The way back is read from the stored rows: the other brand's rows of the same SKU, with
    another number, never count."""
    k, other = _Kuinn(jobs_db), _Kuinn(jobs_db, "bharat")
    other.sku = k.sku
    for hours in (50, 26, 2):
        other.snap(NOW - timedelta(hours=hours), asin="B0OTHERS01")
    k.snap(NOW - timedelta(hours=49), asin="B0AAAAAAAA")
    k.snap(NOW - timedelta(hours=2), asin="B0BBBBBBBB")
    result = await k.run()
    assert result["events"] == {"asin_changed": 1}
    assert result["inbox_opened"] == 1 and result["rescans_enqueued"] == 0
    assert k.count(SCAN_JOBS) == 0 and other.count(MONITOR_ROWS) == 0
    row = jobs_db.conn.execute(
        "SELECT error_code, field_path, dedupe_key, severity, status FROM listing_issues "
        "WHERE tenant_id = %s AND source = 'monitor'",
        (k.tenant,),
    ).fetchone()
    key = f"monitor|asin|CONTENT_DRIFT|sku:{k.sku}"
    assert row is not None
    assert tuple(row) == ("CONTENT_DRIFT", "asin", key, "warning", "open")

    insert_job(
        jobs_db.conn,
        k.tenant,
        kind="monitor_pass",
        entity_type="monitor_pass",
        entity_id=k.account,
        status="succeeded",
        finished_at=datetime.now(UTC),
        result_json=result,
    )

    # the next unchanged read keeps it, whatever the content baseline says
    k.snap(datetime.now(UTC) + timedelta(seconds=1), asin="B0BBBBBBBB")
    result = await k.run()
    assert result["inbox_closed"] == 0 and k.count(MONITOR_ROWS) == 1
    k.snap(datetime.now(UTC) + timedelta(seconds=2), asin="B0AAAAAAAA")
    result = await k.run()
    assert result["inbox_closed"] == 1 and result["inbox_opened"] == 0
    row = jobs_db.conn.execute(
        "SELECT status, resolution FROM listing_issues WHERE dedupe_key = %s", (key,)
    ).fetchone()
    assert row is not None and tuple(row) == ("resolved", "revalidated_clean")
    assert k.count(SCAN_JOBS) == 0


# ---- V2 week 2, T51: a fact of the listing is no longer on Amazon ----


async def test_a_lost_photo_opens_one_row_and_closes_at_the_count_from_before(
    jobs_db: JobWorld,
) -> None:
    def photos(count: int) -> dict[str, str]:
        return {f"attributes.other_product_image_locator_{i}": H1 for i in range(1, count + 1)}

    def noted(since: datetime, *, confirmed: bool) -> Jsonb:
        note = {"had": 3, "since": since.isoformat(), "confirmed": confirmed}
        return Jsonb({"missing_facts": {"other_images": note}})

    k = _Kuinn(jobs_db)
    first, second = NOW - timedelta(hours=25), NOW - timedelta(hours=1)
    k.snap(NOW - timedelta(hours=49), digests={**MAP, **photos(3)})
    k.snap(first, digests={**MAP, **photos(2)}, changes=noted(first, confirmed=False))
    k.snap(second, digests={**MAP, **photos(2)}, changes=noted(first, confirmed=True))
    result = await k.run()
    assert result["events"] == {"content_changed": 1, "fact_lost": 1}
    assert result["inbox_opened"] == 1 and result["rescans_enqueued"] == 0
    key = f"monitor|images|CONTENT_DRIFT|sku:{k.sku}"
    status = "SELECT status, resolution FROM listing_issues WHERE dedupe_key = %s"
    row = jobs_db.conn.execute(status, (key,)).fetchone()
    assert row is not None and tuple(row) == ("open", None)
    insert_job(
        jobs_db.conn,
        k.tenant,
        kind="monitor_pass",
        entity_type="monitor_pass",
        entity_id=k.account,
        status="succeeded",
        finished_at=datetime.now(UTC),
        result_json=result,
    )
    for seconds, count, closed in ((1, 2, 0), (2, 3, 1)):
        k.snap(datetime.now(UTC) + timedelta(seconds=seconds), digests={**MAP, **photos(count)})
        result = await k.run()
        assert result["inbox_closed"] == closed and k.count(MONITOR_ROWS) == 1
    row = jobs_db.conn.execute(status, (key,)).fetchone()
    assert row is not None and tuple(row) == ("resolved", "revalidated_clean")
    assert k.count(SCAN_JOBS) == 0


# ---- V2 week 2, T54: one change of the product type is one alert ----


async def test_a_changed_product_type_is_one_open_alert_over_both_sources(
    jobs_db: JobWorld,
) -> None:
    k = _Kuinn(jobs_db)
    ours, theirs = ({**MAP, "product_type": value_digest(t)} for t in ("KURTA", "SHIRT"))
    k.snap(NOW - timedelta(hours=49), digests=ours)
    k.snap(NOW - timedelta(hours=2), digests=theirs, content_digest=b"theirs".ljust(32, b"\0"))
    f.listing_issue(
        jobs_db.conn,
        k.tenant,
        k.listing,
        source="amazon_adapter",
        field_path="facts.category",
        error_code="CATEGORY_MISMATCH",
        error_class="category_mismatch",
        retry_class="user_action",
        message=category_item("type_change", "SHIRT", None).message,
        dedupe_key="amazon_adapter|facts.category|CATEGORY_MISMATCH|1",
    )
    result = await k.run()
    assert result["events"] == {"content_drift": 1} and result["inbox_opened"] == 0
    assert k.count(MONITOR_ROWS) == 0
    # an alert the pass opened before this rule closes on the next fresh read
    f.listing_issue(
        jobs_db.conn,
        k.tenant,
        k.listing,
        source="monitor",
        field_path="attributes",
        error_code="CONTENT_DRIFT",
        error_class="content_error",
        severity="warning",
        dedupe_key=f"monitor|attributes|CONTENT_DRIFT|sku:{k.sku}",
        first_seen_at=NOW - timedelta(hours=1),
        last_seen_at=NOW - timedelta(hours=1),
    )
    k.snap(
        datetime.now(UTC) + timedelta(seconds=1),
        digests=theirs,
        content_digest=b"theirs".ljust(32, b"\0"),
    )
    result = await k.run()
    assert result["inbox_closed"] == 1 and result["inbox_opened"] == 0
    left = jobs_db.conn.execute(
        "SELECT source FROM listing_issues WHERE tenant_id = %s AND status = 'open'", (k.tenant,)
    ).fetchall()
    assert [tuple(r) for r in left] == [("amazon_adapter",)]


# ---- V2 week 2, T53: Amazon's own title ----


async def test_another_title_on_amazon_opens_one_row_and_closes_when_it_is_back(
    jobs_db: JobWorld,
) -> None:
    """The seller's own content never moved. The other brand's rows of the SKU never count."""

    def shown(title: str) -> Any:
        return Jsonb([{"offerType": "SHOWN", "title": title}])

    k, other = _Kuinn(jobs_db), _Kuinn(jobs_db, "bharat")
    other.sku = k.sku
    other.snap(NOW - timedelta(hours=50), offers=shown("Theirs"))
    k.snap(NOW - timedelta(hours=73))  # a row from before the release
    k.snap(NOW - timedelta(hours=49), offers=shown("Mine"))
    k.snap(NOW - timedelta(hours=2), offers=shown("Other title"))
    result = await k.run()
    assert result["events"] == {"amazon_title_changed": 1}
    assert result["inbox_opened"] == 1 and result["rescans_enqueued"] == 0
    row = jobs_db.conn.execute(
        "SELECT field_path, error_class, status, message FROM listing_issues "
        "WHERE tenant_id = %s AND source = 'monitor'",
        (k.tenant,),
    ).fetchone()
    assert row is not None and tuple(row[:3]) == ("amazon_title", "content_error", "open")
    assert "Other title" not in row[3] and other.count(MONITOR_ROWS) == 0
    insert_job(
        jobs_db.conn,
        k.tenant,
        kind="monitor_pass",
        entity_type="monitor_pass",
        entity_id=k.account,
        status="succeeded",
        finished_at=datetime.now(UTC),
        result_json=result,
    )
    k.snap(datetime.now(UTC) + timedelta(seconds=1), offers=shown("Mine"))
    result = await k.run()
    assert result["inbox_closed"] == 1 and result["inbox_opened"] == 0
    assert k.count(SCAN_JOBS) == 0


async def test_another_title_that_follows_a_told_change_opens_no_second_row(
    jobs_db: JobWorld,
) -> None:
    """The product number moved with it, or the seller's own title moved a read before and its
    alert is closed. The own values are read as digests, only of reads that hold any."""

    def shown(title: str) -> Any:
        return Jsonb([{"offerType": "SHOWN", "title": title}])

    held = Jsonb({"item_name": [{"value": "x"}]})
    k = _Kuinn(jobs_db)
    k.snap(NOW - timedelta(hours=49), asin="B0AAAAAAAA", offers=shown("Mine"), attributes=held)
    k.snap(NOW - timedelta(hours=2), asin="B0BBBBBBBB", offers=shown("Other"), attributes=held)
    result = await k.run()
    assert result["events"] == {"amazon_title_changed": 1, "asin_changed": 1}
    assert result["inbox_opened"] == 1 and k.count(MONITOR_ROWS) == 1

    k = _Kuinn(jobs_db, "bharat")
    moved: dict[str, Any] = {
        "digests": {**MAP, "title": H2},
        "content_digest": b"theirs".ljust(32, b"\0"),
        "attributes": held,
    }
    k.snap(NOW - timedelta(hours=49), offers=shown("Mine"), attributes=held)
    k.snap(NOW - timedelta(hours=26), offers=shown("Mine"), **moved)
    f.listing_issue(
        jobs_db.conn,
        k.tenant,
        k.listing,
        source="monitor",
        field_path="content.title",
        error_code="CONTENT_DRIFT",
        error_class="content_error",
        severity="warning",
        status="resolved",
        resolution="revalidated_clean",
        resolved_at=NOW - timedelta(hours=20),
        dedupe_key=f"monitor|content.title|CONTENT_DRIFT|sku:{k.sku}",
        first_seen_at=NOW - timedelta(hours=24),
        last_seen_at=NOW - timedelta(hours=24),
    )
    insert_job(
        jobs_db.conn,
        k.tenant,
        kind="monitor_pass",
        entity_type="monitor_pass",
        entity_id=k.account,
        status="succeeded",
        finished_at=NOW - timedelta(hours=24),
        result_json={"watermark": (NOW - timedelta(hours=24)).isoformat()},
    )
    k.snap(NOW - timedelta(hours=2), offers=shown("Mine by Brand"), **moved)
    result = await k.run()
    assert result["events"] == {"amazon_title_changed": 1} and result["inbox_opened"] == 0
