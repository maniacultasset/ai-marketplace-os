"""P0-3 (M2-02 done-when): a scan of a published Kuinn listing reads the live listing first,
through the real job wrapper, the stub pipeline and the real database, as app_rw.

The snapshot reader is an in-process double whose `read_snapshot` answers an Amazon-shaped body
through the real normaliser (`normalise_item`), so the row written is the one a real read writes.

1. a changed live listing: one new row, origin `scan_refresh`, on the listing; the scan row names
   that row; one `health_scan.snapshot_read` line (`read`, `inserted`, content changed);
2. the same live listing again within the window: no new row; the scan names the stored row and
   copies the first scan at no cost (the job's digest reuse); the line says `skipped`, content unchanged;
3. a read that fails (`unavailable`): no new row, the scan evaluates the stored row;
4. a listing that is not published keeps today's path: no read at all;
5. a fix's verify reason never reads;
6. another tenant's scan job naming this tenant's snapshot reads nothing and writes nothing;
7. an unchanged listing whose newest row is over 24 h old: the scan evaluates the fresh row, so a
   listing the marketplace still suppresses stays critical (C01 and C02 are measured) and its
   Inbox row opens; with the marketplace's own live error row already open, C02 opens no second
   one (a row of the dry run before publishing does not count);
8. a listing the marketplace no longer has (G5): Critical on each scan while it is gone, also when
   the status sync has blocked it and when the stored row is over 24 h old; a failed read says
   nothing; one missing size of a family is only named, and a missing parent changes nothing while a
   size is there, whichever SKU's row is scanned; a fix still finds the scan it starts from.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, MutableMapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.amazon.snapshot import normalise_item
from app.adapters.base import SnapshotResult, snapshot_read
from app.workers.snapshot_reader import set_snapshot_reader_factory
from mkos_schemas.codes import ErrorCode
from structlog.testing import capture_logs

from . import factories as f
from .conftest import LOCAL_HOSTS
from .family_support import family
from .health_support import enqueue_scan, live_snapshot, seed_defs, switch
from .jobs_support import JobWorld, jobs_db
from .review_support import run_job

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

IN = "A21TJRUUN4KGV"


class LiveReads:
    """The scan lane's adapter double: `read_snapshot` only, counting each read."""

    def __init__(self) -> None:
        self.title = "Cotton kurta, navy blue, straight fit"
        self.unavailable = False
        self.gone = False
        self.only: set[str] | None = None  # the SKUs the marketplace still has (None: all)
        self.statuses = ["BUYABLE", "DISCOVERABLE"]
        self.issues: list[dict[str, Any]] = []
        self.reads: list[str] = []

    def body(self, sku: str) -> dict[str, Any]:
        return {
            "sku": sku,
            "summaries": [
                {
                    "marketplaceId": IN,
                    "asin": "B0SCANREF1",
                    "productType": "KURTA",
                    "status": self.statuses,
                }
            ],
            "attributes": {"item_name": [{"value": self.title}]},
            "issues": self.issues,
            "offers": [
                {
                    "marketplaceId": IN,
                    "offerType": "B2C",
                    "price": {"currencyCode": "INR", "amount": "499.00"},
                }
            ],
        }

    async def read_snapshot(
        self, seller_sku: str, *, listing_id: uuid.UUID | None = None
    ) -> SnapshotResult:
        self.reads.append(seller_sku)
        if self.gone or (self.only is not None and seller_sku not in self.only):
            return SnapshotResult("not_found")
        if self.unavailable:
            return SnapshotResult("unavailable", error_code=ErrorCode.RATE_LIMITED)
        snapshot = normalise_item(self.body(seller_sku), marketplace_id=IN, secrets=())
        assert snapshot is not None
        return snapshot_read(snapshot)

    async def aclose(self) -> None:
        return None


@pytest.fixture
def live() -> Iterator[LiveReads]:
    reads = LiveReads()

    async def factory(_tenant: uuid.UUID, _account: uuid.UUID) -> Any:
        return reads

    set_snapshot_reader_factory(factory)
    yield reads
    set_snapshot_reader_factory(None)


def _publish(conn: Any, tenant: uuid.UUID, listing: uuid.UUID) -> None:
    """Place the listing at `published` with what `ck_published` needs (triggers skipped for the
    one set-up statement, as the 0002 CHECK tests do)."""
    version = f.version(conn, tenant, listing)
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute(
            "UPDATE listings SET status = 'published', current_version_id = %s,"
            " published_version_id = %s, first_published_at = now(), last_published_at = now(),"
            " marketplace_state = 'processing' WHERE id = %s",
            [version, version, listing],
        )


def _published_snapshot(jw: JobWorld, **columns: Any) -> tuple[uuid.UUID, uuid.UUID]:
    tenant = jw.tenant("acme")
    category = seed_defs(jw.conn)
    listing, snapshot = live_snapshot(jw.conn, tenant, category=category, **columns)
    _publish(jw.conn, tenant, listing)
    return listing, snapshot


def _rows(jw: JobWorld, listing: uuid.UUID) -> list[tuple[Any, ...]]:
    return jw.conn.execute(
        "SELECT id, origin FROM listing_snapshots WHERE listing_id = %s"
        " ORDER BY fetched_at, created_at",
        [listing],
    ).fetchall()


def _scan(jw: JobWorld, scan_id: uuid.UUID) -> tuple[Any, ...]:
    row = jw.conn.execute(
        "SELECT status, snapshot_id, cost_usd, previous_scan_id FROM health_scans WHERE id = %s",
        [scan_id],
    ).fetchone()
    assert row is not None
    return tuple(row)


async def _scan_once(
    jw: JobWorld, snapshot: uuid.UUID, reason: str = "manual"
) -> tuple[uuid.UUID, list[MutableMapping[str, Any]]]:
    job, scan_id = await enqueue_scan(jw.tenant("acme"), snapshot=snapshot, reason=reason)
    with capture_logs() as logs:
        await run_job(job)
    return scan_id, [e for e in logs if e["event"] == "health_scan.snapshot_read"]


async def test_changed_then_unchanged_live_listing(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, live: LiveReads
) -> None:
    switch(monkeypatch)
    listing, stored = _published_snapshot(jobs_db)
    # 1. the live title differs from the stored row: a new `scan_refresh` row, scanned
    first, lines = await _scan_once(jobs_db, stored)
    rows = _rows(jobs_db, listing)
    assert [origin for _id, origin in rows] == ["status_sync", "scan_refresh"]
    fresh = rows[-1][0]
    status, scanned, _cost, _prev = _scan(jobs_db, first)
    assert (status, scanned) == ("succeeded", fresh)
    (line,) = lines
    assert (line["outcome"], line["write"], line["content_unchanged"]) == (
        "read",
        "inserted",
        False,
    )
    assert (line["requested_snapshot_id"], line["snapshot_id"]) == (str(stored), str(fresh))
    # 2. the same live listing again: nothing new; the stored row's scan is copied at no cost
    second, lines = await _scan_once(jobs_db, fresh)
    assert len(_rows(jobs_db, listing)) == 2
    status, scanned, cost, previous = _scan(jobs_db, second)
    assert (status, scanned, cost, previous) == ("succeeded", fresh, Decimal("0"), first)
    (line,) = lines
    assert (line["write"], line["content_unchanged"]) == ("skipped", True)
    assert len(live.reads) == 2


def _checks(jw: JobWorld, scan_id: uuid.UUID) -> dict[str, tuple[str, str | None]]:
    rows = jw.conn.execute(
        "SELECT check_id, result, status FROM health_check_results WHERE scan_id = %s"
        " AND check_id IN ('C01', 'C02')",
        [scan_id],
    ).fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


def _inbox(jw: JobWorld, listing: uuid.UUID) -> list[tuple[Any, ...]]:
    return jw.conn.execute(
        "SELECT error_code, retry_class, severity, message FROM listing_issues"
        " WHERE listing_id = %s AND source = 'health' AND status = 'open'",
        [listing],
    ).fetchall()


@pytest.mark.parametrize("own_row", [None, "live", "preview"])
async def test_a_day_old_suppressed_listing_stays_critical(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, live: LiveReads, own_row: str | None
) -> None:
    switch(monkeypatch)
    live.statuses = []
    live.issues = [{"code": "18027", "message": "The offer is suppressed", "severity": "ERROR"}]
    listing, stored = _published_snapshot(jobs_db)
    await _scan_once(jobs_db, stored)
    old = _rows(jobs_db, listing)[-1][0]
    with jobs_db.conn.transaction():  # a day passes: the rows are append-only, so no triggers
        jobs_db.conn.execute("SET LOCAL session_replication_role = replica")
        jobs_db.conn.execute(
            "UPDATE listing_snapshots SET fetched_at = fetched_at - interval '25 hours'"
            " WHERE listing_id = %s",
            [listing],
        )
        jobs_db.conn.execute("DELETE FROM listing_issues WHERE listing_id = %s", [listing])
    if own_row:  # the marketplace's own error: the status sync's, or an old dry run's
        f.insert(
            jobs_db.conn,
            "listing_issues",
            tenant_id=jobs_db.tenant("acme"),
            listing_id=listing,
            marketplace="amazon",
            source="amazon_adapter",
            field_path="content.title",
            error_code="FIELD_TOO_LONG",
            error_class="content_error",
            retry_class="ai_correct",
            severity="error",
            message="The offer is suppressed",
            dedupe_key="amazon_adapter|content.title|FIELD_TOO_LONG|18027"
            + ("|preview" if own_row == "preview" else ""),
        )
    scan_id, (line,) = await _scan_once(jobs_db, old)
    fresh = _rows(jobs_db, listing)[-1][0]
    assert fresh != old
    assert (line["write"], line["content_unchanged"]) == ("inserted", True)
    assert _scan(jobs_db, scan_id)[:2] == ("succeeded", fresh)
    assert _checks(jobs_db, scan_id) == {"C01": ("score", "fail"), "C02": ("score", "fail")}
    band = jobs_db.conn.execute("SELECT band FROM health_scans WHERE id = %s", [scan_id]).fetchone()
    assert band is not None and band[0] == "critical"
    c02 = [r for r in _inbox(jobs_db, listing) if r[0] == "MARKETPLACE_UNKNOWN_ERROR"]
    text = "The marketplace reports a problem with this listing. Check it and fix it."
    want = [("MARKETPLACE_UNKNOWN_ERROR", "user_action", "error", text)]
    assert c02 == ([] if own_row == "live" else want)


async def test_a_failed_read_scans_the_stored_row(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, live: LiveReads
) -> None:
    switch(monkeypatch)
    live.unavailable = True
    listing, stored = _published_snapshot(jobs_db)
    scan_id, lines = await _scan_once(jobs_db, stored)
    assert [origin for _id, origin in _rows(jobs_db, listing)] == ["status_sync"]
    assert _scan(jobs_db, scan_id)[:2] == ("succeeded", stored)
    (line,) = lines
    assert (line["outcome"], line["write"], line["error_code"]) == (
        "unavailable",
        "none",
        "RATE_LIMITED",
    )


def _age(jw: JobWorld, listing: uuid.UUID, hours: int) -> None:
    """Time passes: the stored rows are append-only, so no triggers for this one statement."""
    with jw.conn.transaction():
        jw.conn.execute("SET LOCAL session_replication_role = replica")
        jw.conn.execute(
            "UPDATE listing_snapshots SET fetched_at = fetched_at - make_interval(hours => %s)"
            " WHERE listing_id = %s",
            [hours, listing],
        )


def _remove(conn: Any, listing: uuid.UUID) -> None:
    """What the status sync leaves on a live listing the marketplace no longer has."""
    with conn.transaction():
        conn.execute("SET LOCAL session_replication_role = replica")
        conn.execute(
            "UPDATE listings SET status = 'blocked', status_reason = 'marketplace_action_required',"
            " marketplace_state = 'removed' WHERE id = %s",
            [listing],
        )


def _c01(jw: JobWorld, scan_id: uuid.UUID) -> tuple[Any, ...]:
    """(result, status, the scan's band, the evidence texts)."""
    row = jw.conn.execute(
        "SELECT r.result, r.status, s.band,"
        " ARRAY(SELECT e->>'text' FROM jsonb_array_elements(r.evidence) e)"
        " FROM health_check_results r JOIN health_scans s ON s.id = r.scan_id"
        " WHERE r.scan_id = %s AND r.check_id = 'C01'",
        [scan_id],
    ).fetchone()
    assert row is not None
    return tuple(row)


GONE = "The marketplace no longer has this listing"


@pytest.mark.parametrize("removed", [False, True])
async def test_a_gone_listing_is_critical_until_it_is_back(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, live: LiveReads, removed: bool
) -> None:
    """Before and after the status sync moved it to `blocked`: each new scan reads again and says
    so, a day later too; a fix still finds the scan it starts from; and it clears when it is back.
    """
    from app.repositories.uow import tenant_uow
    from app.services.listing_health.base_scan import base_truth
    from app.workers import health_seam

    switch(monkeypatch)
    listing, stored = _published_snapshot(jobs_db)
    before, _ = await _scan_once(jobs_db, stored)
    assert _checks(jobs_db, before)["C01"] == ("score", "pass")
    if removed:
        _remove(jobs_db.conn, listing)
    newest = _rows(jobs_db, listing)[-1][0]
    live.gone = True
    first, (line,) = await _scan_once(jobs_db, newest)
    assert (line["outcome"], line["write"], line["missing"]) == ("not_found", "none", "listing")
    assert _c01(jobs_db, first) == ("score", "fail", "critical", [GONE])
    _age(jobs_db, listing, 25)
    later, _ = await _scan_once(jobs_db, newest)
    assert _c01(jobs_db, later) == ("score", "fail", "critical", [GONE])
    tenant = jobs_db.tenant("acme")
    async with tenant_uow(tenant) as uow:
        scan = await uow.health_scans.get(later)
        await base_truth(
            uow, scan, health_seam.engine_version(), request_id="req-gone", tenant_id=tenant
        )
    # a read that fails says nothing: the 24-hour rule stands
    live.gone, live.unavailable = False, True
    unsure, (line,) = await _scan_once(jobs_db, newest)
    assert (line["outcome"], line["missing"]) == ("unavailable", None)
    assert _c01(jobs_db, unsure)[0] == "no_data"
    live.unavailable = False  # it is back
    back, _ = await _scan_once(jobs_db, newest)
    assert _checks(jobs_db, back)["C01"] == ("score", "pass")


async def test_a_listing_never_live_is_not_gone(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, live: LiveReads
) -> None:
    switch(monkeypatch)
    _listing, stored = _published_snapshot(jobs_db, statuses=["DISCOVERABLE"])
    live.gone = True
    scan_id, (line,) = await _scan_once(jobs_db, stored)
    assert (line["outcome"], line["missing"]) == ("not_found", None)
    assert GONE not in _c01(jobs_db, scan_id)[3]


def _sku(conn: Any, product: uuid.UUID) -> str:
    return str(conn.execute("SELECT sku FROM products WHERE id = %s", [product]).fetchone()[0])


@pytest.mark.parametrize("scanned", ["size", "parent"])
@pytest.mark.parametrize("found", ["other_size", "other_size_no_parent", "parent_only", "nothing"])
async def test_a_family_is_gone_only_with_every_size(
    jobs_db: JobWorld,
    monkeypatch: pytest.MonkeyPatch,
    live: LiveReads,
    found: str,
    scanned: str,
) -> None:
    switch(monkeypatch)
    conn, tenant = jobs_db.conn, jobs_db.tenant("acme")
    category, account = seed_defs(conn), f.marketplace_account(conn, tenant)
    style, children = family(conn, tenant, "GONE", colours=("maroon",))
    listing = f.listing(conn, tenant, style, marketplace_account_id=account, category=category)
    f.listing_item(conn, tenant, listing, style, item_role="parent", external_id="B0PARENT01")
    skus = list(children)
    for child in children.values():
        f.listing_item(
            conn, tenant, listing, child, item_role="child", live_confirmed_at=datetime.now(UTC)
        )
    parent = _sku(conn, style)
    own = parent if scanned == "parent" else skus[0]
    _listing, stored = live_snapshot(
        conn, tenant, category=category, listing_id=listing, account=account, seller_sku=own
    )
    _publish(conn, tenant, listing)
    live.only = {
        "other_size": {parent, skus[1]},
        "other_size_no_parent": {skus[1]},
        "parent_only": {parent},
        "nothing": set(),
    }[found]
    scan_id, (line,) = await _scan_once(jobs_db, stored)
    result, status, band, said = _c01(jobs_db, scan_id)
    if own in live.only:  # its own SKU is found: only one size is read, for its approval (C04)
        assert live.reads[0] == parent and len(live.reads) == 2 and live.reads[1] in skus
        assert (line["outcome"], line["missing"]) == ("read", None)
        assert GONE not in said
    elif found.startswith("other_size"):
        assert (result, status) == ("score", "pass")
        assert band != "critical"
        assert line["missing"] == ("size" if scanned == "size" else None)
        named = [f"The marketplace no longer has this size: {own}"]
        assert said[1:] == (named if scanned == "size" else [])
    else:
        assert (result, status, band, said) == ("score", "fail", "critical", [GONE])
        assert line["missing"] == "listing"
    assert not any(sku in str(line) for sku in [parent, *skus])  # ids only in the log


async def test_a_listing_not_published_is_not_read(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, live: LiveReads
) -> None:
    switch(monkeypatch)
    category = seed_defs(jobs_db.conn)
    listing, stored = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    scan_id, lines = await _scan_once(jobs_db, stored)
    assert live.reads == [] and lines == []
    assert _scan(jobs_db, scan_id)[:2] == ("succeeded", stored)
    assert len(_rows(jobs_db, listing)) == 1


async def test_a_fix_verify_reason_is_not_read(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, live: LiveReads
) -> None:
    switch(monkeypatch)
    _listing, stored = _published_snapshot(jobs_db)
    _scan_id, lines = await _scan_once(jobs_db, stored, reason="fix_verify")
    assert live.reads == [] and lines == []


async def test_a_scan_never_reads_or_writes_another_tenants_snapshot(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, live: LiveReads
) -> None:
    switch(monkeypatch)
    listing, stored = _published_snapshot(jobs_db)  # tenant `acme`'s published listing
    job, _scan_id = await enqueue_scan(jobs_db.tenant("bharat"), snapshot=stored)
    with capture_logs() as logs:
        await run_job(job)
    assert live.reads == []
    assert [e for e in logs if e["event"] == "health_scan.snapshot_read"] == []
    assert [origin for _id, origin in _rows(jobs_db, listing)] == ["status_sync"]
