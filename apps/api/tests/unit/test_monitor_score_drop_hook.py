"""V2-W2 design 5.4, 6.5: the score-drop store hook on a fake unit of work. A monitor scan 10 or
more below its baseline opens `HEALTH_SCORE_DROP`; an open drop closes only on a succeeded scan
of a fresh snapshot within 9 points; a database or value error inside the hook is logged and
skipped (the scan stays stored); `CrossTenantQueryError` propagates."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from app.core.errors import ConflictError
from app.db.guard import CrossTenantQueryError
from app.services.monitoring.score_drop import (
    on_scan_stored,
    same_rubric,
    score_drop_key,
    snapshot_fresh,
)
from mkos_schemas.codes import ErrorCode
from sqlalchemy.exc import OperationalError

T0 = datetime(2026, 12, 21, 9, 0, tzinfo=UTC)
ACCOUNT, LISTING, SNAP = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
SKU = "SKU-1"


@dataclass
class _Scan:
    id: uuid.UUID
    score: Decimal | None
    reason: str = "monitor"
    status: str = "succeeded"
    snapshot_id: uuid.UUID | None = SNAP
    created_at: datetime = T0
    job_run_id: uuid.UUID | None = field(default_factory=uuid.uuid4)
    checks_version: int | None = 3
    engine_version: str | None = "health-1.0"
    category_pack_version: int | None = None
    band: str | None = "healthy"


@dataclass
class _Issue:
    dedupe_key: str
    last_seen_at: datetime
    job_id: uuid.UUID | None
    id: uuid.UUID = field(default_factory=uuid.uuid4)


class _Scans:
    def __init__(self, scans: dict[uuid.UUID, _Scan], previous: _Scan | None) -> None:
        self.scans, self.previous = scans, previous

    async def get(self, scan_id: uuid.UUID) -> _Scan | None:
        return self.scans.get(scan_id)

    async def previous_for_sku(self, account: uuid.UUID, sku: str, before: uuid.UUID) -> Any:
        return self.previous

    async def by_job(self, job_id: uuid.UUID) -> _Scan | None:
        return next((s for s in self.scans.values() if s.job_run_id == job_id), None)


class _Issues:
    def __init__(self, open_rows: list[_Issue], fail: Exception | None = None) -> None:
        self.open_rows, self.fail = open_rows, fail
        self.upserts: list[Any] = []
        self.closed: list[tuple[uuid.UUID, str]] = []

    async def open_for_source(self, listing_ids: Any, source: str) -> list[_Issue]:
        assert source == "monitor"
        if self.fail is not None:
            raise self.fail
        return self.open_rows

    async def seen_at(self, listing_id: uuid.UUID, keys: Any) -> dict[str, datetime]:
        return {}

    async def upsert_open(self, row: Any) -> Any:
        self.upserts.append(row)
        return row, True

    async def close_open(self, issue_id: uuid.UUID, resolution: str) -> bool:
        self.closed.append((issue_id, resolution))
        return True


class _Session:
    def __init__(self) -> None:
        self.savepoints = 0

    @asynccontextmanager
    async def begin_nested(self) -> Any:
        self.savepoints += 1
        yield


class _Uow:
    def __init__(self, scans: _Scans, issues: _Issues, snapshot_at: datetime) -> None:
        self.health_scans = scans
        self.listing_issues = issues
        self.session = _Session()
        snap = type(
            "S",
            (),
            {
                "listing_id": LISTING,
                "marketplace_account_id": ACCOUNT,
                "seller_sku": SKU,
                "created_at": snapshot_at,
            },
        )()

        class _Snaps:
            async def get(self, _: uuid.UUID) -> Any:
                return snap

        class _Listings:
            async def get(self, _: uuid.UUID) -> Any:
                return type("L", (), {"id": LISTING, "marketplace": "amazon"})()

        self.listing_snapshots = _Snaps()
        self.listings = _Listings()


def _uow(
    scan: _Scan,
    *,
    baseline: str | None,
    rows: list[_Issue] | None = None,
    snapshot_at: datetime = T0,
    extra: list[_Scan] | None = None,
    fail: Exception | None = None,
) -> _Uow:
    previous = None if baseline is None else _Scan(uuid.uuid4(), Decimal(baseline))
    scans = {s.id: s for s in [scan, *(extra or [])]}
    return _Uow(_Scans(scans, previous), _Issues(rows or [], fail), snapshot_at)


async def test_a_drop_of_ten_opens_one_advisory_row() -> None:
    scan = _Scan(uuid.uuid4(), Decimal("70"))
    uow = _uow(scan, baseline="80")
    await on_scan_stored(uow, scan.id)  # type: ignore[arg-type]
    (row,) = uow.listing_issues.upserts
    assert row.error_code == "HEALTH_SCORE_DROP" and row.source == "monitor"
    assert row.dedupe_key == score_drop_key(SKU) and row.auto_fixable is False
    assert uow.session.savepoints == 1


@pytest.mark.parametrize(("reason", "score"), [("manual", "60"), ("monitor", "71")])
async def test_no_drop_from_another_reason_or_a_small_drop(reason: str, score: str) -> None:
    scan = _Scan(uuid.uuid4(), Decimal(score), reason=reason)
    uow = _uow(scan, baseline="80")
    await on_scan_stored(uow, scan.id)  # type: ignore[arg-type]
    assert uow.listing_issues.upserts == []


async def test_the_first_scan_after_monitoring_is_switched_on_is_a_baseline_only() -> None:
    """Switch-on (or an engine pin move, which changes the rubric): the first monitor scan has no
    comparable predecessor, so it only becomes the baseline; however low it scores, no alert."""
    scan = _Scan(uuid.uuid4(), Decimal("5"))
    uow = _uow(scan, baseline=None)
    await on_scan_stored(uow, scan.id)  # type: ignore[arg-type]
    assert uow.listing_issues.upserts == []


async def test_a_not_enough_data_scan_opens_nothing() -> None:
    scan = _Scan(uuid.uuid4(), Decimal("40"), band="insufficient_data")
    uow = _uow(scan, baseline="95")
    await on_scan_stored(uow, scan.id)  # type: ignore[arg-type]
    assert uow.listing_issues.upserts == []


async def test_a_draft_scan_does_nothing() -> None:
    scan = _Scan(uuid.uuid4(), Decimal("10"), snapshot_id=None)
    uow = _uow(scan, baseline="80")
    await on_scan_stored(uow, scan.id)  # type: ignore[arg-type]
    assert uow.listing_issues.upserts == [] and uow.listing_issues.closed == []


async def test_a_drop_closes_only_on_a_fresh_snapshot_within_nine() -> None:
    dropping = _Scan(uuid.uuid4(), Decimal("60"), created_at=T0 - timedelta(days=1))
    alert = _Issue(score_drop_key(SKU), T0 - timedelta(hours=1), dropping.job_run_id)
    back = _Scan(uuid.uuid4(), Decimal("71"), reason="manual")
    # the scanned snapshot is older than the alert's last raise: stale, stays open
    stale = _uow(
        back, baseline="60", rows=[alert], extra=[dropping], snapshot_at=T0 - timedelta(hours=2)
    )
    stale.health_scans.previous = _Scan(uuid.uuid4(), Decimal("80"))
    await on_scan_stored(stale, back.id)  # type: ignore[arg-type]
    assert stale.listing_issues.closed == []
    fresh = _uow(back, baseline="80", rows=[alert], extra=[dropping], snapshot_at=T0)
    await on_scan_stored(fresh, back.id)  # type: ignore[arg-type]
    assert fresh.listing_issues.closed == [(alert.id, "revalidated_clean")]
    # 9.5 below the baseline stays open (AC7)
    low = _Scan(uuid.uuid4(), Decimal("70.5"), reason="manual")
    still = _uow(low, baseline="80", rows=[alert], extra=[dropping], snapshot_at=T0)
    await on_scan_stored(still, low.id)  # type: ignore[arg-type]
    assert still.listing_issues.closed == []


async def test_a_database_error_is_logged_and_skipped() -> None:
    scan = _Scan(uuid.uuid4(), Decimal("60"))
    uow = _uow(scan, baseline="80", fail=OperationalError("x", {}, Exception("db")))
    await on_scan_stored(uow, scan.id)  # type: ignore[arg-type]  # no raise
    uow2 = _uow(scan, baseline="80", fail=ValueError("bad"))
    await on_scan_stored(uow2, scan.id)  # type: ignore[arg-type]
    # a repository maps a refused write (a CHECK) to a domain conflict
    uow3 = _uow(
        scan,
        baseline="80",
        fail=ConflictError(ErrorCode.VALIDATION_FAILED, "ck_listing_issues_severity"),
    )
    await on_scan_stored(uow3, scan.id)  # type: ignore[arg-type]


async def test_a_cross_tenant_error_propagates() -> None:
    scan = _Scan(uuid.uuid4(), Decimal("60"))
    uow = _uow(scan, baseline="80", fail=CrossTenantQueryError("listing_issues"))
    with pytest.raises(CrossTenantQueryError):
        await on_scan_stored(uow, scan.id)  # type: ignore[arg-type]


def test_snapshot_fresh() -> None:
    assert snapshot_fresh(T0, T0 - timedelta(seconds=1))
    assert not snapshot_fresh(T0, T0) and not snapshot_fresh(None, T0)


def test_same_rubric() -> None:
    a = _Scan(uuid.uuid4(), Decimal("80"))
    assert same_rubric(a, _Scan(uuid.uuid4(), Decimal("60")))
    assert not same_rubric(a, _Scan(uuid.uuid4(), Decimal("60"), checks_version=4))
    assert not same_rubric(a, _Scan(uuid.uuid4(), Decimal("60"), engine_version="health-2.0"))
    assert not same_rubric(a, _Scan(uuid.uuid4(), Decimal("60"), category_pack_version=1))
    unknown = _Scan(uuid.uuid4(), Decimal("60"), checks_version=None)
    assert not same_rubric(unknown, unknown)


async def test_a_drop_on_a_new_rubric_closes_through_the_fallback() -> None:
    """After a pin move the dropping scan's baseline (old rubric) is not comparable: the open
    drop closes on a fresh scan of the new rubric that does not drop against its own
    same-rubric predecessor (here none), never against the old-rubric score."""
    dropping = _Scan(uuid.uuid4(), Decimal("60"), created_at=T0 - timedelta(days=1))
    alert = _Issue(score_drop_key(SKU), T0 - timedelta(hours=1), dropping.job_run_id)
    # 75 is 15 below the old rubric's 90: compared across rubrics it would stay open
    new = _Scan(uuid.uuid4(), Decimal("75"), reason="manual", checks_version=4)
    uow = _uow(new, baseline=None, rows=[alert], extra=[dropping], snapshot_at=T0)
    uow.health_scans.previous = None  # no same-rubric predecessor of the new scan
    await on_scan_stored(uow, new.id)  # type: ignore[arg-type]
    assert uow.listing_issues.closed == [(alert.id, "revalidated_clean")]
