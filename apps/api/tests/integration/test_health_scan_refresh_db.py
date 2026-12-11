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
6. another tenant's scan job naming this tenant's snapshot reads nothing and writes nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, MutableMapping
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
        self.reads: list[str] = []

    def body(self, sku: str) -> dict[str, Any]:
        return {
            "sku": sku,
            "summaries": [
                {
                    "marketplaceId": IN,
                    "asin": "B0SCANREF1",
                    "productType": "KURTA",
                    "status": ["BUYABLE", "DISCOVERABLE"],
                }
            ],
            "attributes": {"item_name": [{"value": self.title}]},
            "issues": [],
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
