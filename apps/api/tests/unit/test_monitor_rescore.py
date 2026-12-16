"""v2-4 T11 (AC9, AC10; D10): the pure rescan selection, the budget headroom and the carry-over."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from app.services.listing_health.scans import MAX_SCAN_TARGETS
from app.services.monitoring.events import (
    EVENT_SEVERITY,
    MONITOR_MAX_RESCANS,
    MONITOR_PENDING_MAX,
    MonitorEvent,
    MonitorEventKind,
    Severity,
)
from app.services.monitoring.rescore import (
    LIVE_SHARE,
    RescanRef,
    pending_in,
    pending_out,
    pick_rescans,
    rescan_headroom,
)
from hypothesis import given
from hypothesis import strategies as st

K = MonitorEventKind
T0 = datetime(2026, 12, 21, tzinfo=UTC)
RES = Decimal("0.005")
ROOM: dict[str, Decimal] = {"platform_committed": Decimal(0), "platform_cap": Decimal(1000)}


@dataclass(frozen=True)
class _Latest:
    snapshot_id: uuid.UUID


def _event(kind: MonitorEventKind, sku: str, *, kuinn: bool = True) -> MonitorEvent:
    return MonitorEvent(
        kind=kind,
        severity=EVENT_SEVERITY[kind],
        account_id=uuid.uuid4(),
        seller_sku=sku,
        listing_id=uuid.uuid4() if kuinn else None,
        snapshot_id=uuid.uuid4(),
        scan_id=None,
        occurred_at=T0,
    )


def test_order_severity_then_kuinn_then_sku() -> None:
    events = [
        _event(K.CONTENT_PUBLISHED, "A-KUINN"),  # low
        _event(K.CONTENT_DRIFT, "B-KUINN"),  # high, Kuinn
        _event(K.CONTENT_DRIFT, "A-IMPORTED", kuinn=False),  # high, imported
        _event(K.CONTENT_DRIFT, "A-OTHER"),  # high, Kuinn
    ]
    got = pick_rescans(events, [], {}, set())
    assert [r.seller_sku for r in got] == ["A-OTHER", "B-KUINN", "A-IMPORTED", "A-KUINN"]


@pytest.mark.parametrize(
    "kind",
    [
        K.PRICE_CHANGE,
        K.SUPPRESSED,
        K.UNSUPPRESSED,
        K.BUYABLE_LOST,
        K.STATUS_CHANGE,
        K.MARKETPLACE_ERROR,
        K.CONTENT_CHANGED,
    ],
)
def test_a_non_content_event_rescans_nothing(kind: MonitorEventKind) -> None:
    """The score is Content Quality: a status, price or error event cannot move it, so it
    makes no paid model call (an account-wide status flip costs nothing)."""
    assert pick_rescans([_event(kind, "S")], [], {}, set()) == []


def test_one_target_per_sku_on_its_latest_snapshot_at_its_highest_severity() -> None:
    latest = _Latest(uuid.uuid4())
    events = [_event(K.CONTENT_PUBLISHED, "S"), _event(K.CONTENT_DRIFT, "S")]
    (ref,) = pick_rescans(events, [], {"S": latest}, set())
    assert (ref.snapshot_id, ref.severity) == (latest.snapshot_id, Severity.HIGH)


def test_a_superseded_pending_ref_targets_the_newer_snapshot() -> None:
    old, new = uuid.uuid4(), _Latest(uuid.uuid4())
    pending = [RescanRef("S", old, Severity.HIGH, True)]
    (ref,) = pick_rescans([], pending, {"S": new}, set())
    assert ref.snapshot_id == new.snapshot_id and ref.kuinn


def test_a_scanned_snapshot_is_skipped() -> None:
    latest = _Latest(uuid.uuid4())
    assert (
        pick_rescans([_event(K.CONTENT_DRIFT, "S")], [], {"S": latest}, {latest.snapshot_id}) == []
    )


def test_live_share_is_half_the_live_cap() -> None:
    assert LIVE_SHARE == MAX_SCAN_TARGETS // 2


@pytest.mark.parametrize(
    ("spent", "live", "want"),
    [
        (Decimal("0.245"), 0, 1),  # share 0.25 of a 0.50 cap: one reservation left
        (Decimal("0.25"), 0, 0),
        (Decimal("0.30"), 0, 0),  # over the share: never negative
        (Decimal(0), LIVE_SHARE - 1, 1),
        (Decimal(0), LIVE_SHARE + 5, 0),
        (Decimal(0), 0, 50),  # 0.25 / 0.005: the spend share binds first
    ],
)
def test_headroom_edges(spent: Decimal, live: int, want: int) -> None:
    assert rescan_headroom(spent, live, scan_cap=Decimal("0.50"), reservation=RES, **ROOM) == want


def test_headroom_per_pass_cap() -> None:
    got = rescan_headroom(Decimal(0), 0, scan_cap=Decimal(100), reservation=RES, **ROOM)
    assert got == min(MONITOR_MAX_RESCANS, LIVE_SHARE)


@pytest.mark.parametrize("bad", [Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity")])
def test_headroom_refuses_non_finite(bad: Decimal) -> None:
    with pytest.raises(ValueError, match="finite"):
        rescan_headroom(bad, 0, scan_cap=Decimal("0.50"), reservation=RES, **ROOM)
    with pytest.raises(ValueError, match="finite"):
        rescan_headroom(Decimal(0), 0, scan_cap=bad, reservation=RES, **ROOM)
    with pytest.raises(ValueError, match="finite"):
        rescan_headroom(
            Decimal(0),
            0,
            scan_cap=Decimal("0.50"),
            reservation=RES,
            platform_committed=bad,
            platform_cap=Decimal(2),
        )


def test_headroom_refuses_a_zero_reservation_and_a_bool_live() -> None:
    with pytest.raises(ValueError):
        rescan_headroom(Decimal(0), 0, scan_cap=Decimal(1), reservation=Decimal(0), **ROOM)
    with pytest.raises(ValueError):
        rescan_headroom(Decimal(0), True, scan_cap=Decimal(1), reservation=RES, **ROOM)


@given(
    spent=st.decimals(min_value=-10, max_value=10, allow_nan=False, allow_infinity=False),
    live=st.integers(min_value=-5, max_value=500),
    cap=st.decimals(min_value=0, max_value=10, allow_nan=False, allow_infinity=False),
)
def test_headroom_is_bounded(spent: Decimal, live: int, cap: Decimal) -> None:
    got = rescan_headroom(spent, live, scan_cap=cap, reservation=RES, **ROOM)
    assert 0 <= got <= MONITOR_MAX_RESCANS


@pytest.mark.parametrize(
    ("committed", "want"),
    [
        (Decimal("0"), 50),  # the tenant share binds first (0.5 x 0.50 / 0.005)
        (Decimal("0.90"), 20),  # 0.5 x 2.00 - 0.90 = 0.10 left: 20 reservations
        (Decimal("1.00"), 0),  # the monitor's platform half is used up
        (Decimal("1.80"), 0),  # never negative
    ],
)
def test_headroom_takes_the_platform_share(committed: Decimal, want: int) -> None:
    """Prod values: platform scan cap 2.00, tenant 0.50, reservation 0.005. The monitor may
    use at most half of the platform scan budget, so manual and fix-verify scans keep room."""
    got = rescan_headroom(
        Decimal(0),
        0,
        scan_cap=Decimal("0.50"),
        reservation=RES,
        platform_committed=committed,
        platform_cap=Decimal("2.00"),
    )
    assert got == want


def test_pending_round_trips_and_caps_at_the_highest_priority() -> None:
    refs = [
        RescanRef(f"S{i:04d}", uuid.uuid4(), Severity.LOW if i % 2 else Severity.HIGH, True)
        for i in range(MONITOR_PENDING_MAX + 10)
    ]
    out = pending_out(refs)
    assert len(out) == MONITOR_PENDING_MAX
    back = pending_in(out)
    assert back[0].severity is Severity.HIGH and back[-1].severity is Severity.LOW
    assert {r.seller_sku for r in back} <= {r.seller_sku for r in refs}
    one = refs[0]
    assert pending_in(pending_out([one])) == [one]


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "x",
        {"seller_sku": "S"},
        [1, "x", None],
        [{"seller_sku": "S", "snapshot_id": "nope", "severity": "high", "kuinn": True}],
        [{"seller_sku": "S", "snapshot_id": str(uuid.uuid4()), "severity": "?", "kuinn": True}],
        [{"seller_sku": "", "snapshot_id": str(uuid.uuid4()), "severity": "high", "kuinn": True}],
        [{"seller_sku": "S", "snapshot_id": str(uuid.uuid4()), "severity": "high", "kuinn": 1}],
    ],
)
def test_pending_in_skips_junk_and_never_raises(raw: object) -> None:
    assert pending_in(raw) == []


def test_a_pending_ref_is_offered_again_on_the_newest_snapshot() -> None:
    newest = _Latest(uuid.uuid4())
    (ref,) = pick_rescans([], pending_in(pending_out([RescanRef("S", uuid.uuid4(),
                                                                  Severity.HIGH, True)])),
                          {"S": newest}, set())  # fmt: skip
    assert ref.snapshot_id == newest.snapshot_id
