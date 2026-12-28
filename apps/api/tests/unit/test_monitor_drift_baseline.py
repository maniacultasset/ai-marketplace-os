"""V2-W2 design 5.4: the drift baseline after our own publish (`pick_drift_baseline`), and how
the pass's settle and close rules read it. Status sync can read a listing before Amazon shows
our PATCH, so the first row after a publish may still hold the old content: the baseline is the
first row in the landing span whose content differs from the last pre-publish row."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from app.repositories.listing_health import SnapshotSide, adopted_rows, pick_drift_baseline
from app.services.monitoring.events import (
    MONITOR_PUBLISH_GRACE_S,
    MonitorEvent,
    MonitorEventKind,
    Severity,
)
from app.services.monitoring.inbox import plan_closes, settle_drift

K = MonitorEventKind
PUBLISHED = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)
LANDING = timedelta(seconds=MONITOR_PUBLISH_GRACE_S)
SKU = "SKU-1"
LISTING, ACCOUNT = uuid.uuid4(), uuid.uuid4()


def _side(at: datetime, digest: bytes) -> SnapshotSide:
    return SnapshotSide(
        snapshot_id=uuid.uuid4(),
        created_at=at,
        fetched_at=at,
        content_digest=digest,
        field_digests=None,
        normalised_errors=(),
        statuses=("BUYABLE",),
        suppressed=False,
        price=None,
    )


OLD = _side(PUBLISHED - timedelta(days=1), b"old")  # before our publish
LAGGED = _side(PUBLISHED + timedelta(minutes=30), b"old")  # read before Amazon showed it
LANDED = _side(PUBLISHED + timedelta(hours=20), b"ours")


def test_the_baseline_skips_a_lagged_row_after_the_publish() -> None:
    assert pick_drift_baseline([OLD, LAGGED, LANDED], PUBLISHED, LANDING) == LANDED


def test_a_publish_that_changed_nothing_keeps_the_first_row_after_it() -> None:
    same = _side(PUBLISHED + timedelta(hours=20), b"old")
    hijack = _side(PUBLISHED + LANDING + timedelta(days=1), b"theirs")  # after the landing span
    assert pick_drift_baseline([OLD, LAGGED, same, hijack], PUBLISHED, LANDING) == LAGGED


def test_no_pre_publish_row_takes_the_first_row_after_the_publish() -> None:
    assert pick_drift_baseline([LAGGED, LANDED], PUBLISHED, LANDING) == LAGGED


def test_no_publish_or_no_row_after_it_takes_the_oldest_row() -> None:
    assert pick_drift_baseline([OLD, LAGGED], None, LANDING) == OLD
    assert pick_drift_baseline([OLD], PUBLISHED, LANDING) == OLD
    assert pick_drift_baseline([], PUBLISHED, LANDING) is None


def _drift(row: SnapshotSide) -> MonitorEvent:
    return MonitorEvent(
        kind=K.CONTENT_DRIFT,
        severity=Severity.HIGH,
        account_id=ACCOUNT,
        seller_sku=SKU,
        listing_id=LISTING,
        snapshot_id=row.snapshot_id,
        scan_id=None,
        occurred_at=row.created_at,
        detail={"paths": ["title"]},
    )


def test_a_revert_to_the_pre_publish_content_still_raises_drift() -> None:
    """Publish, a lagged row with the old content, then our new content: a later revert to the
    old content is someone else's change, never "back at the baseline"."""
    baseline = pick_drift_baseline([OLD, LAGGED, LANDED], PUBLISHED, LANDING)
    assert baseline is not None
    reverted = _side(PUBLISHED + timedelta(days=5), b"old")
    event = _drift(reverted)
    settled = settle_drift([event], {reverted.snapshot_id: reverted}, {SKU: baseline})
    assert [e.kind for e in settled] == [K.CONTENT_DRIFT]


def test_a_return_to_our_new_content_closes_without_a_reraise() -> None:
    baseline = pick_drift_baseline([OLD, LAGGED, LANDED], PUBLISHED, LANDING)
    assert baseline is not None
    back = _side(PUBLISHED + timedelta(days=6), b"ours")
    settled = settle_drift([_drift(back)], {back.snapshot_id: back}, {SKU: baseline})
    assert [e.kind for e in settled] == [K.CONTENT_CHANGED]  # not a new drift

    class _Open:
        id = uuid.uuid4()
        listing_id = LISTING
        error_code = "CONTENT_DRIFT"
        dedupe_key = f"monitor|content.title|CONTENT_DRIFT|sku:{SKU}"
        last_seen_at = PUBLISHED + timedelta(days=5)
        message = ""

    closes = plan_closes(
        [_Open()], latest_by_sku={SKU: back}, baselines={SKU: baseline}, last_publish_at={}
    )
    assert closes == [(_Open.id, "revalidated_clean")]


# ---- Bring into Kuinn: the adopted read is the baseline until our first publish ----

DAY = timedelta(days=1)
IMPORT_A = _side(PUBLISHED - 10 * DAY, b"A")  # a catalog import before adoption
IMPORT_B = _side(PUBLISHED - 7 * DAY, b"B")  # the second import, the read adopted (version 1)
ADOPTED_FROM = IMPORT_B.fetched_at  # the listing's first_published_at


def test_an_adopted_listing_reads_from_the_adopted_read_not_the_oldest_row() -> None:
    drifted = _side(PUBLISHED - DAY, b"C")
    rows = [IMPORT_A, IMPORT_B, drifted]
    assert pick_drift_baseline(rows, None, LANDING) == IMPORT_A  # the old rule
    assert pick_drift_baseline(adopted_rows(rows, ADOPTED_FROM), None, LANDING) == IMPORT_B
    assert adopted_rows(rows, None) == rows  # a listing Kuinn created keeps every row
    # no row fetched at or after the floor: every row stays (never an empty baseline)
    assert adopted_rows([IMPORT_A], ADOPTED_FROM) == [IMPORT_A]


def test_an_adopted_listing_back_at_its_adopted_content_is_ours() -> None:
    baseline = pick_drift_baseline(
        adopted_rows([IMPORT_A, IMPORT_B, _side(PUBLISHED - DAY, b"C")], ADOPTED_FROM),
        None,
        LANDING,
    )
    assert baseline == IMPORT_B
    back = _side(PUBLISHED, b"B")
    settled = settle_drift([_drift(back)], {back.snapshot_id: back}, {SKU: baseline})
    assert [e.kind for e in settled] == [K.CONTENT_CHANGED]
    # back at the pre-adoption text A: someone else's change, still drift
    old = _side(PUBLISHED, b"A")
    settled = settle_drift([_drift(old)], {old.snapshot_id: old}, {SKU: baseline})
    assert [e.kind for e in settled] == [K.CONTENT_DRIFT]


def test_an_adopted_listing_after_its_first_publish_reads_the_publish_cut() -> None:
    rows = [IMPORT_A, IMPORT_B, OLD, LAGGED, LANDED]
    assert pick_drift_baseline(adopted_rows(rows, ADOPTED_FROM), PUBLISHED, LANDING) == LANDED
