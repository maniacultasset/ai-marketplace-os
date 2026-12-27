"""The `monitor` Inbox rows (v2-4 T8, T9; PLAN AC6, AC7, D7, D8; CODE-PLAN B1, B2).

Kuinn listings only. An event opens a row:

| event | code | severity | field |
|---|---|---|---|
| `suppressed` | `LISTING_SUPPRESSED` | error | `listing` |
| `buyable_lost` | `LISTING_NOT_BUYABLE` | warning | `listing` |
| `content_drift` | `CONTENT_DRIFT` | warning | `content.title` when `title` changed, else `attributes` |
| `score_drop` (the score-drop rule) | `HEALTH_SCORE_DROP` | warning | `listing` |

Every other event (a `marketplace_error`, whose adapter row status sync already opened; Medium
and Low events) stays on the timeline. Key `monitor|<field>|<code>|sku:<seller_sku>`, so a repeat
repeats and never duplicates. The rows are advisory (D8): `retry_class` `ai_correct`, no
`fix_action`, never auto-fixable, no rule or marketplace code (never through `issues.classify`, so
no auto-fix, question or resolution run starts from one).

Dedupe by event time (B1), with `seen` = each key's `last_seen_at` (its open row, else its newest
closed row; never `resolved_at`): several events of one key collapse to the newest time `t`; the
key is skipped when `last_seen_at >= c`, where `c = t` for an event at or before the window start
`W` (an overlap row an earlier pass may have counted) and `c = bound` for a later one (only an
earlier attempt of this job can have written it). A dismissed warning therefore re-opens only on
a newer event. Same-pass skip: no `LISTING_SUPPRESSED` / `LISTING_NOT_BUYABLE` when the SKU's
latest snapshot already clears it, no `CONTENT_DRIFT` when our own publish finished after `t`.

Closes are explicit (B2; never `close_missing`, so a monitor write never closes another source's
row or another monitor code) and need a **fresh** snapshot (V2-W2 design 5.4): the SKU's latest
row with `created_at > last_seen_at`, both on the DB clock (`fetched_at` is the app clock and is
never compared with an issue time; a close can come a day late, never early):
- `LISTING_SUPPRESSED`: the fresh row is not suppressed (`marketplace_cleared`);
- `LISTING_NOT_BUYABLE`: the fresh row is `BUYABLE` (`marketplace_cleared`);
- `CONTENT_DRIFT` (`revalidated_clean`): (1) the fresh row's content equals the SKU's drift
  baseline (`compare.content_matches`; the baseline is the first row after the listing's last
  own publish that shows the publish landed, else the first row after it, else the oldest row:
  `repositories.listing_health.pick_drift_baseline`), or (2) an own publish finished after `last_seen_at` and the
  fresh row was written after that publish (`job_runs.finished_at` is DB `now()` too). The seller
  may also dismiss it (a warning; the existing guard allows it).
`HEALTH_SCORE_DROP` closes by the score-drop rule only (a fresh snapshot's scan).

A SKU Amazon no longer finds (V2 week 2, T41) has no snapshot, so the pass cannot see it: the
status read raises it (`raise_gone`), on the `LISTING_NOT_BUYABLE` key with its own text. The next
gone reads leave the open alert as it is, so an acknowledged one stays acknowledged, and one the
seller dismissed stays away until Amazon showed the SKU again. An older not-buyable event never
writes over it. It closes or changes its text like any not-buyable alert, on a fresh snapshot.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Protocol

from mkos_schemas.codes import ERROR_CODE_META, ErrorCode

from app.repositories.listing_issues import NewIssue
from app.services.monitoring.compare import SnapshotLike, content_matches, error_keys
from app.services.monitoring.events import (
    BUYABLE,
    EVENT_SEVERITY,
    MonitorEvent,
    MonitorEventKind,
)

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "MONITOR_CODE",
    "MONITOR_SOURCE",
    "ListingRef",
    "OpenRow",
    "SkuState",
    "apply_closes",
    "apply_monitor_items",
    "event_field",
    "gone_text",
    "is_gone_text",
    "monitor_issue",
    "monitor_key",
    "plan_closes",
    "plan_monitor_items",
    "plan_texts",
    "raise_gone",
    "settle_drift",
    "sku_from_key",
]

MONITOR_SOURCE: Final = "monitor"
KEY_SKU: Final = "sku:"
LISTING_FIELD: Final = "listing"
TITLE_FIELD: Final = "content.title"
ATTRIBUTES_FIELD: Final = "attributes"
MESSAGE_MAX: Final = 200
K = MonitorEventKind
MONITOR_CODE: Final = MappingProxyType(
    {
        K.SUPPRESSED: ErrorCode.LISTING_SUPPRESSED,
        K.BUYABLE_LOST: ErrorCode.LISTING_NOT_BUYABLE,
        K.CONTENT_DRIFT: ErrorCode.CONTENT_DRIFT,
        K.SCORE_DROP: ErrorCode.HEALTH_SCORE_DROP,
    }
)
SEVERITY: Final = MappingProxyType(
    {
        ErrorCode.LISTING_SUPPRESSED: "error",
        ErrorCode.LISTING_NOT_BUYABLE: "warning",
        ErrorCode.CONTENT_DRIFT: "warning",
        ErrorCode.HEALTH_SCORE_DROP: "warning",
    }
)
# fixed seller texts (no attribute value, no model words; <= MESSAGE_MAX)
MESSAGES: Final = MappingProxyType(
    {
        ErrorCode.LISTING_SUPPRESSED: (
            "Amazon is hiding this listing from search. Check the listing on Amazon to see why."
        ),
        ErrorCode.LISTING_NOT_BUYABLE: (
            "Buyers cannot buy this listing on Amazon right now. Check its status on Amazon."
        ),
        ErrorCode.CONTENT_DRIFT: (
            "This listing changed on Amazon, and the change did not come from Kuinn."
        ),
        ErrorCode.HEALTH_SCORE_DROP: (
            "This listing's health score dropped since its last check. Open its health report."
        ),
    }
)
# T43: the two reasons Amazon's own numbers prove, at the last stored read (a change of the stock
# alone is stored once a day, so it can be a day or two old). "Had stock" is all we know in the
# second case: Amazon gives no reason, so the text never says that Amazon stopped the listing.
OUT_OF_STOCK: Final = (
    "At the last check, this listing was out of stock on Amazon, so buyers could not buy it. "
    "If it still is, add stock in your Amazon seller account."
)
HAS_STOCK: Final = (
    "At the last check, this listing had stock, but Amazon was not selling it. "
    "Check its status on Amazon."
)
# T41: what one not-found read proves, in the present tense (a later found read closes it)
GONE_PREFIX: Final = "Amazon no longer shows"
GONE_STEP: Final = "Check it in your Amazon seller account."
GONE_SKU_MAX: Final = 64
MARKETPLACE_CLEARED: Final = "marketplace_cleared"
REVALIDATED_CLEAN: Final = "revalidated_clean"


class SkuState(SnapshotLike, Protocol):
    """A SKU's latest snapshot as the Inbox rules read it (`SnapshotSide` fits)."""

    @property
    def created_at(self) -> datetime: ...

    @property
    def stock(self) -> int | None: ...


class OpenRow(Protocol):
    """An open `monitor` row as the close rules read it (`ListingIssue` fits)."""

    @property
    def id(self) -> uuid.UUID: ...

    @property
    def listing_id(self) -> uuid.UUID: ...

    @property
    def error_code(self) -> str: ...

    @property
    def dedupe_key(self) -> str: ...

    @property
    def last_seen_at(self) -> datetime: ...

    @property
    def message(self) -> str: ...


@dataclass(frozen=True, slots=True)
class ListingRef:
    id: uuid.UUID
    marketplace: str


def monitor_key(field_path: str, code: ErrorCode | str, seller_sku: str) -> str:
    """`monitor|<field>|<code>|sku:<seller_sku>` (the `source|field|code|` prefix
    `li_key_prefix` reads)."""
    return f"{MONITOR_SOURCE}|{field_path}|{ErrorCode(code).value}|{KEY_SKU}{seller_sku}"


def sku_from_key(key: str) -> str | None:
    """The seller SKU of a monitor key (the SKU may hold `|`); None for any other key."""
    parts = key.split("|", 3)
    if len(parts) != 4 or parts[0] != MONITOR_SOURCE or not parts[3].startswith(KEY_SKU):
        return None
    return parts[3][len(KEY_SKU) :]


def event_field(event: MonitorEvent) -> str:
    if event.kind is K.CONTENT_DRIFT:
        paths = event.detail.get("paths")
        return TITLE_FIELD if isinstance(paths, list) and "title" in paths else ATTRIBUTES_FIELD
    return LISTING_FIELD


def _error_class(code: ErrorCode) -> str:
    meta = ERROR_CODE_META.get(code)
    if meta is None or meta.error_class is None:
        return "unknown"
    return str(meta.error_class.value)


def _retry_class(code: ErrorCode) -> str:
    meta = ERROR_CODE_META.get(code)
    if meta is None or meta.retry_class is None:
        return "ai_correct"
    return str(meta.retry_class.value)


def not_buyable_text(latest: SkuState | None) -> str:
    """Why buyers cannot buy it, as far as the newest read proves it. An open error or a hidden
    listing has its own alert with the real reason, so the stock is then not offered as one."""
    neutral = MESSAGES[ErrorCode.LISTING_NOT_BUYABLE]
    if latest is None or latest.stock is None or latest.suppressed:
        return neutral
    if latest.normalised_errors is None or error_keys(latest.normalised_errors):
        return neutral
    return OUT_OF_STOCK if latest.stock == 0 else HAS_STOCK


def monitor_issue(
    listing: ListingRef,
    *,
    code: ErrorCode,
    field_path: str,
    seller_sku: str,
    job_id: uuid.UUID | None,
    message: str | None = None,
) -> NewIssue:
    """One advisory `monitor` row (module docstring); shared by the pass and the score-drop rule."""
    return NewIssue(
        listing_id=listing.id,
        marketplace=listing.marketplace,
        source=MONITOR_SOURCE,
        field_path=field_path,
        error_code=code.value,
        error_class=_error_class(code),
        retry_class=_retry_class(code),
        severity=SEVERITY[code],
        message=(message or MESSAGES[code])[:MESSAGE_MAX],
        dedupe_key=monitor_key(field_path, code, seller_sku),
        job_id=job_id,
        auto_fixable=False,
        fix_action=None,
        rule_id=None,
        marketplace_code=None,
    )


def _cleared(
    event: MonitorEvent,
    latest: SkuState | None,
    last_publish_at: datetime | None,
    baseline: SnapshotLike | None,
) -> bool:
    """B1's same-pass skip: the close condition already holds on a row newer than the event, so
    opening would close at once (a drift: the newer row is back at the baseline, or our own
    publish came after the event and the newer row after that publish)."""
    if latest is None or latest.created_at <= event.occurred_at:
        return False
    if event.kind is K.SUPPRESSED:
        return not latest.suppressed
    if event.kind is K.BUYABLE_LOST:
        return BUYABLE in latest.statuses
    if event.kind is K.CONTENT_DRIFT:
        if baseline is not None and content_matches(baseline, latest):
            return True
        return (
            last_publish_at is not None
            and last_publish_at > event.occurred_at
            and latest.created_at > last_publish_at
        )
    return False


def settle_drift(
    events: Sequence[MonitorEvent],
    new_sides: Mapping[uuid.UUID, SnapshotLike],
    baselines: Mapping[str, SnapshotLike],
) -> list[MonitorEvent]:
    """A `content_drift` whose row is back at the SKU's drift baseline (`content_matches`) is
    Kuinn's own content returning, not someone else's change: it becomes a timeline-only
    `content_changed` (`returned_to_baseline`), so it never re-raises the alert it should close.
    Every other event is kept as it is."""
    out: list[MonitorEvent] = []
    for event in events:
        side = None if event.snapshot_id is None else new_sides.get(event.snapshot_id)
        baseline = baselines.get(event.seller_sku)
        if (
            event.kind is K.CONTENT_DRIFT
            and side is not None
            and baseline is not None
            and content_matches(baseline, side)
        ):
            detail = {**event.detail, "returned_to_baseline": True}
            event = replace(
                event,
                kind=K.CONTENT_CHANGED,
                severity=EVENT_SEVERITY[K.CONTENT_CHANGED],
                detail=detail,
            )
        out.append(event)
    return out


def seen_cut(event_at: datetime, *, watermark: datetime, bound: datetime) -> datetime:
    """B1's cut-off `c`: the event time for an event at or before the window start, else the
    pass's `bound` (only an earlier attempt of this same job can have raised it)."""
    return event_at if event_at <= watermark else bound


def plan_monitor_items(
    events: Iterable[MonitorEvent],
    *,
    listing: ListingRef,
    seen: Mapping[str, datetime],
    watermark: datetime,
    bound: datetime,
    latest_by_sku: Mapping[str, SkuState],
    last_publish_at: datetime | None,
    job_id: uuid.UUID | None,
    baselines: Mapping[str, SnapshotLike] | None = None,
) -> list[NewIssue]:
    """The rows one pass opens or repeats on one Kuinn listing (module docstring), by key."""
    newest: dict[str, tuple[MonitorEvent, ErrorCode, str]] = {}
    for event in events:
        code = MONITOR_CODE.get(event.kind)
        if code is None or event.kind is K.SCORE_DROP or event.listing_id != listing.id:
            continue
        field_path = event_field(event)
        key = monitor_key(field_path, code, event.seller_sku)
        held = newest.get(key)
        if held is None or event.occurred_at > held[0].occurred_at:
            newest[key] = (event, code, field_path)
    rows: list[NewIssue] = []
    for key in sorted(newest):
        event, code, field_path = newest[key]
        last = seen.get(key)
        cut = seen_cut(event.occurred_at, watermark=watermark, bound=bound)
        if code is ErrorCode.LISTING_NOT_BUYABLE:
            # T41: a gone read raises this key between two passes, so its time is no pass's
            # bound; an event at or before it is older news
            cut = event.occurred_at
        if last is not None and last >= cut:
            continue
        baseline = None if baselines is None else baselines.get(event.seller_sku)
        latest = latest_by_sku.get(event.seller_sku)
        if _cleared(event, latest, last_publish_at, baseline):
            continue
        rows.append(
            monitor_issue(
                listing,
                code=code,
                field_path=field_path,
                seller_sku=event.seller_sku,
                job_id=job_id,
                message=not_buyable_text(latest) if event.kind is K.BUYABLE_LOST else None,
            )
        )
    return rows


def _fresh(latest: SkuState | None, row: OpenRow) -> SkuState | None:
    """The SKU's latest row when it was written after the alert was last raised, else None."""
    if latest is None or latest.created_at <= row.last_seen_at:
        return None
    return latest


def _drift_closes(
    row: OpenRow,
    fresh: SkuState,
    baseline: SnapshotLike | None,
    published_at: datetime | None,
) -> bool:
    if baseline is not None and content_matches(baseline, fresh):
        return True
    return (
        published_at is not None
        and published_at > row.last_seen_at
        and fresh.created_at > published_at
    )


def plan_closes(
    open_rows: Iterable[OpenRow],
    *,
    latest_by_sku: Mapping[str, SkuState],
    baselines: Mapping[str, SnapshotLike],
    last_publish_at: Mapping[uuid.UUID, datetime],
) -> list[tuple[uuid.UUID, str]]:
    """`(issue_id, resolution)` of each open `monitor` row whose close condition holds on a
    fresh snapshot (module docstring). `latest_by_sku` is read in the Inbox unit of work."""
    closes: list[tuple[uuid.UUID, str]] = []
    for row in open_rows:
        sku = sku_from_key(row.dedupe_key)
        if sku is None:
            continue
        fresh = _fresh(latest_by_sku.get(sku), row)
        if fresh is None:
            continue
        code = row.error_code
        if code == ErrorCode.LISTING_SUPPRESSED.value:
            if not fresh.suppressed:
                closes.append((row.id, MARKETPLACE_CLEARED))
        elif code == ErrorCode.LISTING_NOT_BUYABLE.value:
            if BUYABLE in fresh.statuses:
                closes.append((row.id, MARKETPLACE_CLEARED))
        elif code == ErrorCode.CONTENT_DRIFT.value and _drift_closes(
            row, fresh, baselines.get(sku), last_publish_at.get(row.listing_id)
        ):
            closes.append((row.id, REVALIDATED_CLEAN))
    return closes


def plan_texts(
    open_rows: Iterable[OpenRow], *, latest_by_sku: Mapping[str, SkuState]
) -> list[tuple[uuid.UUID, str]]:
    """`(issue_id, text)` of each open "not buyable" alert whose reason moved on a fresh snapshot
    that is still not buyable (0 units, then 5): such a read raises no event of its own."""
    texts: list[tuple[uuid.UUID, str]] = []
    for row in open_rows:
        if row.error_code != ErrorCode.LISTING_NOT_BUYABLE.value:
            continue
        sku = sku_from_key(row.dedupe_key)
        fresh = None if sku is None else _fresh(latest_by_sku.get(sku), row)
        if fresh is None or BUYABLE in fresh.statuses:
            continue
        text = not_buyable_text(fresh)
        if text != row.message:
            texts.append((row.id, text))
    return texts


async def apply_texts(uow: TenantUnitOfWork, texts: Sequence[tuple[uuid.UUID, str]]) -> int:
    """Write each planned text on its open row; the count written."""
    return sum(
        [int(await uow.listing_issues.set_open_message(row_id, text)) for row_id, text in texts]
    )


async def apply_monitor_items(uow: TenantUnitOfWork, rows: Sequence[NewIssue]) -> int:
    """Open or repeat each planned row (`upsert_open`); the count written."""
    for row in rows:
        await uow.listing_issues.upsert_open(row)
    return len(rows)


async def apply_closes(uow: TenantUnitOfWork, closes: Sequence[tuple[uuid.UUID, str]]) -> int:
    """Close each planned row (`close_open`, a compare-and-set: a row closed meanwhile counts
    0); the count closed."""
    closed = 0
    for issue_id, resolution in closes:
        closed += int(await uow.listing_issues.close_open(issue_id, resolution))
    return closed


# ---- V2 week 2, T41: a listing the marketplace no longer finds ----


def gone_text(seller_sku: str | None = None) -> str:
    """The alert of a listing (None) or of one of its sizes that Amazon no longer finds."""
    if seller_sku is None:
        return f"{GONE_PREFIX} this listing. {GONE_STEP}"
    return f"{GONE_PREFIX} one item of this listing, SKU {seller_sku[:GONE_SKU_MAX]}. {GONE_STEP}"


def is_gone_text(message: str) -> bool:
    return message.startswith(GONE_PREFIX)


async def raise_gone(
    uow: TenantUnitOfWork,
    *,
    listing: ListingRef,
    account_id: uuid.UUID,
    missing: frozenset[str],
    job_id: uuid.UUID | None,
) -> int:
    """Tell the seller about the SKUs in `missing`, which this read did not find although Kuinn
    once read them live (module docstring); the rows written. A not-found SKU stores no snapshot,
    so the daily pass cannot see it. The whole listing gone is one alert, on one SKU."""
    items = [i for i in await uow.listing_items.for_listing(listing.id) if i.item_role != "parent"]
    gone = sorted(
        i.seller_sku for i in items if i.seller_sku in missing and i.live_confirmed_at is not None
    )
    if not gone:
        return 0
    code = ErrorCode.LISTING_NOT_BUYABLE
    issues = uow.listing_issues
    key_of = {sku: monitor_key(LISTING_FIELD, code, sku) for sku in gone}
    held = {sku: await issues.open_row(listing.id, key) for sku, key in key_of.items()}
    told = {sku for sku, row in held.items() if row is not None and is_gone_text(row.message)}
    latest = await uow.listing_snapshots.latest_sides(account_id, gone, price_of=lambda _: None)
    dismissed: set[str] = set()
    for sku in gone:
        if held[sku] is not None:
            continue
        closed = await issues.latest_closed(listing.id, key_of[sku])
        if closed is None or not is_gone_text(closed.message):
            continue
        newest = latest.get(sku)
        if newest is None or newest.created_at <= closed.last_seen_at:
            dismissed.add(sku)  # closed by the seller, and Amazon has not shown it since
    whole = all(i.seller_sku in missing for i in items)
    targets = gone if not whole else [min(told or dismissed or gone)]
    written = 0
    for sku in targets:
        text = gone_text(None if whole else sku)
        row = held[sku]
        if row is not None and sku in told:
            if row.message != text:
                written += int(await issues.set_open_message(row.id, text))
        elif sku not in dismissed:
            await issues.upsert_open(
                monitor_issue(
                    listing,
                    code=code,
                    field_path=LISTING_FIELD,
                    seller_sku=sku,
                    job_id=job_id,
                    message=text,
                )
            )
            written += 1
    return written
