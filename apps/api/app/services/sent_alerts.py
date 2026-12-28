"""The one alert "Amazon does not show what you sent" (v2 week 2 T61), after the daily pass.

No marketplace call, no model call, and never a scan: the comparison of `services.sent_check` over
the stored reads. It runs once the pass has written its own alerts, in units of work of its own, so
its reads of the object store hold no transaction and its failure takes nothing from the pass.

**Raised** when, for one listing:
- `ALERT_AFTER` (72 h, the wait of a fix) passed since the marketplace took the newest send, and
  nothing is moving: no newer send, not paused, no fix of it still being checked;
- a field an alert may tell (`SentField.alertable`) is different or missing on the newest read, not
  older than `MONITOR_FRESH_S`, and was so already on a read `CONFIRM_AFTER` or more before it; both
  stored after the marketplace took the send. One odd read raises nothing;
- no other alert tells that field (`_is_told`): a content change or a lost detail of that item, open
  or put away by the seller, raised after the send; an open row of the marketplace itself; a fix of
  this very version that did not hold. A content alert tells the fields it names to the seller
  (`alert_changes.content_named`) and no other: a value that was wrong on the first read after the
  send already is not in it. When its reads are gone it tells the title at most.

One alert per listing, on its first item with a difference, key `sent_version`, a fixed text and no
value. While it is open nothing is written again, so an acknowledged one stays acknowledged. One
the seller put away stays away until the listing is sent again.

**Closed** (`revalidated_clean`) when a read newer than the alert shows, on every item sold, no
difference that is left to tell: Amazon shows what was sent, or a newer alert tells it now. A new
send alone closes nothing.

**A content alert from before the send** (T66) ends here too, not in the pass: a read newer than
the alert and the send shows every field it names as it was sent (`_holds`). While it is open it
tells those fields, so no second alert rises for them. A named field that was never sent, or that
Kuinn cannot compare, holds nothing; an alert whose reads are gone is held by any difference of its
item. With no record of the send there is nothing to compare: such a read ends it, as before T66.
An unread record (the store is down) or a send that is not settled ends nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.codes import ErrorCode

from app.adapters.error_map import adapter_source
from app.adapters.registry import snapshot_fact_counts, snapshot_twins
from app.adapters.snapshots import SentField
from app.services.alert_changes import content_named
from app.services.listing_health.mirror import MIRROR_SOURCE
from app.services.listing_snapshots import CONFIRM_AFTER
from app.services.monitoring.compare import ATTRIBUTE_PREFIX
from app.services.monitoring.events import MONITOR_FRESH_S
from app.services.monitoring.inbox import (
    CONTENT_FIELDS,
    FACT_FIELDS,
    MONITOR_SOURCE,
    REVALIDATED_CLEAN,
    SENT_FIELD,
    SENT_TEXT,
    TITLE_FIELD,
    ListingRef,
    field_from_key,
    monitor_issue,
    sku_from_key,
)
from app.services.sent_check import (
    ALERT_AFTER,
    COMPARED,
    NOT_RECORDED,
    PROBLEMS,
    Items,
    LastSend,
    Refused,
    added_up,
    judge,
    last_send,
    load_sent,
    refused_fields,
    settling,
)

if TYPE_CHECKING:
    from app.db.models.issues import ListingIssue
    from app.db.models.listing_health import ListingSnapshot
    from app.repositories.uow import TenantUnitOfWork

__all__ = ["check_account"]

OPEN: Final = "open"
DISMISSED: Final = "dismissed"
FRESH: Final = timedelta(seconds=MONITOR_FRESH_S)
TEXT_PATHS: Final = ("content.", "keywords.")
LISTINGS_AT_ONCE: Final = 25
"""The listings of one unit of work."""

Scope = Callable[[], AbstractAsyncContextManager["TenantUnitOfWork"]]


@dataclass(frozen=True, slots=True)
class _Due:
    """One listing to look at: what was sent, its item SKUs and the alerts that matter."""

    listing_id: uuid.UUID
    last: LastSend
    sent_at: datetime
    skus: tuple[str, ...]
    refused: Refused
    mine: ListingIssue | None
    """The newest `sent_version` row, whatever became of it."""
    others: tuple[ListingIssue, ...]
    older: tuple[ListingIssue, ...]
    """The open content alerts from before the send (T66)."""
    may_raise: bool


Named = Mapping[uuid.UUID, frozenset[str] | None]
"""A content alert -> the paths it names (`content_named`)."""
EVERY: Final = frozenset({"*"})
"""T66: what an alert from before the send names once its own reads are gone."""


def _is_told(field: SentField, row: ListingIssue, sku: str, marketplace: str, named: Named) -> bool:
    """Whether the alert `row` tells the difference of `field` on `sku`."""
    if row.source != MONITOR_SOURCE:  # the marketplace's own row, or a fix that did not hold
        if row.source == MIRROR_SOURCE and row.field_path.startswith(TEXT_PATHS):
            # it names the first text of the fix only, and tells them all
            return any(path.startswith(TEXT_PATHS) for path in field.covers)
        return row.field_path in field.covers
    if sku_from_key(row.dedupe_key) != sku:
        return False
    told = field_from_key(row.dedupe_key)
    if told == TITLE_FIELD and TITLE_FIELD in field.covers:
        return True
    if told in CONTENT_FIELDS:
        path = snapshot_twins(marketplace).get(field.path, field.path)
        paths = named.get(row.id) or ()
        return paths is EVERY or path in paths
    name = field.path.removeprefix(ATTRIBUTE_PREFIX)
    facts = snapshot_fact_counts(marketplace, [name])
    return told in {FACT_FIELDS[fact] for fact, count in facts.items() if count}


def _left(
    fields: Iterable[SentField],
    others: Sequence[ListingIssue],
    sku: str,
    marketplace: str,
    named: Named,
) -> frozenset[str]:
    """The paths of the differences that are left to tell."""
    return frozenset(
        f.path
        for f in fields
        if f.alertable
        and f.result in PROBLEMS
        and not any(_is_told(f, row, sku, marketplace, named) for row in others)
    )


def _older(row: ListingIssue, sent_at: datetime) -> bool:
    """T66: an open content alert the send came after."""
    return (
        row.source == MONITOR_SOURCE
        and row.status == OPEN
        and field_from_key(row.dedupe_key) in CONTENT_FIELDS
        and row.first_seen_at <= sent_at
    )


def _holds(field: SentField, named: frozenset[str] | None, marketplace: str) -> bool:
    """T66: whether `field` keeps a content alert that names the paths `named` open."""
    path = snapshot_twins(marketplace).get(field.path, field.path)
    return field.result in PROBLEMS and (named is None or path in named)


def _counts(row: ListingIssue, last: LastSend, sent_at: datetime) -> bool:
    """Whether an alert of another rule speaks of this send (module docstring)."""
    if row.source == MONITOR_SOURCE:
        return _older(row, sent_at) or (
            field_from_key(row.dedupe_key) != SENT_FIELD
            and row.status in (OPEN, DISMISSED)
            and row.first_seen_at > sent_at
        )
    if row.source == MIRROR_SOURCE:
        return row.status in (OPEN, DISMISSED) and row.listing_version_id in {
            s.version_id for s in last.used
        }
    return bool(row.status == OPEN)


async def _due(
    uow: TenantUnitOfWork, account_id: uuid.UUID, marketplace: str
) -> tuple[datetime, list[_Due]]:
    now = await uow.job_runs.db_now()
    published = await uow.listing_items.published_skus(account_id)
    ids = sorted(set(published.values()))
    if not ids:
        return now, []
    sends = {
        listing_id: last
        for listing_id, rows in (await uow.submissions.sends_of(ids)).items()
        if (last := last_send(rows)).state == COMPARED and last.at is not None
    }
    if not sends:
        return now, []
    drift = await uow.listing_issues.newest_of_codes(
        sorted(sends), MONITOR_SOURCE, [ErrorCode.CONTENT_DRIFT.value]
    )
    mine: dict[uuid.UUID, ListingIssue] = {}
    older: dict[uuid.UUID, list[ListingIssue]] = {}
    for row in drift:
        sent_at = sends[row.listing_id].at
        if sent_at is not None and _older(row, sent_at):
            older.setdefault(row.listing_id, []).append(row)
        if field_from_key(row.dedupe_key) != SENT_FIELD:
            continue
        held = mine.get(row.listing_id)
        # an open one first, then the newest: the first item with a difference can change
        if held is None or (row.status == OPEN, row.last_seen_at) > (
            held.status == OPEN,
            held.last_seen_at,
        ):
            mine[row.listing_id] = row
    wanted = [
        listing_id
        for listing_id, last in sends.items()
        if last.at is not None
        and (
            _open(mine.get(listing_id))
            or listing_id in older
            or _may_raise(mine.get(listing_id), last.at, now)
        )
    ]
    listings = {
        listing_id: row
        for listing_id, row in (await uow.listings.get_many(wanted)).items()
        if row.archived_at is None and row.paused_at is None and not settling(row)
    }
    if not listings:
        return now, []
    asked = sorted(listings)
    items = await uow.listing_items.for_listings(asked)
    refused = await refused_fields(uow, [s for i in asked for s in sends[i].used])
    others = [
        *drift,
        *await uow.listing_issues.open_for_source(asked, adapter_source(marketplace).value),
        *await uow.listing_issues.newest_of_codes(
            asked, MIRROR_SOURCE, [ErrorCode.FIX_VERIFY_FAILED.value]
        ),
    ]
    out = []
    for listing_id in asked:
        last = sends[listing_id]
        if last.at is None:  # pragma: no cover - left out above
            continue
        out.append(
            _Due(
                listing_id,
                last,
                last.at,
                tuple(
                    i.seller_sku
                    for i in items
                    if i.listing_id == listing_id
                    and i.item_role != "parent"
                    and published.get(i.seller_sku) == listing_id
                ),
                refused,
                mine.get(listing_id),
                tuple(
                    row
                    for row in others
                    if row.listing_id == listing_id and _counts(row, last, last.at)
                ),
                tuple(older.get(listing_id, ())),
                _may_raise(mine.get(listing_id), last.at, now),
            )
        )
    return now, out


def _open(row: ListingIssue | None) -> bool:
    return row is not None and row.status == OPEN


def _may_raise(row: ListingIssue | None, sent_at: datetime, now: datetime) -> bool:
    """The wait is over, and the seller did not put this alert away since the send."""
    if now - sent_at < ALERT_AFTER:
        return False
    return row is None or row.status != DISMISSED or row.first_seen_at <= sent_at


async def _close_older(
    uow: TenantUnitOfWork, due: _Due, items: Items, *, account_id: uuid.UUID, marketplace: str
) -> int:
    """How many content alerts from before the send ended (module docstring); `items` is empty when
    there is no record of the send."""
    by_sku = {sku: row for row in due.older if (sku := sku_from_key(row.dedupe_key)) is not None}
    if not by_sku:
        return 0
    reads = await uow.listing_snapshots.reads_after(account_id, sorted(by_sku), after=due.sent_at)
    closed = 0
    for row in due.older:
        sku = sku_from_key(row.dedupe_key)
        read = None if sku is None else reads.get(sku)
        if sku is None or read is None or read.created_at <= row.last_seen_at:
            continue
        if sku in items:
            named = await content_named(uow, row, account_id)
            fields = judge(marketplace, items[sku], read, full=due.last.full)
            if any(_holds(field, named, marketplace) for field in fields):
                continue
        closed += int(await uow.listing_issues.close_open(row.id, REVALIDATED_CLEAN))
    return closed


async def _one(
    uow: TenantUnitOfWork,
    due: _Due,
    items: Items,
    *,
    account_id: uuid.UUID,
    marketplace: str,
    job_id: uuid.UUID,
    now: datetime,
) -> tuple[int, int]:
    """`(opened, closed)` of one listing (module docstring)."""
    skus = [sku for sku in due.skus if sku in items]
    named: dict[uuid.UUID, frozenset[str] | None] = {}

    def left(reads: Mapping[str, ListingSnapshot]) -> dict[str, frozenset[str]]:
        found = {
            sku: _left(
                judge(marketplace, items[sku], read, full=due.last.full),
                due.others,
                sku,
                marketplace,
                named,
            )
            for sku, read in reads.items()
        }
        return {sku: paths for sku, paths in sorted(found.items()) if paths}

    newest = await uow.listing_snapshots.reads_after(account_id, skus, after=due.sent_at)
    if not newest:
        return 0, 0
    differ = left(newest)
    for row in due.others:  # what a content alert names is read only for an item that differs
        if (
            row.source == MONITOR_SOURCE
            and field_from_key(row.dedupe_key) in CONTENT_FIELDS
            and sku_from_key(row.dedupe_key) in differ
        ):
            said = await content_named(uow, row, account_id)
            named[row.id] = EVERY if said is None and _older(row, due.sent_at) else said
    if due.mine is not None and _open(due.mine):
        told = sku_from_key(due.mine.dedupe_key)
        own = newest.get(told) if told in skus and told is not None else None
        times = [own.created_at] if own is not None else [r.created_at for r in newest.values()]
        if len(newest) < len(skus) or max(times) <= due.mine.last_seen_at or left(newest):
            return 0, 0
        return 0, int(await uow.listing_issues.close_open(due.mine.id, REVALIDATED_CLEAN))
    if not due.may_raise:
        return 0, 0
    fresh = {sku: read for sku, read in newest.items() if now - read.created_at <= FRESH}
    wrong = left(fresh)
    if not wrong:
        return 0, 0
    fix = await uow.optimization_versions.open_for_listing(due.listing_id)
    if fix is not None and fix.state == "published":
        return 0, 0  # the check of the fix tells first
    earlier = await uow.listing_snapshots.reads_after(
        account_id,
        sorted(wrong),
        after=due.sent_at,
        fetched_before=min(fresh[sku].fetched_at for sku in wrong) - CONFIRM_AFTER,
    )
    before = left(earlier)
    held = [sku for sku, paths in wrong.items() if paths & before.get(sku, frozenset())]
    if not held:
        return 0, 0
    await uow.listing_issues.upsert_open(
        monitor_issue(
            ListingRef(due.listing_id, marketplace),
            code=ErrorCode.CONTENT_DRIFT,
            field_path=SENT_FIELD,
            seller_sku=held[0],
            job_id=job_id,
            message=SENT_TEXT,
        )
    )
    return 1, 0


async def check_account(
    scope: Scope, *, account_id: uuid.UUID, marketplace: str, job_id: uuid.UUID
) -> dict[str, Any]:
    """Open and close the alert over one account; the counts for the job's result."""
    async with scope() as uow:
        now, due = await _due(uow, account_id, marketplace)
    opened = closed = compared = 0
    for start in range(0, len(due), LISTINGS_AT_ONCE):
        chunk = due[start : start + LISTINGS_AT_ONCE]
        records = await load_sent([s.payload_key for d in chunk for s in d.last.used])
        ready = []
        for one in chunk:
            state, items = added_up(one.last, records, one.refused)
            if state == COMPARED or (state == NOT_RECORDED and one.older):
                ready.append((one, items))
        if not ready:
            continue
        compared += sum(bool(items) for _, items in ready)
        async with scope() as uow:
            for one, items in ready:
                closed += await _close_older(
                    uow, one, items, account_id=account_id, marketplace=marketplace
                )
                if not items:
                    continue
                more, less = await _one(
                    uow,
                    one,
                    items,
                    account_id=account_id,
                    marketplace=marketplace,
                    job_id=job_id,
                    now=now,
                )
                opened += more
                closed += less
    return {"sent_compared": compared, "sent_opened": opened, "sent_closed": closed}
