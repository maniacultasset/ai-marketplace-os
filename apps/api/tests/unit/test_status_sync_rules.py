"""S21 T20 (AC10; D7; CP5; DATABASE.md :756, :764, :770): the pure status-sync rules."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.services import status_sync_outcome as sso
from app.services.issues import dedupe_key
from app.services.status_sync import (
    DAILY,
    MAX_POLLS,
    ItemRead,
    aggregate,
    next_slot,
    sync_decision,
    watched,
)
from app.services.status_sync_outcome import WatchMark, _shows_no_error, apply_watch
from hypothesis import given
from hypothesis import strategies as st
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem

GAPS_MIN = [2, 8, 20, 30, 120, 180, 360, 720, 2880]


def test_next_slot_table() -> None:
    assert [int(next_slot(n).total_seconds() // 60) for n in range(9)] == GAPS_MIN  # type: ignore[union-attr]
    # cumulative: the DATABASE.md:770 schedule +2 m, +10 m, +30 m, +1 h, +3 h, +6 h, +12 h,
    # +24 h, +72 h after the accept
    totals = [sum(GAPS_MIN[: n + 1]) for n in range(9)]
    assert totals == [2, 10, 30, 60, 180, 360, 720, 1440, 4320]
    assert next_slot(9) is None
    with pytest.raises(ValueError):
        next_slot(-1)


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        (["live", "live"], "live"),
        (["live", "processing"], "partially_live"),
        (["processing", "rejected"], "processing"),
        (["pending_review", "rejected"], "pending_review"),
        (["rejected", "inactive"], "rejected"),
        (["inactive", "removed"], "inactive"),
        (["removed", "removed"], "removed"),
        (["not_submitted"], "not_submitted"),
        ([], "not_submitted"),
    ],
)
def test_aggregate_golden(states: list[str], expected: str) -> None:
    assert aggregate(states) == expected


def _decide(
    reads: list[ItemRead],
    *,
    status: str = "published",
    reason: str | None = None,
    current: str = "processing",
    polls: int = 0,
    previous: dict[str, str] | None = None,
    open_: bool = True,
) -> Any:
    return sync_decision(
        status=status,
        reason=reason,
        current_state=current,
        poll_count=polls,
        reads=reads,
        previous=previous or {},
        submission_open=open_,
    )


def test_status_sync_decision_live() -> None:
    d = _decide([ItemRead("A", "live", "B01")])
    assert (d.marketplace_state, d.event, d.submission_to, d.next_in, d.counted) == (
        "live",
        "sync",
        "live",
        DAILY,
        False,
    )
    assert d.stamp_live and d.listing_to is None


def test_status_sync_decision_half_live() -> None:
    reads = [
        ItemRead("P", "processing", parent=True),
        ItemRead("A", "live"),
        ItemRead("B", "processing"),
    ]
    d = _decide(reads)
    assert d.marketplace_state == "partially_live" and d.submission_to is None


def test_status_sync_decision_rejected() -> None:
    d = _decide([ItemRead("A", "rejected")])
    assert (d.listing_to, d.reason, d.event, d.submission_to) == (
        "failed",
        "marketplace_rejected",
        "marketplace_rejected",
        "rejected",
    )


def _read_error(code: ErrorCode) -> ErrorItem:
    return ErrorItem(
        field="listing",
        error_code=code,
        severity=Severity.ERROR,
        message="The marketplace refused this listing.",
        source=ErrorSource.AMAZON_ADAPTER,
        retryable=False,
    )


def test_status_sync_decision_permission_needs_the_marketplace() -> None:
    """SI11 T18: an account-permission read error is a marketplace step, never a rejection."""
    error = _read_error(ErrorCode.ACCOUNT_PERMISSION_DENIED)
    d = _decide([ItemRead("A", "rejected", errors=(error,))])
    assert (d.listing_to, d.reason, d.event, d.submission_to) == (
        "blocked",
        "marketplace_action_required",
        "marketplace_action_required",
        "rejected",
    )


def test_status_sync_decision_invalid_attribute_stays_rejected() -> None:
    error = _read_error(ErrorCode.VALUE_NOT_ALLOWED)
    d = _decide([ItemRead("A", "rejected", errors=(error,))])
    assert (d.listing_to, d.event) == ("failed", "marketplace_rejected")


@pytest.mark.parametrize("state", ["inactive", None])
def test_status_sync_decision_inactive_or_removed(state: str | None) -> None:
    d = _decide([ItemRead("A", state)], previous={"A": "live"}, current="live")
    assert (d.listing_to, d.reason, d.event) == (
        "blocked",
        "marketplace_action_required",
        "marketplace_action_required",
    )


def test_status_sync_decision_processing_counts() -> None:
    d = _decide([ItemRead("A", "processing")], polls=3)
    assert (d.counted, d.poll_count, d.next_in, d.event) == (True, 4, timedelta(hours=2), None)


def test_status_sync_decision_unseen_stays_processing() -> None:
    d = _decide([ItemRead("A", None)])
    assert d.marketplace_state == "processing" and d.listing_to is None


def test_status_sync_decision_ninth_processing_exhausted() -> None:
    d = _decide([ItemRead("A", "processing")], polls=MAX_POLLS - 1)
    assert (d.event, d.listing_to, d.reason, d.next_in, d.submission_to) == (
        "sync_exhausted",
        "blocked",
        "marketplace_action_required",
        None,
        "error",
    )


def test_status_sync_decision_live_daily_uncounted() -> None:
    d = _decide([ItemRead("A", "live")], current="live", polls=2, open_=False)
    assert (d.event, d.counted, d.poll_count, d.next_in, d.submission_to) == (
        None,
        False,
        2,
        DAILY,
        None,
    )


def test_status_sync_decision_partial_listing_items_only() -> None:
    d = _decide([ItemRead("A", "live")], status="failed", reason="publish_partial")
    assert d.listing_to is None and d.event is None and d.marketplace_state == "live"
    d = _decide([ItemRead("A", "processing")], status="failed", reason="publish_partial")
    assert d.listing_to is None and d.counted


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("publishing", None),
        ("blocked", "marketplace_action_required"),
        ("failed", "publish_failed"),
    ],
)
def test_status_sync_decision_skips_other_statuses(status: str, reason: str | None) -> None:
    d = _decide([ItemRead("A", "live")], status=status, reason=reason)
    assert d.marketplace_state is None and d.listing_to is None


@given(st.integers(0, 50), st.sampled_from(["processing", "pending_review", None]))
def test_count_never_exceeds_9(polls: int, state: str | None) -> None:
    d = _decide([ItemRead("A", state)], polls=min(polls, MAX_POLLS - 1))
    assert d.poll_count <= MAX_POLLS


# ---- SI9 T6 (AC4, AC5): on the marketplace, not buyable ----


def _nb(sku: str = "S1", **over: Any) -> ItemRead:
    return ItemRead(sku, "inactive", external_id="B0X", not_buyable=True, **over)


def test_not_buyable_first_read_stays_published() -> None:
    d = _decide([_nb()], current="processing", polls=0)
    assert (d.marketplace_state, d.event, d.listing_to, d.submission_to) == (
        "inactive",
        "sync",
        None,
        None,
    )
    assert (d.counted, d.poll_count, d.next_in, d.not_buyable) == (True, 1, next_slot(1), True)


def test_not_buyable_same_state_no_event() -> None:
    d = _decide([_nb()], current="inactive", polls=3)
    assert d.event is None and d.listing_to is None
    assert (d.counted, d.poll_count) == (True, 4)


def test_not_buyable_ninth_poll_goes_daily() -> None:
    d = _decide([_nb()], current="inactive", polls=MAX_POLLS - 1)
    assert (d.counted, d.poll_count, d.next_in) == (True, MAX_POLLS, DAILY)
    assert d.event is None and d.listing_to is None


def test_not_buyable_after_nine_polls_daily_uncounted() -> None:
    d = _decide([_nb()], current="inactive", polls=MAX_POLLS)
    assert (d.counted, d.poll_count, d.next_in) == (False, MAX_POLLS, DAILY)
    assert d.listing_to is None and d.event is None


def test_mixed_not_buyable_and_plain_inactive_blocks() -> None:
    d = _decide([_nb("S1"), ItemRead("S2", "inactive")])
    assert (d.listing_to, d.reason) == ("blocked", "marketplace_action_required")
    assert not d.not_buyable


def test_not_buyable_child_and_processing_child_is_processing() -> None:
    d = _decide([_nb("S1"), ItemRead("S2", "processing")])
    assert (d.marketplace_state, d.counted, d.listing_to, d.not_buyable) == (
        "processing",
        True,
        None,
        False,
    )


def test_not_buyable_parent_and_live_child_is_live() -> None:
    d = _decide([_nb("P", parent=True), ItemRead("C", "live")])
    assert d.marketplace_state == "live" and d.stamp_live


def test_live_then_not_buyable_reads_inactive() -> None:
    d = _decide([_nb()], current="live", previous={"S1": "live"})
    assert (d.marketplace_state, d.event, d.listing_to, d.submission_to) == (
        "inactive",
        "sync",
        None,
        None,
    )


def test_partial_with_not_buyable_read_keeps_partial_branch() -> None:
    d = _decide([_nb()], status="failed", reason="publish_partial", polls=2)
    assert (d.marketplace_state, d.counted, d.poll_count, d.listing_to) == (
        "inactive",
        True,
        3,
        None,
    )
    assert not d.not_buyable


@pytest.mark.parametrize("read", [ItemRead("S1", "inactive"), ItemRead("S1", "removed")])
def test_plain_inactive_or_removed_still_blocks(read: ItemRead) -> None:
    d = _decide([read])
    assert (d.listing_to, d.reason, d.submission_to) == (
        "blocked",
        "marketplace_action_required",
        "error",
    )


@pytest.mark.parametrize("current", ["inactive", "live"])
def test_waiting_read_after_nine_polls_exhausts_within_check(current: str) -> None:
    # a not-buyable (or later live) listing parked at 9 that then reads processing
    d = _decide(
        [ItemRead("S1", "processing")], current=current, polls=MAX_POLLS, previous={"S1": current}
    )
    assert (d.event, d.listing_to, d.poll_count) == ("sync_exhausted", "blocked", MAX_POLLS)


def test_partial_after_nine_polls_stays_within_check() -> None:
    d = _decide(
        [ItemRead("S1", "processing")], status="failed", reason="publish_partial", polls=MAX_POLLS
    )
    assert d.poll_count <= MAX_POLLS


def test_daily_slot_is_spread_over_an_hour() -> None:
    """V1 hardening #8: a daily (or longer) slot gets up to one hour of jitter; the short polls
    after a publish keep their exact times."""
    from datetime import timedelta

    from app.services.status_sync import SYNC_JITTER, spread

    assert timedelta(hours=1) == SYNC_JITTER
    assert spread(DAILY, 0.0) == DAILY
    assert spread(DAILY, 0.5) == DAILY + timedelta(minutes=30)
    assert spread(timedelta(minutes=2), 0.9) == timedelta(minutes=2)
    for _ in range(50):
        assert DAILY <= spread(DAILY) < DAILY + SYNC_JITTER
    with pytest.raises(ValueError):
        spread(DAILY, 1.0)


def test_only_a_full_read_without_an_error_clears_a_marketplace_problem() -> None:
    found = ItemRead("A", "live")
    assert _shows_no_error([found])
    assert not _shows_no_error([])  # nothing was read
    assert not _shows_no_error([found, ItemRead("B", None)])  # one SKU is unknown there


# ---- V2 T44: a field error keeps the marketplace from selling it ----


def _fe(sku: str = "S1", state: str = "processing", **over: Any) -> ItemRead:
    """An item with an ERROR on a field and not sold (`partially_live` at the adapter; the job
    hands it over as `processing` with `not_buyable`)."""
    return ItemRead(sku, state, external_id="B0X", not_buyable=True, **over)


@pytest.mark.parametrize("external_id", ["B0X", None])
def test_field_error_not_sold_reads_inactive_and_keeps_syncing(external_id: str | None) -> None:
    d = _decide([ItemRead("S1", "processing", external_id=external_id, not_buyable=True)])
    assert (d.marketplace_state, d.items["S1"], d.event, d.listing_to, d.submission_to) == (
        "inactive",
        "inactive",
        "sync",
        None,
        None,
    )
    assert (d.counted, d.poll_count, d.next_in, d.not_buyable) == (True, 1, next_slot(1), True)


@pytest.mark.parametrize("polls", [MAX_POLLS - 1, MAX_POLLS])
def test_field_error_not_sold_is_never_exhausted(polls: int) -> None:
    d = _decide([_fe()], current="live", previous={"S1": "live"}, polls=polls)
    assert (d.marketplace_state, d.event, d.listing_to) == ("inactive", "sync", None)
    assert (d.poll_count, d.next_in) == (MAX_POLLS, DAILY)


@pytest.mark.parametrize(
    ("other", "state"),
    [
        (ItemRead("S2", "inactive"), "inactive"),
        (ItemRead("S2", None), "removed"),
        (ItemRead("S2", "rejected"), "rejected"),
    ],
)
def test_field_error_child_beside_a_stopped_child_keeps_syncing(
    other: ItemRead, state: str
) -> None:
    """Such a family waited (`processing`) before; it must not stop or be sent again by itself."""
    d = _decide([_fe("S1"), other], previous={"S2": "live"})
    assert (d.marketplace_state, d.listing_to, d.submission_to) == ("inactive", None, None)
    assert d.next_in is not None and d.not_buyable
    assert d.items == {"S1": "inactive", "S2": state}


def test_field_error_child_beside_a_waiting_or_live_child() -> None:
    waiting = _decide([_fe("S1"), ItemRead("S2", "processing")], polls=2)
    assert (waiting.marketplace_state, waiting.poll_count, waiting.not_buyable) == (
        "processing",
        3,
        False,
    )
    live = _decide([_fe("S1"), ItemRead("S2", "live")])
    assert (live.marketplace_state, live.next_in) == ("partially_live", DAILY)


def test_field_error_on_a_partly_sent_listing_is_as_before() -> None:
    """`failed/publish_partial`: a new marketplace state would allow the same version again."""
    d = _decide([_fe()], status="failed", reason="publish_partial", current="processing", polls=2)
    assert (d.marketplace_state, d.items["S1"], d.counted, d.poll_count) == (
        "processing",
        "processing",
        True,
        3,
    )
    assert d.listing_to is None and not d.not_buyable


# ---- V2 week 2, T40: which listings the daily check goes on for ----


def _state(status: str, reason: str | None = None, **kw: Any) -> Any:
    base: dict[str, Any] = {
        "status": status,
        "status_reason": reason,
        "live_confirmed_at": datetime(2026, 12, 1, tzinfo=UTC),
        "paused_at": None,
        "archived_at": None,
    }
    return SimpleNamespace(**{**base, **kw})


@pytest.mark.parametrize(
    ("listing", "expected"),
    [
        (_state("needs_review"), True),  # edited after it went live
        (_state("validated"), True),
        (_state("approved"), True),
        (_state("generating"), True),
        (_state("blocked", "marketplace_action_required"), True),
        (_state("blocked", "validation_errors"), True),
        (_state("failed", "marketplace_rejected"), True),
        (_state("failed", "publish_failed"), True),
        # these have their own reads, or a publish owns the listing
        (_state("published"), False),
        (_state("publishing"), False),
        (_state("failed", "publish_partial"), False),
        # never on the marketplace, or the seller stopped it
        (_state("needs_review", live_confirmed_at=None), False),
        (_state("needs_review", paused_at=datetime(2026, 12, 2, tzinfo=UTC)), False),
        (_state("needs_review", archived_at=datetime(2026, 12, 2, tzinfo=UTC)), False),
    ],
)
def test_watched(listing: Any, expected: bool) -> None:
    assert watched(listing) is expected


# ---- V2 week 2, T40: a watched read closes what Amazon no longer says, and opens nothing ----

V1, V2 = uuid.uuid4(), uuid.uuid4()


def _amazon(severity: Severity) -> ErrorItem:
    return ErrorItem(
        field="attributes.color",
        error_code=ErrorCode.VALUE_NOT_ALLOWED,
        severity=severity,
        message="m",
        source=ErrorSource.AMAZON_ADAPTER,
        retryable=False,
    )


class _CloseOnly:
    """Only closes, so opening or repeating a row would raise. One open health-scan row says that
    the marketplace names an error (C02), and one is about another check."""

    def __init__(self) -> None:
        self.closed: list[tuple[Any, ...]] = []
        self.scan_rows = [
            SimpleNamespace(id=n, severity="error", dedupe_key=f"health|listing|X|sku:A|check:{n}")
            for n in ("C02", "C05")
        ]
        self.scan_closed: list[tuple[str, str]] = []

    async def open_for_source(self, listing_ids: Any, source: str) -> list[Any]:
        assert source == "health"
        return self.scan_rows

    async def open_live_severities(self, listing_id: Any, sources: Any) -> set[str]:
        assert tuple(sources) == ("amazon_adapter",)
        return set()

    async def close_open(self, issue_id: str, resolution: str) -> bool:
        self.scan_closed.append((issue_id, resolution))
        return True

    async def close_missing(self, *args: Any, **kw: Any) -> int:
        self.closed.append((args, kw))
        return 1


@pytest.mark.parametrize(
    ("reads", "current", "closes"),
    [
        ([ItemRead("A", "live", fields=("attributes.color",))], V1, True),
        # a warning stays open: Amazon still says it
        ([ItemRead("A", "live", errors=(_amazon(Severity.WARNING),))], V1, True),
        # the seller is editing: Amazon shows the older copy, not this draft
        ([ItemRead("A", "live")], V2, False),
        ([ItemRead("A", "live", errors=(_amazon(Severity.ERROR),))], V1, False),
        ([ItemRead("A", "live"), ItemRead("B", None)], V1, False),  # one size not found
        ([ItemRead("A", "live"), ItemRead("B", "inactive")], V1, False),
        ([ItemRead("P", "processing", parent=True), ItemRead("A", "live")], V1, True),
        ([], V1, False),
    ],
)
@pytest.mark.parametrize("live", [V1, V2, None])
async def test_a_watched_read_only_closes_amazon_rows_when_all_is_good(
    reads: list[ItemRead], current: uuid.UUID, closes: bool, live: uuid.UUID | None
) -> None:
    listing = _state(
        "failed",
        "marketplace_rejected",
        id=uuid.uuid4(),
        marketplace="amazon",
        current_version_id=current,
        published_version_id=V1,
        live_version_id=live,
        last_published_at=None,
        next_sync_at=None,
    )

    class _Listings:
        async def get_for_update(self, listing_id: Any) -> Any:
            return listing

        async def set_columns(self, listing_id: Any, **values: Any) -> bool:
            return True

    issues = _CloseOnly()
    uow: Any = SimpleNamespace(listings=_Listings(), listing_issues=issues)
    assert await apply_watch(uow, listing.id, WatchMark.of(listing), reads) is True
    # sent and accepted for a check, then refused: the good copy Amazon shows is the older version
    assert bool(issues.closed) is (closes and live == V1)
    # as after a normal sync: a scan's row about the marketplace's errors is over too
    assert issues.scan_closed == ([("C02", "marketplace_cleared")] if issues.closed else [])
    for (listing_id, source, keep, resolution), kw in issues.closed:
        assert (listing_id, source, resolution) == (
            listing.id,
            "amazon_adapter",
            "marketplace_cleared",
        )
        assert kw["field_paths"] == sorted(
            {"listing"} | {f for r in reads for f in (*r.fields, *(e.field for e in r.errors))}
        )
        warned = [e for r in reads for e in r.errors]
        assert keep == [dedupe_key("amazon_adapter", e) for e in warned]


# ---- V2 week 2, T41: a read that did not find a size proves nothing about Amazon's errors ----


@pytest.mark.parametrize(
    ("states", "closes"), [(["live", "live"], True), (["live", None], False), ([None], False)]
)
async def test_a_not_found_read_closes_no_amazon_row(
    monkeypatch: pytest.MonkeyPatch, states: list[str | None], closes: bool
) -> None:
    asked: list[bool] = []

    async def issues(*args: Any, close: bool) -> None:
        asked.append(close)

    async def nothing(*args: Any, **kw: Any) -> None:
        return None

    for name in ("_settle", "_category_signal", "close_marketplace_row"):
        monkeypatch.setattr(sso, name, nothing)
    monkeypatch.setattr(sso, "_sync_read_issues", issues)
    listing = _state(
        "published",
        id=uuid.uuid4(),
        marketplace="amazon",
        marketplace_state="live",
        sync_poll_count=0,
        published_version_id=V1,
        approved_version_id=V1,
        live_version_id=V1,
        live_url="https://www.amazon.in/dp/B000000001",
        external_id="B000000001",
    )

    class _Repo:
        async def get_for_update(self, listing_id: Any) -> Any:
            return listing

        async def for_listing(self, listing_id: Any) -> list[Any]:
            return []

        async def open_for_listing(self, listing_id: Any) -> None:
            return None

        async def set_columns(self, listing_id: Any, **values: Any) -> bool:
            return True

        async def move(self, *args: Any, **kw: Any) -> None:
            return None

    repo = _Repo()
    uow: Any = SimpleNamespace(
        listings=repo, listing_items=repo, submissions=repo, listing_issues=repo
    )
    reads = [ItemRead(f"S{i}", state) for i, state in enumerate(states)]
    await sso.apply_sync(uow, uuid.uuid4(), listing.id, reads)
    assert asked == [closes]
