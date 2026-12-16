"""Monitor events (v2-4 T3, T4; V2-W2 design 5.3). Pure: no I/O.

`classify(row, *, published_in_window)` turns one snapshot row and the SKU's row
before it (`SnapshotEventRow`) into ranked events through `compare_snapshots`:

| change | event | severity |
|---|---|---|
| `suppressed` false -> true; a first row that is suppressed | `suppressed` | critical |
| `suppressed` true -> false | `unsuppressed` | low |
| `statuses` lose `BUYABLE` | `buyable_lost` | high |
| any other `statuses` change (regaining `BUYABLE` too) | `status_change` | medium |
| a new `(raw_code, field_hint)` error in `normalised_errors` (both lists known) | `marketplace_error` | high |
| a drift path (`SnapshotCompare.drift_paths`: a `CONTENT_PATHS` key changed, or a non-attribute one added or removed) | `content_drift` | high |
| the same, with our own publish in the window (lane D6, B4) | `content_published` | low |
| content moved but is no drift: a NULL map beside a different `content_digest`, or only attributes came or went | `content_changed` | low |
| `price` from != to | `price_change` | low |
| a monitor re-score dropping by `MONITOR_SCORE_DROP` or more (`score_drop`) | `score_drop` | high |

Statuses, `suppressed` and the price come from the NOT NULL columns, on every pair, across the
release boundary. A SKU's first row gives no event except "already suppressed" (B7). NULL maps
and NULL error lists are unknown, so a pair across the release boundary gives no content or
error event (a quiet day, never an alert storm). `classify` never raises on any stored JSON. One
row can give several events, in `MonitorEventKind` order; the same input gives the same output.
`detail` carries field paths, codes, statuses and prices only, never attribute or error text.

`publish_window(row)` is B4's own-publish window: `(previous_created_at - MONITOR_PUBLISH_GRACE_S,
created_at]` (a PATCH can show on Amazon after the next read).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final
from uuid import UUID

from app.repositories.listing_health import SnapshotEventRow
from app.services.monitoring.compare import PathChange, SnapshotCompare, compare_snapshots

__all__ = [
    "BUYABLE",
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
    "SEVERITY_RANK",
    "MonitorEvent",
    "MonitorEventKind",
    "Severity",
    "classify",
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


class MonitorEventKind(StrEnum):
    SUPPRESSED = "suppressed"
    UNSUPPRESSED = "unsuppressed"
    BUYABLE_LOST = "buyable_lost"
    STATUS_CHANGE = "status_change"
    MARKETPLACE_ERROR = "marketplace_error"
    CONTENT_DRIFT = "content_drift"
    CONTENT_PUBLISHED = "content_published"
    CONTENT_CHANGED = "content_changed"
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
        K.MARKETPLACE_ERROR: S.HIGH,
        K.CONTENT_DRIFT: S.HIGH,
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
# pair, would otherwise re-score every SKU it touched).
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


def _suppression(row: SnapshotEventRow, pair: SnapshotCompare) -> list[MonitorEvent]:
    before, after = pair.suppressed
    if not before and after:
        return [_event(row, K.SUPPRESSED, {"from": False, "to": True})]
    if before and not after:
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
        if row.new.suppressed:
            return [_event(row, K.SUPPRESSED, {"first": True})]
        return []
    pair = compare_snapshots(row.previous, row.new)
    events = [
        *_suppression(row, pair),
        *_statuses(row, pair),
        *_errors(row, pair),
        *_content(row, pair, published_in_window=published_in_window),
        *_price(row, pair),
    ]
    return sorted(
        events,
        key=lambda e: (
            _KIND_ORDER[e.kind],
            str(e.detail.get("raw_code") or ""),
            str(e.detail.get("field_hint") or ""),
        ),
    )


def publish_window(row: SnapshotEventRow) -> tuple[datetime, datetime] | None:
    """B4: the window `(start, end]` in which a succeeded publish of the listing makes a content
    change our own; None on a first row (nothing to compare)."""
    if row.previous is None:
        return None
    grace = timedelta(seconds=MONITOR_PUBLISH_GRACE_S)
    return row.previous.created_at - grace, row.created_at
