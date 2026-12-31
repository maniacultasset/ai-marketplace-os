"""S21 T20 (AC10; D7; CP5; DATABASE.md :756, :764, :770): the pure status-sync rules."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.services import status_sync_outcome as sso
from app.services.issues import dedupe_key
from app.services.monitoring.inbox import NOT_SHOWN_AFTER
from app.services.status_sync import (
    DAILY,
    GONE_AFTER,
    GONE_RECHECK,
    MAX_POLLS,
    ItemRead,
    aggregate,
    next_slot,
    only_parent_refused,
    spread,
    stopped,
    sync_decision,
    waits_for_second_look,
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
    missing_for: dict[str, timedelta] | None = None,
    **family: Any,
) -> Any:
    return sync_decision(
        status=status,
        reason=reason,
        current_state=current,
        poll_count=polls,
        reads=reads,
        previous=previous or {},
        submission_open=open_,
        missing_for=missing_for or {},
        **family,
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


def test_status_sync_decision_inactive() -> None:
    d = _decide([ItemRead("A", "inactive")], previous={"A": "live"}, current="live")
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


@pytest.mark.parametrize("state", ["processing", "pending_review", None])
@pytest.mark.parametrize("polls", [MAX_POLLS - 1, MAX_POLLS])
def test_status_sync_decision_ninth_wait_is_read_once_a_day(state: Any, polls: int) -> None:
    """Amazon said nothing against it, so nothing is asked and the send stays accepted."""
    d = _decide([ItemRead("A", state)], current=state or "processing", polls=polls)
    assert (d.event, d.listing_to, d.reason, d.submission_to) == (None, None, None, None)
    assert (d.marketplace_state, d.poll_count, d.next_in) == (
        state or "processing",
        MAX_POLLS,
        DAILY,
    )


def test_status_sync_decision_a_late_live_read_makes_it_live() -> None:
    d = _decide([ItemRead("A", "live")], current="processing", polls=MAX_POLLS)
    assert (d.event, d.marketplace_state, d.submission_to) == ("sync", "live", "live")
    assert (d.stamp_live, d.next_in) == (True, DAILY)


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
def test_waiting_read_after_nine_polls_waits_within_check(current: str) -> None:
    # a not-buyable (or later live) listing parked at 9 that then reads processing
    d = _decide(
        [ItemRead("S1", "processing")], current=current, polls=MAX_POLLS, previous={"S1": current}
    )
    assert (d.event, d.listing_to, d.poll_count, d.next_in) == ("sync", None, MAX_POLLS, DAILY)


def test_partial_after_nine_polls_stays_within_check() -> None:
    d = _decide(
        [ItemRead("S1", "processing")], status="failed", reason="publish_partial", polls=MAX_POLLS
    )
    assert (d.poll_count, d.next_in) == (MAX_POLLS, DAILY)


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
    barcode = SimpleNamespace(id=uuid.uuid4(), field_path="facts.identifier", dedupe_key="b")
    ended: list[Any] = []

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

        async def open_errors(self, *args: Any, **kw: Any) -> list[Any]:
            return [barcode]

        async def close_open(self, issue_id: Any, resolution: str) -> bool:
            ended.append((issue_id, resolution))
            return True

    repo = _Repo()
    uow: Any = SimpleNamespace(
        listings=repo, listing_items=repo, submissions=repo, listing_issues=repo
    )
    reads = [ItemRead(f"S{i}", state) for i, state in enumerate(states)]
    await sso.apply_sync(uow, uuid.uuid4(), listing.id, reads)
    assert asked == [closes]
    assert ended == ([(barcode.id, "marketplace_cleared")] if closes else [])


# ---- a live listing the marketplace does not find is looked for twice before it stops ----

LATER = GONE_RECHECK + timedelta(minutes=1)
BLOCKED = ("blocked", "marketplace_action_required", "marketplace_action_required")


def _held(d: Any, *, current: str = "live", polls: int = 0) -> None:
    """Nothing of the listing moves; only its items and the next look are written."""
    assert (d.listing_to, d.event, d.reason, d.submission_to) == (None, None, None, None)
    assert (d.marketplace_state, d.poll_count, d.counted, d.stamp_live) == (
        current,
        polls,
        False,
        False,
    )


def test_the_second_look_comes_within_the_planned_gaps() -> None:
    assert timedelta(hours=3) < GONE_AFTER < GONE_RECHECK < DAILY
    assert GONE_RECHECK in [next_slot(n) for n in range(MAX_POLLS)]


@pytest.mark.parametrize("polls", [0, 3, MAX_POLLS])
def test_one_not_found_does_not_stop_a_live_listing(polls: int) -> None:
    d = _decide([ItemRead("A", None)], previous={"A": "live"}, current="live", polls=polls)
    _held(d, polls=polls)
    assert d.items == {"A": "removed"}  # the item remembers the first miss, and when
    assert d.next_in == GONE_RECHECK


@pytest.mark.parametrize(
    ("ago", "left"), [(timedelta(minutes=5), 355), (GONE_AFTER - timedelta(seconds=1), 61)]
)
def test_a_look_soon_after_the_first_is_not_the_second_one(ago: timedelta, left: int) -> None:
    """Somebody pressed Check status now: the planned second look keeps its time."""
    d = _decide(
        [ItemRead("A", None)], previous={"A": "removed"}, current="live", missing_for={"A": ago}
    )
    _held(d)
    assert d.items == {"A": "removed"}
    assert timedelta(minutes=left - 1) < d.next_in <= timedelta(minutes=left)


@pytest.mark.parametrize("ago", [GONE_AFTER, LATER, timedelta(days=3)])
def test_the_second_not_found_ends_as_before(ago: timedelta) -> None:
    d = _decide(
        [ItemRead("A", None)], previous={"A": "removed"}, current="live", missing_for={"A": ago}
    )
    assert (d.listing_to, d.reason, d.event) == BLOCKED
    assert (d.marketplace_state, d.items, d.submission_to) == ("removed", {"A": "removed"}, "error")
    assert d.next_in is None


def test_found_again_at_the_second_look_is_live_with_no_event() -> None:
    d = _decide([ItemRead("A", "live")], previous={"A": "removed"}, current="live", open_=False)
    assert (d.marketplace_state, d.items["A"], d.event, d.listing_to) == (
        "live",
        "live",
        None,
        None,
    )
    assert d.next_in == DAILY
    # and a later miss is a first one again
    _held(_decide([ItemRead("A", None)], previous=dict(d.items), current="live"))


def test_an_item_never_seen_live_waits_as_before() -> None:
    d = _decide([ItemRead("A", None)], previous={"A": "processing"}, polls=2)
    assert (d.marketplace_state, d.counted, d.poll_count, d.items["A"]) == (
        "processing",
        True,
        3,
        "processing",
    )


# families: P is the parent, which is never sold


def _family(**states: str | None) -> list[ItemRead]:
    return [ItemRead("P", "processing", parent=True), *(ItemRead(k, v) for k, v in states.items())]


def test_one_size_missing_beside_a_live_one_is_as_before() -> None:
    d = _decide(_family(S=None, M="live"), previous={"S": "live", "M": "live"}, current="live")
    assert (d.marketplace_state, d.items["S"], d.listing_to, d.next_in, d.event) == (
        "partially_live",
        "removed",
        None,
        DAILY,
        "sync",
    )
    again = _decide(
        _family(S=None, M="live"),
        previous={"S": "removed", "M": "live"},
        current="partially_live",
        missing_for={"S": timedelta(days=1)},
    )
    assert (again.marketplace_state, again.items["S"]) == ("partially_live", "processing")


def test_all_sizes_missing_wait_and_then_stop() -> None:
    first = _decide(_family(S=None, M=None), previous={"S": "live", "M": "live"}, current="live")
    _held(first)
    assert (first.items["S"], first.items["M"]) == ("removed", "removed")
    second = _decide(
        _family(S=None, M=None),
        previous=dict(first.items),
        current="live",
        missing_for={"S": LATER, "M": LATER},
    )
    assert (second.listing_to, second.reason, second.event) == BLOCKED
    assert second.marketplace_state == "removed"


def test_the_last_size_to_go_missing_is_as_before() -> None:
    """One size went missing beside a live one, days later the live one too: the counted polls go
    on, and they never end by that one miss."""
    ask: dict[str, Any] = {
        "previous": {"S": "removed", "M": "live"},
        "current": "partially_live",
        "missing_for": {"S": timedelta(days=1)},
    }
    for polls, count in ((2, 3), (MAX_POLLS, MAX_POLLS)):
        d = _decide(_family(S=None, M=None), polls=polls, **ask)
        assert (d.marketplace_state, d.items["S"], d.items["M"]) == (
            "processing",
            "processing",
            "removed",
        )
        assert (d.listing_to, d.counted, d.poll_count) == (None, True, count)
        assert d.submission_to is None


def test_one_size_found_at_the_second_look_keeps_the_listing() -> None:
    d = _decide(
        _family(S=None, M="live"),
        previous={"S": "removed", "M": "removed"},
        current="live",
        missing_for={"S": LATER},
    )
    assert (d.marketplace_state, d.listing_to, d.items["S"], d.items["M"]) == (
        "partially_live",
        None,
        "removed",
        "live",
    )


@pytest.mark.parametrize(
    ("other", "end"),
    [
        (_nb("M"), ("blocked", "inactive")),
        (ItemRead("M", "inactive"), ("blocked", "inactive")),
        (ItemRead("M", "rejected"), ("failed", "rejected")),
    ],
)
def test_a_missing_size_beside_one_that_is_not_sold(other: ItemRead, end: tuple[str, str]) -> None:
    """The missing size is what would stop the listing, so it gets its second look; the end is the
    one of before."""
    reads = [ItemRead("S", None), other]
    was = {"S": "live", "M": str(other.state)}
    first = _decide(reads, previous=was, current="partially_live")
    _held(first, current="partially_live")
    assert first.items == {"S": "removed", "M": other.state}
    second = _decide(
        reads, previous=dict(first.items), current="partially_live", missing_for={"S": LATER}
    )
    assert (second.listing_to, second.marketplace_state) == end


@pytest.mark.parametrize("other", ["inactive", "rejected"])
def test_every_size_missing_at_the_second_look_ends_removed_soon(other: str) -> None:
    """One size missing, the other not for sale, then both missing: at most one more look for the
    size that went missing last, never the days of counted polls."""
    reads, previous = _family(S=None, M=None), {"S": "removed", "M": other}
    second = _decide(reads, previous=previous, current="partially_live", missing_for={"S": LATER})
    _held(second, current="partially_live")
    assert (second.items["S"], second.items["M"]) == ("removed", "removed")
    assert second.next_in == GONE_RECHECK
    third = _decide(
        reads,
        previous=dict(second.items),
        current="partially_live",
        missing_for={"S": 2 * LATER, "M": LATER},
    )
    assert (third.listing_to, third.event, third.reason) == BLOCKED
    assert third.marketplace_state == "removed"


def test_a_size_still_worked_on_never_stops_by_one_miss() -> None:
    """The counted reads go on, once a day after the ninth."""
    reads = [ItemRead("S", None), ItemRead("M", "processing")]
    previous = {"S": "live", "M": "processing"}
    for polls, count in ((2, 3), (MAX_POLLS, MAX_POLLS)):
        d = _decide(reads, previous=previous, current="partially_live", polls=polls)
        assert (d.marketplace_state, d.poll_count, d.listing_to) == ("processing", count, None)
        assert d.submission_to is None
        assert d.next_in == (next_slot(count) or DAILY)


def test_a_size_gone_long_ago_changes_nothing_for_the_others() -> None:
    """It waits (`processing`) from its second miss on, as before: a sibling that is out of stock
    or refused later stops nothing by it."""
    for other in (_nb("M"), ItemRead("M", "rejected")):
        d = _decide(
            [ItemRead("S", None), other],
            previous={"S": "removed", "M": "live"},
            current="partially_live",
            missing_for={"S": timedelta(days=1)},
        )
        assert (d.marketplace_state, d.items["S"], d.listing_to) == (
            "processing",
            "processing",
            None,
        )


def test_a_partly_sent_listing_has_no_second_look() -> None:
    d = _decide(
        [ItemRead("A", None)],
        status="failed",
        reason="publish_partial",
        previous={"A": "live"},
        current="live",
    )
    assert (d.marketplace_state, d.counted, d.listing_to) == ("processing", True, None)


_STATE = st.sampled_from(["live", "removed", "inactive", "rejected", "processing"])
_READ = st.sampled_from(["live", "inactive", "rejected", "processing", None])


@given(
    st.lists(st.tuples(_STATE, _READ), min_size=1, max_size=4),
    st.sampled_from(["live", "partially_live", "processing", "inactive"]),
    st.integers(0, MAX_POLLS),
    st.integers(0, 72),
)
def test_a_first_miss_only_ever_defers_a_stop(
    sizes: list[tuple[str, str | None]], current: str, polls: int, hours: int
) -> None:
    """Whatever the family: a listing that is kept keeps its state, and one whose misses are all
    confirmed, or that misses nothing, is never kept."""
    reads = [ItemRead(str(n), read) for n, (_before, read) in enumerate(sizes)]
    previous = {str(n): before for n, (before, _read) in enumerate(sizes)}
    ages = {k: timedelta(hours=hours) for k, v in previous.items() if v == "removed"}
    d = _decide(reads, previous=previous, current=current, polls=polls, missing_for=ages)
    if not d.held:
        return
    _held(d, current=current, polls=polls)
    assert timedelta(0) < d.next_in <= GONE_RECHECK
    missing = [r.seller_sku for r in reads if r.state is None]
    assert any(ages.get(k, timedelta(0)) < GONE_AFTER for k in missing)
    assert "live" not in [r.state for r in reads]


def _first_stop(
    sizes: list[list[str | None]], polls: int, *, second_look: bool, current: str = "live"
) -> int | None:
    """The read that ends a listing whose sizes were live, over a history of reads at the planned
    times. What the hooks read from the stored rows must say the same as the decision."""
    previous = {str(n): "live" for n in range(len(sizes[0]))}
    since: dict[str, timedelta] = {}
    clock = timedelta(0)
    for at, states in enumerate(sizes):
        ages = {k: clock - since[k] for k, v in previous.items() if v == "removed"}
        if not second_look:
            ages = dict.fromkeys(previous, GONE_AFTER)
            previous = {k: v if v != "removed" else "processing" for k, v in previous.items()}
        d = _decide(
            [ItemRead(str(n), state) for n, state in enumerate(states)],
            previous=previous,
            current=current,
            polls=polls,
            missing_for=ages,
        )
        if d.held and not second_look:
            return at  # the rule of before stops here
        if d.listing_to is not None:
            return at
        since |= {k: clock for k, v in d.items.items() if v != previous[k]}
        current, previous, polls = d.marketplace_state, dict(d.items), d.poll_count
        if second_look:
            rows = [
                SimpleNamespace(item_role="child", marketplace_state=v) for v in previous.values()
            ]
            listing = SimpleNamespace(status="published", marketplace_state=current)
            assert waits_for_second_look(listing, rows) is d.held
        clock += d.next_in
    return None


@given(
    st.integers(1, 3).flatmap(
        lambda n: st.lists(st.lists(_READ, min_size=n, max_size=n), min_size=1, max_size=6)
    ),
    st.integers(0, MAX_POLLS),
    st.sampled_from(["live", "processing"]),  # processing: just sent again
)
def test_no_history_stops_a_listing_sooner_than_before(
    sizes: list[list[str | None]], polls: int, start: str
) -> None:
    before = _first_stop(sizes, polls, second_look=False, current=start)
    now = _first_stop(sizes, polls, second_look=True, current=start)
    assert now is None or (before is not None and before <= now)


@pytest.mark.parametrize(
    ("status", "state", "items", "waits"),
    [
        ("published", "live", ["removed"], True),
        ("published", "partially_live", ["removed", "inactive"], True),
        ("published", "processing", ["removed"], True),
        ("published", "partially_live", ["removed", "live"], False),
        ("published", "processing", ["removed", "processing"], False),
        ("published", "live", ["live"], False),
        ("published", "live", [], False),
        ("blocked", "removed", ["removed"], False),
        ("failed", "live", ["removed"], False),
    ],
)
def test_which_listing_waits_for_its_second_look(
    status: str, state: str, items: list[str], waits: bool
) -> None:
    rows = [SimpleNamespace(item_role="parent", marketplace_state="live")] if len(items) > 1 else []
    rows += [SimpleNamespace(item_role="child", marketplace_state=i) for i in items]
    listing = SimpleNamespace(status=status, marketplace_state=state)
    assert waits_for_second_look(listing, rows) is waits


class _Store:
    """One listing and its items; the writes of a sync, in order."""

    def __init__(self, state: str, changed: datetime | None, now: datetime) -> None:
        self.listing = _state(
            "published",
            id=uuid.uuid4(),
            marketplace="amazon",
            marketplace_state="live",
            sync_poll_count=1,
            published_version_id=V1,
            approved_version_id=V1,
            live_version_id=V1,
            live_url="https://www.amazon.in/dp/B000000001",
            external_id="B000000001",
        )
        self.item = SimpleNamespace(
            id=uuid.uuid4(),
            seller_sku="A",
            item_role="standalone",
            marketplace_state=state,
            state_changed_at=changed,
            external_id="B000000001",
            live_url="https://www.amazon.in/dp/B000000001",
        )
        self.now = now
        self.moves: list[dict[str, Any]] = []
        self.columns: list[dict[str, Any]] = []
        self.items_written: list[dict[str, Any]] = []

    async def get_for_update(self, listing_id: Any) -> Any:
        return self.listing

    async def for_listing(self, listing_id: Any) -> list[Any]:
        return [self.item]

    async def open_for_listing(self, listing_id: Any) -> None:
        return None

    async def db_now(self) -> datetime:
        return self.now

    async def write_state(self, item_id: Any, **values: Any) -> None:
        self.items_written.append(values)

    async def set_columns(self, listing_id: Any, **values: Any) -> bool:
        self.columns.append(values)
        return True

    async def move(self, listing: Any, **values: Any) -> None:
        self.moves.append(values)


@pytest.mark.parametrize(
    ("state", "ago", "stops"),
    [
        ("live", None, False),
        ("removed", timedelta(minutes=10), False),
        ("removed", LATER, True),
    ],
)
async def test_the_sync_reads_the_first_miss_from_the_item(
    monkeypatch: pytest.MonkeyPatch, state: str, ago: timedelta | None, stops: bool
) -> None:
    """The database's clock on both sides; a second miss does not move the time of the first."""

    async def nothing(*args: Any, **kw: Any) -> None:
        return None

    for name in ("_settle", "_category_signal", "close_marketplace_row", "_sync_read_issues"):
        monkeypatch.setattr(sso, name, nothing)
    now = datetime(2020, 1, 1, tzinfo=UTC)  # not the clock of this machine
    store = _Store(state, None if ago is None else now - ago, now)
    uow: Any = SimpleNamespace(
        listings=store, listing_items=store, submissions=store, job_runs=store
    )
    await sso.apply_sync(uow, uuid.uuid4(), store.listing.id, [ItemRead("A", None)])
    (item,) = store.items_written
    assert item.get("marketplace_state") == (None if state == "removed" else "removed")
    if stops:
        (move,) = store.moves
        assert (move["to"], move["event"], move["columns"]["marketplace_state"]) == (
            "blocked",
            "marketplace_action_required",
            "removed",
        )
        assert store.columns == []
        return
    assert store.moves == []
    (columns,) = store.columns
    assert columns.pop("event") is None
    columns.pop("job_id")
    assert set(columns) == {"last_synced_at", "sync_poll_count", "next_sync_at"}
    assert timedelta(0) < columns["next_sync_at"].offset <= GONE_RECHECK


# ---- a family: a size that was never made, a main item that is refused ----


def _style(parent: str | None, *sizes: str | None, **main: Any) -> list[ItemRead]:
    names = ("A", "B", "C")
    return [
        ItemRead("P", parent, parent=True, **main),
        *(ItemRead(sku, state) for sku, state in zip(names, sizes, strict=False)),
    ]


@pytest.mark.parametrize("state", ["rejected", "not_submitted"])
def test_a_size_never_made_is_not_processing(state: str) -> None:
    reads = _style("processing", "processing", None)
    previous = {"P": "processing", "A": "processing", "B": state}
    now: dict[str, Any] = {"status": "failed", "reason": "publish_partial", "previous": previous}
    kept = _decide(reads, never_made={"B"}, **now)
    assert kept.items == {"P": "processing", "A": "processing", "B": state}
    today = _decide(reads, **now)  # an item the marketplace took: it may still show up
    assert today.items["B"] == "processing"
    # the listing itself reads the same either way: a new state would let the same version out
    for shown in (reads, _style("inactive", "inactive", None)):
        kept, today = _decide(shown, never_made={"B"}, **now), _decide(shown, **now)
        assert kept.marketplace_state == today.marketplace_state == "processing"


def test_a_size_never_made_that_is_shown_reads_as_it_is() -> None:
    d = _decide(_style("live", "live", "live"), previous={"B": "rejected"}, never_made={"B"})
    assert d.items["B"] == "live" and d.marketplace_state == "live"


REFUSED_MAIN: list[tuple[str, dict[str, Any]]] = [
    ("rejected", {}),
    ("processing", {"not_buyable": True}),
]


@pytest.mark.parametrize(("state", "main"), REFUSED_MAIN)
def test_a_refused_parent_waits_for_its_sizes(state: str, main: dict[str, Any]) -> None:
    for polls in range(3):
        d = _decide(_style(state, "processing", None, **main), polls=polls)
        assert (d.listing_to, d.marketplace_state, d.poll_count) == (None, "processing", polls + 1)


@pytest.mark.parametrize(("state", "main"), REFUSED_MAIN)
def test_a_refused_parent_is_told_after_an_hour_and_read_on(
    state: str, main: dict[str, Any]
) -> None:
    """Also when only the marketplace can lift the refusal: a size may still go on sale."""
    error = _read_error(ErrorCode.ACCOUNT_PERMISSION_DENIED)
    for errors in ((), (error,)):
        for polls in (3, 7, MAX_POLLS):
            reads = _style(state, "processing", None, errors=errors, **main)
            d = _decide(reads, polls=polls)
            assert (d.listing_to, d.submission_to, d.marketplace_state) == (None, None, "inactive")
            assert (d.event, d.next_in) == ("sync", next_slot(min(polls + 1, 9)) or DAILY)
            assert (d.items["A"], d.items["B"]) == ("processing", "processing")


@pytest.mark.parametrize(("state", "main"), REFUSED_MAIN)
def test_a_refused_parent_stays_told_when_the_reads_start_again(
    state: str, main: dict[str, Any]
) -> None:
    d = _decide(_style(state, "processing", "processing", **main), current="inactive", polls=0)
    assert (d.marketplace_state, d.event, d.listing_to) == ("inactive", None, None)
    sold = _decide(_style(state, "live", "processing", **main), current="inactive", polls=0)
    assert (sold.marketplace_state, sold.event) == ("partially_live", "sync")
    over = _decide(_style("processing", "processing", "processing"), current="inactive", polls=5)
    assert (over.marketplace_state, over.event) == ("processing", "sync")


@pytest.mark.parametrize("size", ["live", "inactive", "rejected"])
@pytest.mark.parametrize(("state", "main"), REFUSED_MAIN)
def test_a_refused_parent_adds_nothing_to_what_its_sizes_say(
    state: str, main: dict[str, Any], size: str
) -> None:
    sizes = (size, "processing" if size == "live" else size)
    with_it = _decide(_style(state, *sizes, **main), polls=5)
    without = _decide(_style("processing", *sizes), polls=5)
    assert (with_it.listing_to, with_it.marketplace_state, with_it.next_in) == (
        without.listing_to,
        without.marketplace_state,
        without.next_in,
    )


def test_a_parent_not_found_is_no_refusal() -> None:
    assert _decide(_style(None, "processing", None), polls=5).listing_to is None


@pytest.mark.parametrize(
    ("status", "state", "sizes", "alone"),
    [
        ("published", "inactive", ["processing", "processing"], True),
        ("published", "inactive", ["rejected", "processing"], True),  # one it never took waits too
        ("published", "inactive", ["inactive", "processing"], False),
        ("published", "processing", ["processing", "processing"], False),
        ("validated", "inactive", ["processing", "processing"], False),
    ],
)
def test_a_family_not_for_sale_for_its_main_item_alone(
    status: str, state: str, sizes: list[str], alone: bool
) -> None:
    listing = SimpleNamespace(status=status, marketplace_state=state)
    items = [
        SimpleNamespace(item_role="parent", marketplace_state="rejected"),
        *(
            SimpleNamespace(item_role="child", marketplace_state=one, live_confirmed_at=None)
            for one in sizes
        ),
    ]
    assert only_parent_refused(listing, items) is alone
    single = SimpleNamespace(item_role="standalone", marketplace_state="processing")
    assert not only_parent_refused(listing, [single])


def test_a_read_comes_a_day_after_the_send_never_just_before_it() -> None:
    """What was not shown for a day is told by the read at 24 hours, not the one 2 days later."""
    for rand in (0.0, 0.5, 0.999):
        slots = [spread(next_slot(n) or DAILY, rand) for n in range(8)]
        assert sum(slots, timedelta()) >= NOT_SHOWN_AFTER
        assert sum(slots, timedelta()) < NOT_SHOWN_AFTER + timedelta(hours=2)


# ---- an update of a listing on sale is confirmed when the marketplace shows it ----


def test_an_update_is_not_confirmed_while_the_old_text_is_shown() -> None:
    """Live and buyable, as it was before the update: read again soon, then once a day."""
    waits = _decide([ItemRead("A", "live")], update_waits=True)
    assert (waits.marketplace_state, waits.submission_to, waits.stamp_live) == ("live", None, False)
    assert waits.listing_to is None and waits.event == "sync"
    assert (waits.counted, waits.poll_count, waits.next_in) == (True, 1, timedelta(minutes=8))
    shown = _decide([ItemRead("A", "live")], current="live", polls=3)
    assert (shown.submission_to, shown.stamp_live, shown.next_in) == ("live", True, DAILY)


@pytest.mark.parametrize("polls", range(MAX_POLLS + 1))
def test_an_update_that_waits_is_read_at_least_once_a_day(polls: int) -> None:
    d = _decide([ItemRead("A", "live")], current="live", polls=polls, update_waits=True)
    assert d.poll_count == min(polls + 1, MAX_POLLS)
    assert d.next_in is not None and timedelta(0) < d.next_in <= DAILY


def test_an_update_that_waits_holds_only_a_listing_on_sale() -> None:
    for state in ("rejected", "processing", "inactive"):
        read = [ItemRead("A", state)]
        assert _decide(read, update_waits=True) == _decide(read)


# ---- a listing that was on sale and is stopped with an error on the whole of it ----


def _permission() -> tuple[ErrorItem, ...]:
    return (_read_error(ErrorCode.ACCOUNT_PERMISSION_DENIED),)


@pytest.mark.parametrize("current", ["live", "partially_live", "inactive"])
@pytest.mark.parametrize("errors", [(), _permission()], ids=["an error", "an approval"])
def test_a_stopped_listing_stays_published_and_is_read_on(current: str, errors: Any) -> None:
    d = _decide(
        [ItemRead("A", "rejected", errors=errors)],
        current=current,
        open_=False,
        previous={"A": "live"},
        sold_before=True,
    )
    assert (d.listing_to, d.submission_to, d.stamp_live) == (None, None, False)
    assert (d.marketplace_state, d.items, d.not_buyable) == ("inactive", {"A": "rejected"}, True)
    assert d.next_in is not None and d.next_in <= DAILY


def test_a_stop_while_an_update_waits_is_no_answer_to_it() -> None:
    """The listing was on sale after the update went; the next reads know it by the item."""
    first = _decide(
        [ItemRead("A", "rejected")], current="live", previous={"A": "live"}, sold_before=True
    )
    again = _decide(
        [ItemRead("A", "rejected")],
        current="inactive",
        previous={"A": "rejected"},
        sold_before=True,
    )
    for d in (first, again):
        assert (d.listing_to, d.submission_to, d.marketplace_state) == (None, None, "inactive")


@pytest.mark.parametrize(
    ("current", "before", "sold"),
    [
        ("processing", "processing", True),  # an update refused at its first look
        ("inactive", "inactive", True),  # an update that was not for sale at its first look
        ("processing", "processing", False),
        ("inactive", "inactive", False),
        ("live", "live", False),
    ],
)
def test_a_send_that_is_refused_ends_as_it_always_did(
    current: str, before: str, sold: bool
) -> None:
    given: dict[str, Any] = {"current": current, "previous": {"A": before}}
    d = _decide([ItemRead("A", "rejected")], **given, sold_before=sold)
    assert (d.listing_to, d.reason, d.submission_to) == (
        "failed",
        "marketplace_rejected",
        "rejected",
    )
    d = _decide([ItemRead("A", "rejected", errors=_permission())], **given, sold_before=sold)
    assert (d.listing_to, d.submission_to) == ("blocked", "rejected")


def _both(state: str | None, **given: Any) -> Any:
    return _decide([ItemRead("A", state), ItemRead("B", state)], sold_before=True, **given)


@pytest.mark.parametrize(
    ("before", "since", "is_stop"),
    [
        (("live", "inactive"), "", True),  # one size had no stock
        (("live", "removed"), "", True),
        (("live", "rejected"), "AB", True),  # stopped one after the other
        (("live", "rejected"), "A", False),  # the send was refused for this size
        (("live", "processing"), "A", False),  # the first answer for this size
        (("live", "processing"), "", False),
    ],
)
@pytest.mark.parametrize("errors", [(), _permission()], ids=["an error", "an approval"])
def test_a_family_partly_on_sale_is_stopped_beside_its_open_send(
    before: tuple[str, str], since: str, is_stop: bool, errors: Any
) -> None:
    d = _decide(
        [ItemRead("A", "rejected", errors=errors), ItemRead("B", "rejected", errors=errors)],
        current="partially_live",
        previous=dict(zip("AB", before, strict=True)),
        sold_before=True,
        sold_since=frozenset(since),
    )
    if is_stop:
        assert (d.listing_to, d.submission_to, d.marketplace_state) == (None, None, "inactive")
    else:
        assert d.listing_to in ("failed", "blocked") and d.submission_to == "rejected"


def test_a_sale_after_the_send_is_known_when_the_stock_ended_between_two_stops() -> None:
    given: dict[str, Any] = {"current": "inactive", "previous": {"A": "inactive", "B": "inactive"}}
    assert _both("rejected", **given, sold_since=frozenset("A")).listing_to is None
    assert _both("rejected", **given).listing_to == "failed"


@pytest.mark.parametrize("open_", [True, False])
def test_a_stopped_listing_that_is_not_found_stays_stopped(open_: bool) -> None:
    for polls in range(MAX_POLLS + 1):
        d = _both(
            None,
            current="inactive",
            polls=polls,
            previous={"A": "rejected", "B": "inactive"},
            open_=open_,
        )
        assert (d.listing_to, d.submission_to, d.event) == (None, None, None)
        assert (d.marketplace_state, d.items) == ("inactive", {"A": "rejected", "B": "inactive"})
        assert d.next_in is not None and d.held is False


def test_a_refused_item_that_was_never_on_sale_waits_when_it_is_not_found() -> None:
    d = _decide([ItemRead("A", None)], current="inactive", previous={"A": "rejected"})
    assert (d.marketplace_state, d.items) == ("processing", {"A": "processing"})


def test_a_stopped_family_is_not_a_refused_main_item() -> None:
    listing = SimpleNamespace(status="published", marketplace_state="inactive")

    def item(role: str, state: str, sold: bool) -> Any:
        at = datetime.now(UTC) if sold else None
        return SimpleNamespace(item_role=role, marketplace_state=state, live_confirmed_at=at)

    main = item("parent", "rejected", False)
    assert only_parent_refused(listing, [main, item("child", "processing", False)])
    assert only_parent_refused(listing, [main, item("child", "rejected", False)])  # never made
    assert not only_parent_refused(listing, [main, item("child", "rejected", True)])

    assert stopped(listing, [main, item("child", "rejected", True)])
    assert stopped(listing, [item("standalone", "rejected", True)])
    assert stopped(listing, [item("child", "rejected", True), item("child", "inactive", True)])
    for others in (("processing", True), ("rejected", False), ("inactive", True)):
        assert not stopped(listing, [main, item("child", *others)])
    waits = [item("child", "rejected", True), item("child", "processing", True)]
    assert not stopped(listing, waits)
    edited = SimpleNamespace(status="needs_review", marketplace_state="inactive")
    assert not stopped(edited, [item("standalone", "rejected", True)])


@pytest.mark.parametrize(
    ("before", "is_stop"),
    [
        (("rejected", "inactive"), True),
        (("rejected", "removed"), True),
        (("rejected", "processing"), False),  # the main item alone was refused until now
        (("inactive", "inactive"), False),
    ],
)
def test_the_items_say_that_a_family_was_stopped_while_an_update_waits(
    before: tuple[str, str], is_stop: bool
) -> None:
    d = _decide(
        [ItemRead("A", "rejected"), ItemRead("B", "rejected")],
        current="inactive",
        previous=dict(zip("AB", before, strict=True)),
        sold_before=True,
    )
    assert (d.listing_to is None) is is_stop
