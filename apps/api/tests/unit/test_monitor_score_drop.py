"""v2-4 T13, rule half (AC7, AC11; D11, B1, CD10): the pure score-drop open and close rules. The
store hook and its savepoint are PR-2 (`test_monitor_score_drop_db.py` there)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from app.services.monitoring.events import MonitorEventKind, Severity
from app.services.monitoring.inbox import ListingRef
from app.services.monitoring.score_drop import (
    drop_closes,
    drop_of,
    opens_drop,
    plan_score_drop,
    score_drop_event,
    score_drop_key,
)

LISTING = ListingRef(uuid.uuid4(), "amazon")
T0 = datetime(2026, 12, 21, 21, 5, tzinfo=UTC)
D = Decimal


@pytest.mark.parametrize(
    ("score", "baseline", "want"),
    [
        (D("70"), D("80"), True),  # exactly 10
        (D("70.01"), D("80"), False),  # 9.99
        (D("50"), D("80"), True),
        (D("90"), D("80"), False),  # a rise
        (D("70"), None, False),  # no baseline: it becomes the baseline
        (None, D("80"), False),
        (D("NaN"), D("80"), False),
    ],
)
def test_opens_on_a_drop_of_ten_or_more(
    score: Decimal | None, baseline: Decimal | None, want: bool
) -> None:
    got = opens_drop(
        reason="monitor", status="succeeded", score=score, baseline=baseline, kuinn=True
    )
    assert got is want


@pytest.mark.parametrize(
    ("reason", "status", "kuinn"),
    [
        ("manual", "succeeded", True),  # CD10: a seller's scan returned to the monitor
        ("bulk", "succeeded", True),
        ("monitor", "failed", True),
        ("monitor", "unavailable", True),
        ("monitor", "succeeded", False),  # an imported SKU
    ],
)
def test_opens_only_for_a_succeeded_monitor_scan_of_a_kuinn_listing(
    reason: str, status: str, kuinn: bool
) -> None:
    assert not opens_drop(reason=reason, status=status, score=D(0), baseline=D(100), kuinn=kuinn)


def test_not_enough_data_never_opens_or_closes_a_drop() -> None:
    """The contract's `insufficient_data` band says the content could not be rated: such a scan
    neither raises a drop nor revalidates one as clean."""
    assert not opens_drop(
        reason="monitor",
        status="succeeded",
        score=D(60),
        baseline=D(95),
        kuinn=True,
        band="insufficient_data",
    )
    assert opens_drop(
        reason="monitor",
        status="succeeded",
        score=D(60),
        baseline=D(95),
        kuinn=True,
        band="healthy",
    )
    assert not drop_closes(
        status="succeeded",
        score=D(90),
        drop_baseline=D(90),
        own_baseline=None,
        band="insufficient_data",
    )
    assert drop_closes(
        status="succeeded", score=D(90), drop_baseline=D(90), own_baseline=None, band="healthy"
    )


def test_the_row() -> None:
    job = uuid.uuid4()
    row = plan_score_drop(
        listing=LISTING, seller_sku="S|1", scan_created_at=T0, seen_at=None, job_id=job
    )
    assert row is not None
    assert (row.error_code, row.severity, row.field_path) == (
        "HEALTH_SCORE_DROP",
        "warning",
        "listing",
    )
    assert row.dedupe_key == score_drop_key("S|1") == "monitor|listing|HEALTH_SCORE_DROP|sku:S|1"
    assert row.job_id == job and row.retry_class == "ai_correct" and row.auto_fixable is False


def test_a_replayed_store_opens_nothing() -> None:
    """B1 (guard-must-fail: drop the check and the replay repeats the row)."""
    kw = {"listing": LISTING, "seller_sku": "S", "scan_created_at": T0, "job_id": None}
    assert plan_score_drop(seen_at=T0, **kw) is None  # type: ignore[arg-type]
    assert plan_score_drop(seen_at=T0 + timedelta(seconds=1), **kw) is None  # type: ignore[arg-type]
    assert plan_score_drop(seen_at=T0 - timedelta(days=1), **kw) is not None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("status", "score", "drop_baseline", "own_baseline", "want"),
    [
        ("succeeded", D("71"), D("80"), D("70"), True),  # back within 9 points
        ("succeeded", D("70"), D("80"), D("70"), False),  # still 10 below
        ("succeeded", D("71"), D("80"), None, True),  # exactly 9 below: within 9 points
        ("succeeded", D("70.5"), D("80"), None, False),  # 9.5 below stays open (AC7)
        ("succeeded", D("70.99"), D("80"), None, False),  # 9.01 below stays open
        ("failed", D("80"), D("80"), None, False),
        ("succeeded", None, D("80"), None, False),
        # baseline unresolvable (job pruned): close unless this scan itself drops
        ("succeeded", D("70"), None, D("72"), True),
        ("succeeded", D("60"), None, D("72"), False),
        ("succeeded", D("60"), None, None, True),
    ],
)
def test_close_rules(
    status: str,
    score: Decimal | None,
    drop_baseline: Decimal | None,
    own_baseline: Decimal | None,
    want: bool,
) -> None:
    got = drop_closes(
        status=status, score=score, drop_baseline=drop_baseline, own_baseline=own_baseline
    )
    assert got is want


def test_drop_of() -> None:
    assert drop_of(D("70.50"), D("80")) == D("9.50")
    assert drop_of(D("Infinity"), D("80")) is None


def test_timeline_event() -> None:
    scan = uuid.uuid4()
    event = score_drop_event(
        account_id=uuid.uuid4(),
        seller_sku="S",
        listing_id=LISTING.id,
        snapshot_id=uuid.uuid4(),
        scan_id=scan,
        occurred_at=T0,
        score=D("62.50"),
        baseline=D("80.00"),
    )
    assert (event.kind, event.severity, event.scan_id) == (
        MonitorEventKind.SCORE_DROP,
        Severity.HIGH,
        scan,
    )
    assert event.detail == {"score": "62.50", "baseline": "80.00"}
