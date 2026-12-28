"""v2-4 T8, T9 (AC6, AC7; D7, D8, B1, B2): the pure `monitor` Inbox plan, its close rules and the
apply calls (fake unit of work)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.services.monitoring.events import MonitorEvent, MonitorEventKind, Severity
from app.services.monitoring.inbox import (
    MESSAGE_MAX,
    ListingRef,
    apply_closes,
    apply_monitor_items,
    gone_text,
    is_gone_text,
    monitor_key,
    plan_closes,
    plan_monitor_items,
    plan_texts,
    raise_gone,
    settle_drift,
    sku_from_key,
)
from mkos_schemas.codes import ErrorCode

K = MonitorEventKind
LISTING = ListingRef(uuid.uuid4(), "amazon")
ACCOUNT = uuid.uuid4()
SKU = "SKU-1"
W = datetime(2026, 12, 20, 21, 0, tzinfo=UTC)  # this pass's window start
B = W + timedelta(hours=24)  # this pass's bound
JOB = uuid.uuid4()


LATER = B + timedelta(days=1)  # a row written after every alert time below


@dataclass(frozen=True)
class _Latest:
    suppressed: bool = False
    statuses: tuple[str, ...] = ("BUYABLE", "DISCOVERABLE")
    created_at: datetime = LATER
    content_digest: bytes = b"base"
    field_digests: dict[str, str] | None = None
    normalised_errors: tuple[dict[str, Any], ...] | None = ()
    price: str | None = None
    stock: int | None = None
    enforced: dict[str, str] | None = None


@dataclass(frozen=True)
class _Open:
    error_code: str
    dedupe_key: str
    last_seen_at: datetime
    listing_id: uuid.UUID = LISTING.id
    message: str = ""
    id: uuid.UUID = field(default_factory=uuid.uuid4)


def _event(
    kind: MonitorEventKind,
    at: datetime = W + timedelta(hours=1),
    *,
    listing_id: uuid.UUID | None = LISTING.id,
    sku: str = SKU,
    **detail: Any,
) -> MonitorEvent:
    return MonitorEvent(
        kind=kind,
        severity=Severity.HIGH,
        account_id=ACCOUNT,
        seller_sku=sku,
        listing_id=listing_id,
        snapshot_id=uuid.uuid4(),
        scan_id=None,
        occurred_at=at,
        detail=detail,
    )


def _plan(
    events: list[MonitorEvent],
    *,
    seen: dict[str, datetime] | None = None,
    latest: dict[str, _Latest] | None = None,
    last_publish_at: datetime | None = None,
) -> list[Any]:
    return plan_monitor_items(
        events,
        listing=LISTING,
        seen=seen or {},
        watermark=W,
        bound=B,
        latest_by_sku=(
            latest if latest is not None else {SKU: _Latest(suppressed=True, statuses=())}
        ),
        last_publish_at=last_publish_at,
        job_id=JOB,
    )


# ---- mapping ----


@pytest.mark.parametrize(
    ("event", "code", "severity", "field_path"),
    [
        (_event(K.SUPPRESSED), "LISTING_SUPPRESSED", "error", "listing"),
        (_event(K.BUYABLE_LOST), "LISTING_NOT_BUYABLE", "warning", "listing"),
        (
            _event(K.CONTENT_DRIFT, paths=["title", "bullets"]),
            "CONTENT_DRIFT",
            "warning",
            "content.title",
        ),
        (
            _event(K.CONTENT_DRIFT, paths=["attributes.color"]),
            "CONTENT_DRIFT",
            "warning",
            "attributes",
        ),
    ],
)
def test_mapping(event: MonitorEvent, code: str, severity: str, field_path: str) -> None:
    (row,) = _plan([event])
    assert (row.error_code, row.severity, row.field_path) == (code, severity, field_path)
    assert row.dedupe_key == f"monitor|{field_path}|{code}|sku:{SKU}"
    assert row.source == "monitor" and row.listing_id == LISTING.id and row.job_id == JOB


@pytest.mark.parametrize(
    "kind",
    [
        K.MARKETPLACE_ERROR,  # guard-must-fail: map it and this goes red (status sync has it)
        K.STATUS_CHANGE,
        K.UNSUPPRESSED,
        K.CONTENT_PUBLISHED,
        K.CONTENT_CHANGED,
        K.PRICE_CHANGE,
        K.SCORE_DROP,  # the score-drop rule writes its own row
    ],
)
def test_timeline_only_kinds_open_nothing(kind: MonitorEventKind) -> None:
    assert _plan([_event(kind, code="90220")]) == []


def test_an_imported_sku_opens_nothing() -> None:
    assert _plan([_event(K.SUPPRESSED, listing_id=None)]) == []


def test_another_listings_event_opens_nothing_here() -> None:
    assert _plan([_event(K.SUPPRESSED, listing_id=uuid.uuid4())]) == []


def test_rows_are_advisory() -> None:
    """Guard-must-fail: route through `issues.classify` and `auto_fixable`/`fix_action` follow
    the code's fixer, not these values."""
    events = [_event(K.SUPPRESSED), _event(K.BUYABLE_LOST), _event(K.CONTENT_DRIFT, paths=["x"])]
    for row in _plan(events):
        assert row.retry_class == "ai_correct"
        assert row.auto_fixable is False and row.fix_action is None
        assert row.rule_id is None and row.marketplace_code is None
        assert row.error_class in ("compliance_error", "content_error")
        assert len(row.message) <= MESSAGE_MAX and SKU not in row.message


@pytest.mark.parametrize(
    ("event", "named"),
    [
        (_event(K.ASIN_CHANGED), "marketplace_technical"),
        (_event(K.FACT_LOST, fact="main_image"), "media_error"),
        (_event(K.FACT_LOST, fact="other_images"), "media_error"),
        (_event(K.FACT_LOST, fact="barcode"), "identifier_error"),
        (_event(K.FACT_LOST, fact="fabric"), "missing_data"),
        (_event(K.FACT_LOST, fact="size"), "variation_error"),
        (_event(K.FACT_LOST, fact="color"), "variation_error"),
    ],
)
def test_no_text_correction_is_offered_for_an_asin_or_a_lost_fact(
    event: MonitorEvent, named: str
) -> None:
    """The Inbox words the two fields: a content error with `ai_correct` reads there as a text
    problem that a correction and a new approval settle, which is not true of these."""
    (row,) = _plan([event])
    assert (row.error_code, row.error_class, row.retry_class) == (
        "CONTENT_DRIFT",
        named,
        "user_action",
    )
    # still inert: the publish gate counts an error on the approved version, never this
    assert row.severity == "warning" and row.listing_version_id is None
    assert row.auto_fixable is False and row.fix_action is None


# ---- B1 dedupe ----


def test_same_events_again_with_the_first_rows_seen_open_nothing() -> None:
    events = [_event(K.SUPPRESSED, W - timedelta(minutes=5))]  # an overlap row
    (row,) = _plan(events)
    assert _plan(events, seen={row.dedupe_key: B}) == []


def test_overlap_row_already_counted_is_skipped() -> None:
    """Guard-must-fail: remove the check and a second row opens for the same snapshot."""
    t = W - timedelta(minutes=5)
    key = monitor_key("listing", ErrorCode.LISTING_SUPPRESSED, SKU)
    assert _plan([_event(K.SUPPRESSED, t)], seen={key: t}) == []
    assert _plan([_event(K.SUPPRESSED, t)], seen={key: t - timedelta(seconds=1)}) != []


def test_retry_of_this_pass_is_skipped() -> None:
    """Guard-must-fail: an event after W whose key was raised at or after `bound` (an earlier
    attempt of this job) must not repeat."""
    key = monitor_key("listing", ErrorCode.LISTING_SUPPRESSED, SKU)
    assert _plan([_event(K.SUPPRESSED)], seen={key: B}) == []
    assert _plan([_event(K.SUPPRESSED)], seen={key: B - timedelta(seconds=1)}) != []


def test_snapshot_between_raise_and_dismissal_reopens() -> None:
    """The review case: pass 1 raised the key at 02:31 (`last_seen_at`); a snapshot at 14:00; the
    seller dismissed at 18:00. The next pass sees the 14:00 snapshot and re-opens (guard: compare
    with `resolved_at` 18:00 and it is skipped)."""
    raised = W + timedelta(minutes=1)
    s2 = W + timedelta(hours=11, minutes=30)
    key = monitor_key("listing", ErrorCode.LISTING_NOT_BUYABLE, SKU)
    latest = {SKU: _Latest(statuses=("DISCOVERABLE",))}
    rows = plan_monitor_items(
        [_event(K.BUYABLE_LOST, s2)],
        listing=LISTING,
        seen={key: raised},
        watermark=W,  # the next pass's window starts at pass 1's bound, before S2
        bound=B,
        latest_by_sku=latest,
        last_publish_at=None,
        job_id=JOB,
    )
    assert [r.dedupe_key for r in rows] == [key]


def test_snapshot_after_bound_before_the_raising_uow_reopens_next_pass() -> None:
    raised = B + timedelta(seconds=30)  # the raising uow's now()
    late = B + timedelta(seconds=10)  # written after bound, before that now()
    key = monitor_key("listing", ErrorCode.LISTING_SUPPRESSED, SKU)
    rows = plan_monitor_items(
        [_event(K.SUPPRESSED, late)],
        listing=LISTING,
        seen={key: raised},
        watermark=B,  # the next pass: its window starts at this pass's bound
        bound=B + timedelta(hours=24),
        latest_by_sku={SKU: _Latest(suppressed=True)},
        last_publish_at=None,
        job_id=JOB,
    )
    assert len(rows) == 1


def test_two_events_of_one_key_give_one_row_at_the_newest_time() -> None:
    key = monitor_key("listing", ErrorCode.LISTING_SUPPRESSED, SKU)
    older, newer = W - timedelta(minutes=9), W + timedelta(hours=2)
    # seen between the two: the older alone is skipped, the newer opens
    rows = _plan([_event(K.SUPPRESSED, older), _event(K.SUPPRESSED, newer)], seen={key: W})
    assert len(rows) == 1


# ---- same-pass skip ----


def test_same_pass_skip_when_already_cleared() -> None:
    """Guard-must-fail: remove the skip and a row opens that `plan_closes` would close."""
    assert _plan([_event(K.SUPPRESSED)], latest={SKU: _Latest(suppressed=False)}) == []
    assert _plan([_event(K.BUYABLE_LOST)], latest={SKU: _Latest(statuses=("BUYABLE",))}) == []
    drift = _event(K.CONTENT_DRIFT, paths=["title"])
    assert _plan([drift], last_publish_at=drift.occurred_at + timedelta(minutes=1)) == []
    assert _plan([drift], last_publish_at=drift.occurred_at) != []
    # the latest row predates the publish: the publish is not verified yet, so it opens
    old = {SKU: _Latest(created_at=drift.occurred_at + timedelta(seconds=30))}
    assert _plan([drift], latest=old, last_publish_at=drift.occurred_at + timedelta(minutes=1))
    # a latest row older than the event never clears it
    stale = {SKU: _Latest(suppressed=False, created_at=W)}
    assert _plan([_event(K.SUPPRESSED)], latest=stale) != []


def test_no_latest_row_known_still_opens() -> None:
    assert len(_plan([_event(K.SUPPRESSED)], latest={})) == 1


# ---- keys ----


@pytest.mark.parametrize("sku", ["SKU-1", "a|b|c", "कुर्ता-लाल-XL", "sku:inner"])
def test_sku_round_trips(sku: str) -> None:
    key = monitor_key("content.title", ErrorCode.CONTENT_DRIFT, sku)
    assert sku_from_key(key) == sku


@pytest.mark.parametrize(
    "key", ["health|listing|X|check:T01", "monitor|listing|X", "monitor|listing|X|nosku"]
)
def test_other_keys_have_no_sku(key: str) -> None:
    assert sku_from_key(key) is None


# ---- close rules ----


def _row(code: ErrorCode, field_path: str = "listing", seen: datetime = B) -> _Open:
    return _Open(code.value, monitor_key(field_path, code, SKU), seen)


def _closes(rows: list[_Open], latest: dict[str, _Latest], **kw: Any) -> list[Any]:
    return plan_closes(
        rows,
        latest_by_sku=latest,
        baselines=kw.get("baselines", {}),
        last_publish_at=kw.get("last_publish_at", {}),
        unproven=kw.get("unproven", ()),
        type_told=kw.get("type_told", ()),
    )


def test_a_content_alert_from_before_a_send_waits_for_the_comparison() -> None:
    """V2 week 2 T66: neither the send nor a row equal to the baseline ends it; `sent_alerts`
    does, once the row shows what was sent."""
    row = _row(ErrorCode.CONTENT_DRIFT, "attributes")
    now = {SKU: _Latest(content_digest=b"now", field_digests={"title": "a", "product_type": "x"})}
    sent = {LISTING.id: B + timedelta(hours=1)}
    same = {"baselines": {SKU: now[SKU]}, "last_publish_at": sent}
    assert _closes([row], now, **same) == [(row.id, "revalidated_clean")]
    assert _closes([row], now, **same, unproven={row.id}) == []
    other = {SKU: _Latest(field_digests={"title": "a", "product_type": "y"})}
    told = {"baselines": other, "unproven": {row.id}, "type_told": {(LISTING.id, SKU)}}
    assert _closes([row], now, **told) == [(row.id, "revalidated_clean")]


def test_close_truth_table() -> None:
    sup = _row(ErrorCode.LISTING_SUPPRESSED)
    buy = _row(ErrorCode.LISTING_NOT_BUYABLE)
    drift = _row(ErrorCode.CONTENT_DRIFT, "content.title")
    drop = _row(ErrorCode.HEALTH_SCORE_DROP)
    rows = [sup, buy, drift, drop]
    still = {SKU: _Latest(suppressed=True, statuses=("DISCOVERABLE",), content_digest=b"drift")}
    assert _closes(rows, still) == []
    assert _closes(rows, still, last_publish_at={LISTING.id: B - timedelta(hours=1)}) == []
    cleared = {SKU: _Latest(suppressed=False, statuses=("BUYABLE",), content_digest=b"drift")}
    got = _closes(rows, cleared, last_publish_at={LISTING.id: B + timedelta(hours=1)})
    assert got == [
        (sup.id, "marketplace_cleared"),
        (buy.id, "marketplace_cleared"),
        (drift.id, "revalidated_clean"),
    ]


def test_a_stale_clear_row_never_closes() -> None:
    """Design 5.4: guard-must-fail: drop the freshness rule and a row written before the alert
    was last raised closes it."""
    sup = _row(ErrorCode.LISTING_SUPPRESSED, seen=B)
    stale = {SKU: _Latest(suppressed=False, created_at=B)}
    assert _closes([sup], stale) == []
    fresh = {SKU: _Latest(suppressed=False, created_at=B + timedelta(seconds=1))}
    assert _closes([sup], fresh) == [(sup.id, "marketplace_cleared")]


def test_drift_closes_on_a_fresh_row_back_at_the_baseline() -> None:
    drift = _row(ErrorCode.CONTENT_DRIFT, "content.title")
    baseline = _Latest(content_digest=b"base", created_at=W - timedelta(days=3))
    back = {SKU: _Latest(content_digest=b"base")}
    assert _closes([drift], back, baselines={SKU: baseline}) == [(drift.id, "revalidated_clean")]
    stale_back = {SKU: _Latest(content_digest=b"base", created_at=B - timedelta(hours=1))}
    assert _closes([drift], stale_back, baselines={SKU: baseline}) == []
    moved = {SKU: _Latest(content_digest=b"other")}
    assert _closes([drift], moved, baselines={SKU: baseline}) == []


def test_drift_closes_after_our_publish_only_with_a_row_after_it() -> None:
    drift = _row(ErrorCode.CONTENT_DRIFT, "content.title")
    published = B + timedelta(hours=2)
    before_publish = {SKU: _Latest(content_digest=b"x", created_at=B + timedelta(hours=1))}
    assert _closes([drift], before_publish, last_publish_at={LISTING.id: published}) == []
    after = {SKU: _Latest(content_digest=b"x", created_at=B + timedelta(hours=3))}
    got = _closes([drift], after, last_publish_at={LISTING.id: published})
    assert got == [(drift.id, "revalidated_clean")]


def test_close_without_a_latest_row_keeps_it_open() -> None:
    sup = _row(ErrorCode.LISTING_SUPPRESSED)
    assert _closes([sup], {}) == []


# ---- apply (fake unit of work) ----


class _Issues:
    def __init__(self, closable: set[uuid.UUID]) -> None:
        self.closable = closable
        self.calls: list[tuple[str, Any]] = []

    async def upsert_open(self, row: Any) -> tuple[Any, bool]:
        self.calls.append(("upsert", row.dedupe_key))
        return row, True

    async def close_open(self, issue_id: uuid.UUID, resolution: str) -> bool:
        self.calls.append(("close", (issue_id, resolution)))
        return issue_id in self.closable


class _Uow:
    def __init__(self, closable: set[uuid.UUID]) -> None:
        self.listing_issues = _Issues(closable)


async def test_apply_writes_in_order_and_counts_real_closes() -> None:
    rows = _plan([_event(K.SUPPRESSED), _event(K.CONTENT_DRIFT, paths=["title"])])
    a, b = uuid.uuid4(), uuid.uuid4()
    uow = _Uow({a})
    assert await apply_monitor_items(uow, rows) == 2  # type: ignore[arg-type]
    # b was closed concurrently: the compare-and-set writes nothing and counts 0
    assert await apply_closes(uow, [(a, "marketplace_cleared"), (b, "revalidated_clean")]) == 1  # type: ignore[arg-type]
    assert [c[0] for c in uow.listing_issues.calls] == ["upsert", "upsert", "close", "close"]


def test_settle_drift_turns_a_return_to_the_baseline_into_a_timeline_event() -> None:
    drift = _event(K.CONTENT_DRIFT, paths=["title"])
    other = _event(K.SUPPRESSED)
    assert drift.snapshot_id is not None
    back = {drift.snapshot_id: _Latest(content_digest=b"base")}
    baseline = {SKU: _Latest(content_digest=b"base")}
    settled = settle_drift([drift, other], back, baseline)
    assert [e.kind for e in settled] == [K.CONTENT_CHANGED, K.SUPPRESSED]
    assert settled[0].detail == {"paths": ["title"], "returned_to_baseline": True}
    elsewhere = {drift.snapshot_id: _Latest(content_digest=b"theirs")}
    assert settle_drift([drift], elsewhere, baseline) == [drift]
    assert settle_drift([drift], back, {}) == [drift]


def test_same_pass_skip_when_the_drift_is_already_back_at_the_baseline() -> None:
    drift = _event(K.CONTENT_DRIFT, paths=["title"])
    back = {SKU: _Latest(content_digest=b"base")}
    rows = plan_monitor_items(
        [drift],
        listing=LISTING,
        seen={},
        watermark=W,
        bound=B,
        latest_by_sku=back,
        last_publish_at=None,
        job_id=JOB,
        baselines={SKU: _Latest(content_digest=b"base")},
    )
    assert rows == []
    still = {SKU: _Latest(content_digest=b"theirs")}
    rows = plan_monitor_items(
        [drift],
        listing=LISTING,
        seen={},
        watermark=W,
        bound=B,
        latest_by_sku=still,
        last_publish_at=None,
        job_id=JOB,
        baselines={SKU: _Latest(content_digest=b"base")},
    )
    assert len(rows) == 1


# ---- V2 week 2, T43: why buyers cannot buy it ----

NEUTRAL = "Buyers cannot buy this listing on Amazon right now. Check its status on Amazon."
FIELD_ERROR = ({"raw_code": "90220", "field_hint": "color", "severity": "ERROR"},)


def _off_sale(stock: int | None, **kw: Any) -> _Latest:
    return _Latest(statuses=("DISCOVERABLE",), stock=stock, **kw)


@pytest.mark.parametrize(
    ("latest", "says"),
    [
        (_off_sale(0), "out of stock"),
        (_off_sale(5), "had stock"),
        (_off_sale(None), NEUTRAL),
        # an open error is named by its own alert: stock is not the reason to give
        (_off_sale(0, normalised_errors=FIELD_ERROR), NEUTRAL),
        (_off_sale(5, normalised_errors=FIELD_ERROR), NEUTRAL),
        (_off_sale(0, normalised_errors=None), NEUTRAL),  # not recorded: not known
        (_off_sale(0, suppressed=True), NEUTRAL),
    ],
)
def test_not_buyable_text_says_why(latest: _Latest, says: str) -> None:
    (row,) = _plan([_event(K.BUYABLE_LOST)], latest={SKU: latest})
    assert says in row.message and len(row.message) <= MESSAGE_MAX
    if says != "out of stock":
        assert "out of stock" not in row.message
    assert "stopped" not in row.message and "5" not in row.message
    # the same alert in every case: only the text differs
    assert (row.error_code, row.severity) == ("LISTING_NOT_BUYABLE", "warning")
    assert row.dedupe_key == f"monitor|listing|LISTING_NOT_BUYABLE|sku:{SKU}"


def test_a_warning_is_no_reason_to_hide_the_stock() -> None:
    warning = ({**FIELD_ERROR[0], "severity": "WARNING"},)
    latest = _off_sale(0, normalised_errors=warning)
    (row,) = _plan([_event(K.BUYABLE_LOST)], latest={SKU: latest})
    assert "out of stock" in row.message


def test_an_open_alert_says_the_newest_reason() -> None:
    key = f"monitor|listing|LISTING_NOT_BUYABLE|sku:{SKU}"
    row = _Open("LISTING_NOT_BUYABLE", key, W, message=NEUTRAL)

    def texts(latest: _Latest | None, of: _Open = row) -> list[tuple[uuid.UUID, str]]:
        return plan_texts([of], latest_by_sku={} if latest is None else {SKU: latest})

    ((issue_id, text),) = texts(_off_sale(0))
    assert issue_id == row.id and "out of stock" in text
    assert texts(_off_sale(0), replace(row, message=text)) == []  # already said
    assert texts(_off_sale(None)) == []
    assert texts(None) == []  # no read: nothing new to say
    assert texts(_Latest(stock=5)) == []  # buyable again: the close rule's work
    # an older read than the alert changes nothing
    assert texts(_off_sale(0, created_at=W - timedelta(hours=1))) == []
    other = _Open("LISTING_SUPPRESSED", f"monitor|listing|LISTING_SUPPRESSED|sku:{SKU}", W)
    assert texts(_off_sale(0), other) == []


# ---- V2 week 2, T41: a listing Amazon no longer finds ----

T1 = W + timedelta(days=3)


@dataclass
class _Issue:
    message: str
    last_seen_at: datetime = T1
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    status: str = "dismissed"  # read of a closed one only
    resolved_at: datetime = T1 + timedelta(hours=1)


class _Gone:
    """The repositories `raise_gone` uses, with every write kept."""

    def __init__(
        self,
        *items: tuple[str, str, bool],
        open_rows: dict[str, _Issue] | None = None,
        closed: dict[str, _Issue] | None = None,
        latest: dict[str, _Latest] | None = None,
    ) -> None:
        self.rows = [
            type(
                "Item",
                (),
                {"seller_sku": s, "item_role": r, "live_confirmed_at": T1 if c else None},
            )
            for s, r, c in items
        ]
        self.open, self.closed, self.latest = open_rows or {}, closed or {}, latest or {}
        self.written: list[Any] = []
        self.texts: list[tuple[uuid.UUID, str]] = []
        self.shut: list[tuple[uuid.UUID, str]] = []
        self.listing_items = self.listing_issues = self.listing_snapshots = self

    async def for_listing(self, listing_id: uuid.UUID) -> list[Any]:
        return self.rows

    async def open_row(self, listing_id: uuid.UUID, key: str) -> _Issue | None:
        return self.open.get(sku_from_key(key) or "")

    async def latest_closed(self, listing_id: uuid.UUID, key: str) -> _Issue | None:
        return self.closed.get(sku_from_key(key) or "")

    async def latest_sides(self, account_id: uuid.UUID, skus: Any, **kw: Any) -> dict[str, _Latest]:
        return {s: self.latest[s] for s in skus if s in self.latest}

    async def upsert_open(self, new: Any) -> tuple[Any, bool]:
        self.written.append(new)
        return new, True

    async def close_open(self, issue_id: uuid.UUID, resolution: str) -> bool:
        self.shut.append((issue_id, resolution))
        return True

    async def set_open_message(self, issue_id: uuid.UUID, message: str) -> bool:
        self.texts.append((issue_id, message))
        return True


async def _raise(world: _Gone, *missing: str) -> int:
    return await raise_gone(
        world,  # type: ignore[arg-type]
        listing=LISTING,
        account_id=ACCOUNT,
        missing=frozenset(missing),
        job_id=JOB,
    )


ONE = ("A", "standalone", True)
FAMILY = (("P", "parent", True), ("A", "child", True), ("B", "child", True))
GONE = "Amazon no longer shows this listing. Check it in your Amazon seller account."


async def test_a_gone_listing_opens_one_alert_with_its_own_words() -> None:
    world = _Gone(ONE)
    assert await _raise(world, "A") == 1
    (row,) = world.written
    assert (row.message, row.error_code, row.severity) == (GONE, "LISTING_NOT_BUYABLE", "warning")
    assert row.dedupe_key == "monitor|listing|LISTING_NOT_BUYABLE|sku:A" and row.job_id == JOB


async def test_the_next_days_gone_read_leaves_the_alert_as_it_is() -> None:
    world = _Gone(ONE, open_rows={"A": _Issue(GONE)})
    assert await _raise(world, "A") == 0
    assert world.written == [] and world.texts == []


async def test_a_not_buyable_alert_becomes_the_gone_one_once() -> None:
    world = _Gone(ONE, open_rows={"A": _Issue("Out of stock")})
    assert await _raise(world, "A") == 1
    assert [r.message for r in world.written] == [GONE]


@pytest.mark.parametrize("role_live", [("standalone", False), ("parent", True)])
async def test_never_live_or_only_the_parent_gives_no_alert(role_live: tuple[str, bool]) -> None:
    """A listing just sent is not found for some minutes; the parent is not sold itself."""
    role, live = role_live
    world = _Gone(("X", role, live), ("B", "child", True))
    assert await _raise(world, "X") == 0
    assert world.written == []


async def test_one_gone_size_is_named() -> None:
    world = _Gone(*FAMILY)
    assert await _raise(world, "B") == 1
    (row,) = world.written
    assert row.dedupe_key.endswith("sku:B") and "SKU B" in row.message
    assert is_gone_text(row.message) and row.message != GONE
    assert "Check it in your Amazon seller account." in row.message


async def test_a_whole_family_gone_is_one_alert() -> None:
    world = _Gone(*FAMILY)
    assert await _raise(world, "P", "A", "B") == 1
    assert [(r.dedupe_key[-5:], r.message) for r in world.written] == [("sku:A", GONE)]
    # B was the alert already: it now speaks for the whole listing, and A gets none
    held = _Issue(gone_text("B"))
    world = _Gone(*FAMILY, open_rows={"B": held})
    assert await _raise(world, "A", "B") == 1
    assert world.written == [] and world.texts == [(held.id, GONE)]


async def test_a_dismissed_gone_alert_stays_away_until_amazon_showed_it_again() -> None:
    closed = {"A": _Issue(GONE)}
    before = _Latest(created_at=T1 - timedelta(days=1))
    world = _Gone(ONE, closed=closed, latest={"A": before})
    assert await _raise(world, "A") == 0 and world.written == []
    # found after that, then gone again: that is news
    world = _Gone(
        ONE, closed=closed, latest={"A": replace(before, created_at=T1 + timedelta(days=1))}
    )
    assert await _raise(world, "A") == 1
    # a dismissed stock alert says nothing about a listing that is gone
    world = _Gone(ONE, closed={"A": _Issue("Out of stock")}, latest={"A": before})
    assert await _raise(world, "A") == 1
    # the whole family: a dismissal on any of its sizes counts
    world = _Gone(*FAMILY, closed={"B": _Issue(GONE)})
    assert await _raise(world, "A", "B") == 0


async def test_a_dismissed_size_never_silences_the_whole_listing() -> None:
    """The seller put away "SKU A is gone"; then B goes too, and nothing is left to buy."""
    closed = {"A": _Issue(gone_text("A"))}
    world = _Gone(*FAMILY, closed=closed)
    assert await _raise(world, "A") == 0  # only A, still: the dismissal holds
    assert await _raise(world, "A", "B") == 1
    assert [r.message for r in world.written] == [GONE]


async def test_a_dismissed_whole_listing_stays_away_until_one_size_was_found() -> None:
    closed = {"A": _Issue(GONE)}
    # B was last shown before the seller put the alert away: no news
    early = _Latest(created_at=T1 + timedelta(minutes=30))
    world = _Gone(*FAMILY, closed=closed, latest={"B": early})
    assert await _raise(world, "A", "B") == 0 and world.written == []
    # B was found after that, and is gone again
    late = replace(early, created_at=T1 + timedelta(days=1))
    world = _Gone(*FAMILY, closed=closed, latest={"B": late})
    assert await _raise(world, "A", "B") == 1


async def test_the_whole_listing_alert_closes_the_ones_of_its_sizes() -> None:
    family = (*FAMILY, ("C", "child", True))
    a, b = _Issue(gone_text("A")), _Issue(gone_text("B"))
    world = _Gone(*family, open_rows={"A": a, "B": b})
    await _raise(world, "A", "B", "C")
    assert world.texts == [(a.id, GONE)] and world.written == []
    # one problem, one alert; Amazon did not show the size again, so not "cleared"
    assert world.shut == [(b.id, "revalidated_clean")]
    # A is back, B and C are not: Kuinn closed B's alert, not the seller, so B is told again
    merged = _Issue(gone_text("B"), status="resolved")
    world = _Gone(*family, open_rows={"A": _Issue(GONE)}, closed={"B": merged})
    assert await _raise(world, "B", "C") == 2
    # an alert with another reason is not one of these
    world = _Gone(*family, open_rows={"A": a, "B": _Issue("Out of stock")})
    await _raise(world, "A", "B", "C")
    assert world.shut == []


async def test_one_broken_size_name_never_makes_a_text_too_long() -> None:
    world = _Gone(("A" * 300, "child", True), ("B", "child", True))
    assert await _raise(world, "A" * 300) == 1
    assert len(world.written[0].message) <= MESSAGE_MAX
    assert "Check it in your Amazon seller account." in world.written[0].message


def test_an_older_read_never_writes_over_the_gone_text() -> None:
    """The last stored read is from before Amazon lost the listing: it is no news about it."""
    seen = T1
    old = _off_sale(0, created_at=seen - timedelta(hours=1))
    row = replace(_row(ErrorCode.LISTING_NOT_BUYABLE, seen=seen), message=GONE)
    assert plan_texts([row], latest_by_sku={SKU: old}) == []
    # the pass meets that older change only now (its window starts before the gone read)
    event = _event(K.BUYABLE_LOST, W + timedelta(hours=1))
    key = monitor_key("listing", ErrorCode.LISTING_NOT_BUYABLE, SKU)
    after = {key: W + timedelta(hours=2)}
    assert _plan([event], seen=after, latest={SKU: _off_sale(0, created_at=W)}) == []


def test_found_again_closes_the_alert_or_says_the_new_reason() -> None:
    row = replace(_row(ErrorCode.LISTING_NOT_BUYABLE), message=GONE)
    assert _closes([row], {SKU: _Latest()}) == [(row.id, "marketplace_cleared")]
    ((_id, text),) = plan_texts([row], latest_by_sku={SKU: _off_sale(0)})
    assert "out of stock" in text


# ---- V2 week 2, T42: what Amazon stopped, in its own words ----

WHY = "Reason text"
NOT_BUYABLE_KEY = f"monitor|listing|LISTING_NOT_BUYABLE|sku:{SKU}"


def _acted(*actions: str, reason: str = WHY, **kw: Any) -> _Latest:
    """A SKU with these actions on it, as the normaliser stores it: both listing-level actions
    set `suppressed`, and a stopped or removed one is not buyable."""
    hidden, stopped = "search_hidden" in actions, {"buying_stopped", "catalog_removed"} & {*actions}
    base: dict[str, Any] = {
        "suppressed": hidden or "buying_stopped" in actions,
        "statuses": () if stopped else ("BUYABLE",) if hidden else ("BUYABLE", "DISCOVERABLE"),
        "enforced": dict.fromkeys(actions, reason),
    }
    return _Latest(**{**base, **kw})


def _act(action: str, at: datetime = W + timedelta(hours=1)) -> MonitorEvent:
    return _event(K.SUPPRESSED if action == "search_hidden" else K.ENFORCED, at, action=action)


@pytest.mark.parametrize(
    ("action", "code", "field_path", "says"),
    [
        ("search_hidden", "LISTING_SUPPRESSED", "listing", "is hiding this listing from search"),
        ("buying_stopped", "LISTING_NOT_BUYABLE", "listing", "stopped buyers from buying"),
        ("catalog_removed", "LISTING_NOT_BUYABLE", "listing", "removed this product from its"),
        ("value_rejected", "VALUE_NOT_ALLOWED", "attributes", "did not accept one of"),
    ],
)
def test_each_enforcement_has_its_own_words(
    action: str, code: str, field_path: str, says: str
) -> None:
    (row,) = _plan([_act(action)], latest={SKU: _acted(action)})
    assert (row.error_code, row.field_path) == (code, field_path)
    assert says in row.message and row.message.endswith(f"Amazon says: {WHY}")
    assert "in your Amazon seller account" in row.message  # the next step
    assert ("search" in row.message) is (action == "search_hidden")
    assert row.retry_class == "ai_correct" and row.auto_fixable is False  # advisory, inert
    assert row.severity == ("error" if action == "search_hidden" else "warning")


def test_a_stopped_listing_opens_one_alert_and_never_says_hidden() -> None:
    """The probe of the notes: today two alerts open, and one says "hiding from search"."""
    events = [_event(K.BUYABLE_LOST), _act("buying_stopped")]
    (row,) = _plan(events, latest={SKU: _acted("buying_stopped", stock=0)})
    assert row.dedupe_key == NOT_BUYABLE_KEY
    # Amazon's action wins over the stock
    assert "stopped buyers" in row.message and "stock" not in row.message


def test_a_reason_is_cleaned_and_cut_and_may_be_missing() -> None:
    def text(reason: str) -> str:
        (row,) = _plan(
            [_act("buying_stopped")], latest={SKU: _acted("buying_stopped", reason=reason)}
        )
        return str(row.message)

    assert "Amazon says" not in text("  ")
    assert text("Fix it\n (PATCH /api/v1/products/x) now").endswith("Amazon says: Fix it now")
    long = text("word " * 400)
    assert len(long) <= MESSAGE_MAX and long.endswith("word...")


@pytest.mark.parametrize(
    ("latest", "closes"),
    [
        (_Latest(enforced={}), True),
        (_acted("buying_stopped"), False),
        (_acted("buying_stopped", statuses=("BUYABLE", "DISCOVERABLE")), False),
        (_acted("catalog_removed", statuses=("BUYABLE", "DISCOVERABLE")), False),
        (_acted("value_rejected"), True),  # it can be bought: the value has its own alert
        (_off_sale(3, enforced={}), False),
    ],
)
def test_a_not_buyable_alert_closes_only_with_no_stop(latest: _Latest, closes: bool) -> None:
    row = _row(ErrorCode.LISTING_NOT_BUYABLE)
    assert bool(_closes([row], {SKU: latest})) is closes
    # the same rule keeps an event the newest row already answers from opening
    planned = _plan([_event(K.BUYABLE_LOST)], latest={SKU: latest})
    assert bool(planned) is not closes


def test_a_rejected_value_alert_closes_when_the_action_is_gone() -> None:
    row = _row(ErrorCode.VALUE_NOT_ALLOWED, "attributes")
    assert _closes([row], {SKU: _acted("value_rejected")}) == []
    assert _closes([row], {SKU: _Latest(enforced=None)}) == []  # not known: not gone
    assert _closes([row], {SKU: _Latest(enforced={})}) == [(row.id, "marketplace_cleared")]
    assert _plan([_act("value_rejected")], latest={SKU: _Latest(enforced={})}) == []


def test_an_old_hidden_alert_of_a_stopped_listing_is_put_right() -> None:
    """Opened before the release: it says "hiding from search", but Amazon stopped the buying."""
    old = replace(_row(ErrorCode.LISTING_SUPPRESSED), message="Amazon is hiding this listing")
    buy = replace(_row(ErrorCode.LISTING_NOT_BUYABLE), message=NEUTRAL)
    stopped = {SKU: _acted("buying_stopped")}
    # with the other alert open, this one is no second problem
    assert _closes([old, buy], stopped) == [(old.id, "marketplace_cleared")]
    ((issue_id, text),) = plan_texts([old, buy], latest_by_sku=stopped)
    assert issue_id == buy.id and "stopped buyers" in text
    # alone it stays, with the right words, and closes when the stop is over
    assert _closes([old], stopped) == []
    ((issue_id, text),) = plan_texts([old], latest_by_sku=stopped)
    assert issue_id == old.id and "stopped buyers" in text and "search" not in text
    assert _closes([old], {SKU: _Latest(enforced={})}) == [(old.id, "marketplace_cleared")]
    # the newest stored row may be the one the alert came from: the words still change
    same = {SKU: replace(stopped[SKU], created_at=B - timedelta(hours=1))}
    assert _closes([old], same) == []
    assert [i for i, _ in plan_texts([old], latest_by_sku=same)] == [old.id]


def test_a_hidden_alert_stays_while_the_listing_is_hidden() -> None:
    old = replace(_row(ErrorCode.LISTING_SUPPRESSED), message="Amazon is hiding this listing")
    buy = _row(ErrorCode.LISTING_NOT_BUYABLE)
    both = {SKU: _acted("search_hidden", "buying_stopped")}
    assert _closes([old, buy], both) == []
    texts = dict(plan_texts([old, buy], latest_by_sku=both))
    assert "from search" in texts[old.id] and "stopped buyers" in texts[buy.id]
    # buyable, but not shown, with no action named: hidden too
    quiet = {SKU: _Latest(suppressed=True, statuses=("BUYABLE",), enforced={})}
    assert _closes([old], quiet) == []


def test_an_older_stop_never_writes_over_the_gone_text() -> None:
    row = replace(_row(ErrorCode.LISTING_NOT_BUYABLE), message=GONE)
    older = {SKU: _acted("buying_stopped", created_at=B - timedelta(hours=1))}
    assert plan_texts([row], latest_by_sku=older) == []


def test_an_older_read_with_no_stop_gives_no_older_stock_reason() -> None:
    """A rejected value is no reason to read the stock of a row from before the alert."""
    row = replace(_row(ErrorCode.LISTING_NOT_BUYABLE), message=NEUTRAL)
    older = _off_sale(0, enforced={"value_rejected": WHY}, created_at=B - timedelta(hours=1))
    assert plan_texts([row], latest_by_sku={SKU: older}) == []
