"""One plain answer per live listing (V2 week 2, T48). Pure: stored rows in, no I/O.

`good`: the marketplace shows it and buyers can buy it. `needs_you`: a problem is open; `reason`
is the first one. `not_read_since`: Kuinn cannot say, its last answered read (`last_read_at`) is
old. None (no answer): the marketplace never showed the listing, or still works on what was sent.
`kind` goes with `reason`: the open row's own (`issue_kind.row_kind`), and for a bad fact the one its
alert will have (`_FACT_KIND`).

The order of the rule:

1. never shown (`live_confirmed_at` NULL) or archived: None;
2. an **open problem** (`_rank`, its order: gone, hidden, buying stopped, not buyable, an error of
   the marketplace, another product number, a lost detail, a refused value, changed content):
   `needs_you`. It wins over an old read. Advice is no problem: a lower health score, or a
   warning of the marketplace that stops nothing;
3. paused, the account not connected, or the last answered read is late (`_late`):
   `not_read_since`;
4. nothing is open, so the marketplace's own facts decide (`_facts`: the newest stored read of each
   item), never Kuinn's status: a blocked, refused or edited listing the marketplace sells is
   `good`. A bad fact is `needs_you` before its alert is raised, unless the seller put that alert
   away and another item is on sale. That ends once a stored read after the alert's last raise
   showed the item on sale (`_away`): what stops it now is a new problem, and the next daily pass
   raises it. No item on sale is never `good`.

**Late.** Reads after a send are planned up to 48 h apart (`status_sync.DELTAS`), else daily. A
planned read more than `OVERDUE` ago is late. Else a read of the last `MONITOR_FRESH_S` is in time.
An older one is in time only inside its planned gap, counted from the last **answered** read: a
failed read also moves `next_sync_at`, but then the slot lies further away than the plan. The
enqueue clears `next_sync_at`; a `listing_status_sync` job in the queue (`reading`) then closes the
gap.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Final

from mkos_schemas.codes import ErrorCode

from app.core.seller_text import without_api_text
from app.repositories.listing_issues import KEPT_FIELD
from app.services.issue_kind import GONE, HIDDEN, NOT_FOR_SALE, OTHER, row_kind
from app.services.monitoring.compare import error_keys
from app.services.monitoring.events import (
    BUYABLE,
    MONITOR_FRESH_S,
    hidden,
)
from app.services.monitoring.inbox import (
    ASIN_FIELD,
    FACT_FIELDS,
    LISTING_FIELD,
    MESSAGES,
    MONITOR_SOURCE,
    STOP_TEXTS,
    STOPS,
    field_from_key,
    gone_text,
    is_gone_text,
    monitor_key,
    not_buyable_text,
    sku_from_key,
)
from app.services.status_sync import DAILY, SYNC_JITTER, WAITING, next_slot

if TYPE_CHECKING:
    from app.db.models.issues import ListingIssue
    from app.db.models.listings import Listing, ListingItem
    from app.repositories.listing_health import SnapshotSide

__all__ = [
    "GOOD",
    "NEEDS_YOU",
    "NOT_READ_SINCE",
    "PROBLEM",
    "PUT_AWAY_CODES",
    "ListingAnswer",
    "listing_answer",
]

GOOD: Final = "good"
NEEDS_YOU: Final = "needs_you"
NOT_READ_SINCE: Final = "not_read_since"
OVERDUE: Final = timedelta(hours=2)
FRESH: Final = timedelta(seconds=MONITOR_FRESH_S)
PROBLEM: Final = (
    "Amazon reports a problem with this listing. Check it in your Amazon seller account."
)
PUT_AWAY_CODES: Final = (ErrorCode.LISTING_SUPPRESSED, ErrorCode.LISTING_NOT_BUYABLE)
"""The monitor alerts whose dismissal the facts respect."""
_FACT_KIND: Final = {0: GONE, 1: HIDDEN, 3: NOT_FOR_SALE, 4: OTHER}
"""The kind of a bad fact, by its place among the problems (`_fact`)."""


@dataclass(frozen=True, slots=True)
class ListingAnswer:
    answer: str
    reason: str | None
    kind: str | None
    last_read_at: datetime | None


@dataclass(frozen=True, slots=True)
class _Fact:
    """What the newest stored read says of one item: `bad` None is on sale."""

    bad: tuple[int, str] | None
    put_away: bool = False


def _rank(row: ListingIssue) -> int | None:
    """The place of an open row among the problems (module docstring); None for advice."""
    code = row.error_code
    if code == ErrorCode.LISTING_SUPPRESSED:
        return 1
    if code == ErrorCode.LISTING_NOT_BUYABLE:
        if row.source == MONITOR_SOURCE and is_gone_text(row.message):
            return 0
        return 2 if row.message.startswith(STOP_TEXTS) else 3
    if row.source != MONITOR_SOURCE:
        return 4 if row.severity == "error" else None
    if code == ErrorCode.CONTENT_DRIFT:
        if row.field_path == ASIN_FIELD:
            return 5
        return 6 if row.field_path in FACT_FIELDS.values() else 8
    return 7 if code == ErrorCode.VALUE_NOT_ALLOWED else None


def _late(listing: Listing, *, reading: bool, now: datetime) -> bool:
    last, planned = listing.last_synced_at, listing.next_sync_at
    if last is None:
        return True
    if planned is not None and now - planned > OVERDUE:
        return True
    if now - last <= FRESH:
        return False
    polled = (listing.status == "published" and listing.marketplace_state != "live") or (
        listing.status == "failed" and listing.status_reason == "publish_partial"
    )
    gap = max((next_slot(listing.sync_poll_count) if polled else None) or DAILY, DAILY)
    gap += SYNC_JITTER
    if planned is not None:
        return planned - last > gap
    return not reading or now - last > gap + OVERDUE


def _away(
    newest: Sequence[ListingIssue], sold_at: Mapping[str, datetime]
) -> dict[str, ListingIssue]:
    """The dismissed rows that still count, by key. `last_seen_at`, not the time of the dismissal,
    is the cut: the daily pass compares with it too (`ListingIssueRepository.seen_at`). A gone
    alert stays: it can speak of other items too, and `_gone` compares it with each item's read."""
    out: dict[str, ListingIssue] = {}
    for row in newest:
        sold = sold_at.get(sku_from_key(row.dedupe_key) or "")
        ended = sold is not None and sold > row.last_seen_at and not is_gone_text(row.message)
        # a difference the seller accepted (T66) is no alert put away
        if row.status == "dismissed" and field_from_key(row.dedupe_key) != KEPT_FIELD and not ended:
            out[row.dedupe_key] = row
    return out


def _gone(item: ListingItem, side: SnapshotSide | None, told: Collection[ListingIssue]) -> bool:
    """Did the newest answer not find the item? No stored read is newer than that answer."""
    since = [row.last_seen_at for row in told]
    if item.marketplace_state == "removed":
        if item.state_changed_at is None:
            return side is None
        since.append(item.state_changed_at)
    return any(side is None or side.created_at <= at for at in since)


def _fact(
    listing: Listing,
    item: ListingItem,
    side: SnapshotSide | None,
    away: Mapping[str, ListingIssue],
    *,
    only: bool,
) -> _Fact | None:
    """The fact of one item; None when nothing is known of it that counts."""
    sku = item.seller_sku
    by_key = {code: away.get(monitor_key(LISTING_FIELD, code, sku)) for code in PUT_AWAY_CODES}
    stopped = by_key[ErrorCode.LISTING_NOT_BUYABLE]
    told = [r for r in away.values() if r.message == gone_text()]
    if stopped is not None and is_gone_text(stopped.message) and stopped not in told:
        told.append(stopped)
    if _gone(item, side, told):
        return _Fact((0, gone_text(None if only else sku)), put_away=stopped in told)
    if side is None:
        on_sale = listing.status == "published" and item.marketplace_state == "live"
        return _Fact(None) if on_sale else None
    bad: tuple[int, str] | None = None
    put_away = False
    if hidden(side):
        bad = (1, MESSAGES[ErrorCode.LISTING_SUPPRESSED])
        put_away = by_key[ErrorCode.LISTING_SUPPRESSED] is not None
    elif BUYABLE not in side.statuses or any(a in (side.enforced or {}) for a in STOPS):
        bad = (3, not_buyable_text(side))
        put_away = stopped is not None and stopped not in told
    elif listing.status != "published" and error_keys(side.normalised_errors or ()):
        bad = (4, PROBLEM)  # a published listing has its own row for each error
    shown = only or item.live_confirmed_at is not None or item.marketplace_state == "live"
    if bad is not None and not shown:
        return None  # a size the marketplace never showed says nothing about the listing
    return _Fact(bad, put_away)


def _facts(
    listing: Listing,
    items: Sequence[ListingItem],
    sides: Mapping[str, SnapshotSide],
    away: Mapping[str, ListingIssue],
) -> tuple[str, str | None, str | None] | None:
    """The answer of the marketplace's own facts, its reason and kind; None when they give none."""
    sold = [i for i in items if i.item_role != "parent"]
    found = [
        fact
        for item in sold
        if (fact := _fact(listing, item, sides.get(item.seller_sku), away, only=len(sold) == 1))
        is not None
    ]
    on_sale = any(fact.bad is None for fact in found)
    bad = [fact.bad for fact in found if fact.bad is not None and not (on_sale and fact.put_away)]
    if not bad:
        return (GOOD, None, None) if on_sale else None
    if listing.status == "published" and listing.marketplace_state in WAITING:
        return None  # sent again, and the marketplace has not finished with it
    first, reason = min(bad)
    if len(sold) == len(bad) and all(rank == 0 for rank, _text in bad):
        reason = gone_text()
    return NEEDS_YOU, reason, _FACT_KIND[first]


def listing_answer(
    listing: Listing,
    *,
    items: Sequence[ListingItem],
    sides: Mapping[str, SnapshotSide],
    account_active: bool,
    open_rows: Sequence[ListingIssue],
    newest: Sequence[ListingIssue],
    sold_at: Mapping[str, datetime],
    reading: bool,
    now: datetime,
) -> ListingAnswer | None:
    """The answer of one listing (module docstring). `sides`: the newest stored read of each SKU
    on the listing's account; `open_rows`: its open alerts; `newest`: the newest monitor row of
    each key of `PUT_AWAY_CODES`, whatever its status; `sold_at`: when a stored read last showed a
    SKU on sale, needed only for the SKUs of dismissed rows; `reading`: a status read is in the
    queue or runs."""
    if listing.live_confirmed_at is None or listing.archived_at is not None:
        return None
    read_at = listing.last_synced_at
    ranked = [(rank, r.created_at, r.id, r) for r in open_rows if (rank := _rank(r)) is not None]
    if ranked:
        first = min(ranked, key=lambda one: one[:3])[3]
        return ListingAnswer(NEEDS_YOU, without_api_text(first.message), row_kind(first), read_at)
    if (
        listing.paused_at is not None
        or not account_active
        or _late(listing, reading=reading, now=now)
    ):
        return ListingAnswer(NOT_READ_SINCE, None, None, read_at)
    said = _facts(listing, items, sides, _away(newest, sold_at))
    return None if said is None else ListingAnswer(*said, read_at)
