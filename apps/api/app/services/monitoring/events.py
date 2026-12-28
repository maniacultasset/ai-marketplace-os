"""Monitor events (v2-4 T3, T4; V2-W2 design 5.3). Pure: no I/O.

`classify(row, *, published_in_window)` turns one snapshot row and the SKU's row
before it (`SnapshotEventRow`) into ranked events through `compare_snapshots`:

| change | event | severity |
|---|---|---|
| not hidden -> hidden from search (`hidden`); a first row that is hidden | `suppressed` | critical |
| hidden -> not hidden | `unsuppressed` | low |
| `statuses` lose `BUYABLE` | `buyable_lost` | high |
| the marketplace newly stops buying, removes the product or rejects a value (T42; a first row too) | `enforced` | high |
| any other `statuses` change (regaining `BUYABLE` too) | `status_change` | medium |
| a new `(raw_code, field_hint)` error in `normalised_errors` (both lists known) | `marketplace_error` | high |
| a drift path (`SnapshotCompare.drift_paths`: a `CONTENT_PATHS` key changed, or a non-attribute one added or removed) | `content_drift` | high |
| the same, with our own publish in the window (lane D6, B4) | `content_published` | low |
| content moved but is no drift: a NULL map beside a different `content_digest`, or only attributes came or went | `content_changed` | low |
| the marketplace shows the SKU under another product number, both known (`asin`, T52) | `asin_changed` | high |
| `price` from != to | `price_change` | low |
| a monitor re-score dropping by `MONITOR_SCORE_DROP` or more (`score_drop`) | `score_drop` | high |

Statuses, `suppressed` and the price come from the NOT NULL columns, on every pair, across the
release boundary. A SKU's first row gives no event except "already suppressed" (B7). NULL maps
and NULL error lists are unknown, so a pair across the release boundary gives no content or
error event (a quiet day, never an alert storm). `classify` never raises on any stored JSON. One
row can give several events, in `MonitorEventKind` order; the same input gives the same output.
`detail` carries field paths, codes, statuses, prices and product numbers only, never attribute or
error text.

`asin_changed` (V2 week 2, T52) compares two neighbour rows. An unknown number on either side is
never a change. Kuinn sends no such number, so our own publish never explains one.

`enforced` (V2 week 2, T42) is read from the stored issues of both rows, old ones too, so an action
that both rows carry is no event. The stored `suppressed` column is also true when Amazon only
stopped the buying; `hidden` tells the two apart.

`publish_window(row)` is B4's own-publish window: `(previous_created_at - MONITOR_PUBLISH_GRACE_S,
created_at]` (a PATCH can show on Amazon after the next read).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from itertools import pairwise
from types import MappingProxyType
from typing import Any, Final, Protocol
from uuid import UUID

from app.repositories.listing_health import SnapshotEventRow, SnapshotSide
from app.services.monitoring.compare import PathChange, SnapshotCompare, compare_snapshots

__all__ = [
    "BUYABLE",
    "BUYING_STOPPED",
    "CATALOG_REMOVED",
    "EVENT_SEVERITY",
    "MONITOR_DROP_CLOSE",
    "MONITOR_FIRST_WINDOW_S",
    "MONITOR_FRESH_S",
    "MONITOR_MAX_RESCANS",
    "MONITOR_MAX_SKUS",
    "MONITOR_PENDING_MAX",
    "MONITOR_PUBLISH_GRACE_S",
    "MONITOR_SCAN_SHARE",
    "MONITOR_SCORE_DROP",
    "MONITOR_STALE_DAYS",
    "MONITOR_WINDOW_OVERLAP_S",
    "RESCORE_KINDS",
    "SEARCH_HIDDEN",
    "SEVERITY_RANK",
    "VALUE_REJECTED",
    "MonitorEvent",
    "MonitorEventKind",
    "Severity",
    "asin_before_raise",
    "asin_moved",
    "classify",
    "hidden",
    "publish_window",
]

# ---- constants (v2-4 PLAN NAMES "Constants") ----

MONITOR_WINDOW_OVERLAP_S: Final = 600
"""The event window reaches this far before the stored watermark (a late-committing sync row)."""
MONITOR_FRESH_S: Final = 93_600
"""26 h: a SKU whose latest snapshot is older is counted `skus_stale` (no refresh read in
Week 2, design 6.4)."""
MONITOR_FIRST_WINDOW_S: Final = 93_600
"""The first pass of an account classifies this far back (design 5.3: bounded at 26 h)."""
MONITOR_STALE_DAYS: Final = 30
"""The window clamp (CD1) and the monitored-set age of a SKU with no Kuinn listing."""
MONITOR_MAX_SKUS: Final = 10_000
MONITOR_MAX_RESCANS: Final = 100
MONITOR_SCAN_SHARE: Final = Decimal("0.5")
"""The monitor's share of the tenant scan budget and of the live-scan cap (D10)."""
MONITOR_SCORE_DROP: Final = Decimal(10)
"""A monitor scan this far or more below its baseline opens `HEALTH_SCORE_DROP`."""
MONITOR_DROP_CLOSE: Final = Decimal(9)
"""An open drop closes on a fresh succeeded scan at most this far below its baseline."""
MONITOR_PENDING_MAX: Final = 1_000
MONITOR_PUBLISH_GRACE_S: Final = 172_800
"""B4: our own publish counts back to 48 h before the previous snapshot."""

BUYABLE: Final = "BUYABLE"
DISCOVERABLE: Final = "DISCOVERABLE"
# T42: the actions of a marketplace on a listing (`SnapshotSide.enforced`), in neutral words
SEARCH_HIDDEN: Final = "search_hidden"
BUYING_STOPPED: Final = "buying_stopped"
CATALOG_REMOVED: Final = "catalog_removed"
VALUE_REJECTED: Final = "value_rejected"


class MonitorEventKind(StrEnum):
    SUPPRESSED = "suppressed"
    UNSUPPRESSED = "unsuppressed"
    BUYABLE_LOST = "buyable_lost"
    ENFORCED = "enforced"
    STATUS_CHANGE = "status_change"
    MARKETPLACE_ERROR = "marketplace_error"
    CONTENT_DRIFT = "content_drift"
    CONTENT_PUBLISHED = "content_published"
    CONTENT_CHANGED = "content_changed"
    ASIN_CHANGED = "asin_changed"
    PRICE_CHANGE = "price_change"
    SCORE_DROP = "score_drop"


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


K, S = MonitorEventKind, Severity
EVENT_SEVERITY: Final = MappingProxyType(
    {
        K.SUPPRESSED: S.CRITICAL,
        K.BUYABLE_LOST: S.HIGH,
        K.ENFORCED: S.HIGH,
        K.MARKETPLACE_ERROR: S.HIGH,
        K.CONTENT_DRIFT: S.HIGH,
        K.ASIN_CHANGED: S.HIGH,
        K.SCORE_DROP: S.HIGH,
        K.STATUS_CHANGE: S.MEDIUM,
        K.UNSUPPRESSED: S.LOW,
        K.CONTENT_PUBLISHED: S.LOW,
        K.CONTENT_CHANGED: S.LOW,
        K.PRICE_CHANGE: S.LOW,
    }
)
SEVERITY_RANK: Final = MappingProxyType({S.CRITICAL: 0, S.HIGH: 1, S.MEDIUM: 2, S.LOW: 3})
# the kinds whose SKU is re-scored: content that is known to have changed. The scan's score is
# Content Quality (title, bullets, attributes, keywords), which statuses, suppression, price and
# marketplace errors never move (they are compliance checks C01/C02), so a rescan for them is a
# paid model call that cannot show a drop (DOC 2.14: unchanged content makes no model call).
# Never `content_changed` either (an attribute Amazon merged across a catalog, or a NULL-era
# pair, would otherwise re-score every SKU it touched), nor `asin_changed`: the text is the same.
RESCORE_KINDS: Final = frozenset({K.CONTENT_DRIFT, K.CONTENT_PUBLISHED})
_KIND_ORDER: Final = {kind: i for i, kind in enumerate(MonitorEventKind)}


@dataclass(frozen=True, slots=True)
class MonitorEvent:
    kind: MonitorEventKind
    severity: Severity
    account_id: UUID
    seller_sku: str
    listing_id: UUID | None
    snapshot_id: UUID | None
    scan_id: UUID | None
    occurred_at: datetime
    detail: dict[str, Any] = field(default_factory=dict)


def _event(row: SnapshotEventRow, kind: MonitorEventKind, detail: dict[str, Any]) -> MonitorEvent:
    return MonitorEvent(
        kind=kind,
        severity=EVENT_SEVERITY[kind],
        account_id=row.account_id,
        seller_sku=row.seller_sku,
        listing_id=row.listing_id,
        snapshot_id=row.snapshot_id,
        scan_id=None,
        occurred_at=row.created_at,
        detail=detail,
    )


class EnforcedLike(Protocol):
    """What `hidden` reads of a snapshot (`SnapshotSide` fits)."""

    @property
    def statuses(self) -> tuple[str, ...]: ...

    @property
    def suppressed(self) -> bool: ...

    @property
    def enforced(self) -> Mapping[str, str] | None: ...


def hidden(side: EnforcedLike) -> bool:
    """Is the listing hidden from search? The stored `suppressed` is true for a listing Amazon only
    stopped the buying of too (T42): that one is not hidden, unless it can be bought and is not
    shown. With the actions not loaded, `suppressed` is all we know."""
    if side.enforced is None:
        return side.suppressed
    if SEARCH_HIDDEN in side.enforced:
        return True
    if BUYABLE in side.statuses and DISCOVERABLE not in side.statuses:
        return side.suppressed
    return side.suppressed and BUYING_STOPPED not in side.enforced


def _enforcements(row: SnapshotEventRow) -> list[MonitorEvent]:
    """T42: one event per action the row before did not carry; `search_hidden` is `suppressed`."""
    now = row.new.enforced or {}
    before: Mapping[str, str] | None = {} if row.previous is None else row.previous.enforced
    if before is None:
        return []
    return [
        _event(row, K.ENFORCED, {"action": action})
        for action in now
        if action != SEARCH_HIDDEN and action not in before
    ]


def _suppression(row: SnapshotEventRow, before: SnapshotSide) -> list[MonitorEvent]:
    was, now = hidden(before), hidden(row.new)
    if not was and now:
        return [_event(row, K.SUPPRESSED, {"from": False, "to": True})]
    if was and not now:
        return [_event(row, K.UNSUPPRESSED, {"from": True, "to": False})]
    return []


def _statuses(row: SnapshotEventRow, pair: SnapshotCompare) -> list[MonitorEvent]:
    before, after = pair.statuses
    if before == after:
        return []
    kind = K.BUYABLE_LOST if BUYABLE in before and BUYABLE not in after else K.STATUS_CHANGE
    return [_event(row, kind, {"from": list(before), "to": list(after)})]


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _errors(row: SnapshotEventRow, pair: SnapshotCompare) -> list[MonitorEvent]:
    if not pair.new_errors:
        return []
    return [
        _event(
            row,
            K.MARKETPLACE_ERROR,
            {
                "raw_code": _text(item.get("raw_code")),
                "field_hint": _text(item.get("field_hint")),
                "error_code": _text(item.get("error_code")),
            },
        )
        for item in pair.new_errors
    ]


def _content(
    row: SnapshotEventRow,
    pair: SnapshotCompare,
    *,
    published_in_window: bool,
) -> list[MonitorEvent]:
    if pair.content is PathChange.SAME:
        return []
    drift = pair.drift_paths()
    if drift:
        kind = K.CONTENT_PUBLISHED if published_in_window else K.CONTENT_DRIFT
        return [_event(row, kind, {"paths": drift})]
    known = pair.maps_known
    detail: dict[str, Any] = {"paths": pair.timeline_paths(), "compared_by_field": known}
    return [_event(row, K.CONTENT_CHANGED, detail)]


def _asin(row: SnapshotEventRow, before: SnapshotSide) -> list[MonitorEvent]:
    if not asin_moved(before.asin, row.new.asin):
        return []
    return [_event(row, K.ASIN_CHANGED, {"from": before.asin, "to": row.new.asin})]


def _price(row: SnapshotEventRow, pair: SnapshotCompare) -> list[MonitorEvent]:
    before, after = pair.price
    if before == after:
        return []
    return [_event(row, K.PRICE_CHANGE, {"from": before, "to": after})]


def classify(
    row: SnapshotEventRow,
    *,
    published_in_window: bool,
) -> list[MonitorEvent]:
    """The events of one row (module docstring), in `MonitorEventKind` order."""
    if row.previous is None:
        first = [_event(row, K.SUPPRESSED, {"first": True})] if hidden(row.new) else []
        return [*first, *_enforcements(row)]
    pair = compare_snapshots(row.previous, row.new)
    events = [
        *_suppression(row, row.previous),
        *_statuses(row, pair),
        *_enforcements(row),
        *_errors(row, pair),
        *_content(row, pair, published_in_window=published_in_window),
        *_asin(row, row.previous),
        *_price(row, pair),
    ]
    return sorted(
        events,
        key=lambda e: (
            _KIND_ORDER[e.kind],
            str(e.detail.get("raw_code") or ""),
            str(e.detail.get("field_hint") or ""),
            str(e.detail.get("action") or ""),
        ),
    )


def asin_moved(before: str | None, after: str | None) -> bool:
    """T52: another product number; an unknown one on either side is never a change."""
    return before is not None and after is not None and before != after


def asin_before_raise(
    history: Sequence[tuple[datetime, str | None]],
    *,
    raised_at: datetime,
    passes: Iterable[datetime],
) -> str | None:
    """T52: the product number an alert first raised at `raised_at` moved away from; None when
    the stored rows do not show it. `history` is every `(created_at, asin)` of the SKU in pair
    order, `passes` the watermarks of the account's passes. The raising pass read the rows after
    the pass before it: of several changes in that window the first one counts (A, B, C is back
    only at A)."""
    changes = [
        (at, old)
        for (_, old), (at, new) in pairwise(history)
        if asin_moved(old, new) and at <= raised_at
    ]
    if not changes:
        return None
    first_window = raised_at - timedelta(seconds=MONITOR_FIRST_WINDOW_S)
    start = max((at for at in passes if at < raised_at), default=first_window)
    return next((old for at, old in changes if at > start), changes[-1][1])


def publish_window(row: SnapshotEventRow) -> tuple[datetime, datetime] | None:
    """B4: the window `(start, end]` in which a succeeded publish of the listing makes a content
    change our own; None on a first row (nothing to compare)."""
    if row.previous is None:
        return None
    grace = timedelta(seconds=MONITOR_PUBLISH_GRACE_S)
    return row.previous.created_at - grace, row.created_at
