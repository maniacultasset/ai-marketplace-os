"""The monitoring pass (v2-4 PR-2; V2-W2 design 4, 5, 6.4): one `monitor_pass` job per active
Amazon account, on the `scan` queue.

**No Amazon read.** The pass reads only the `listing_snapshots` rows status sync already stores
(about one per published SKU a day, design 4.1). A SKU whose newest row is older than
`MONITOR_FRESH_S` is only counted (`skus_stale`); the refresh read (PR-4) is out of Week 2.

`run_monitor_pass(ctx)`, payload `{marketplace_account_id}`:
1. gate: `monitoring_gate` for the job's tenant (both switches) -> `stopped` `switch_off` /
   `health_off`, nothing read or written; an account that is gone or not `active` ->
   `stopped` `account_inactive`;
2. the window `(after, until]` on `created_at` (DB clock): from the last succeeded pass's
   `watermark` minus `MONITOR_WINDOW_OVERLAP_S` (first pass: `MONITOR_FIRST_WINDOW_S` back, plus
   each SKU's newest row when it is already suppressed, B7), never more than
   `MONITOR_STALE_DAYS` back; `until` is the database's `now()`;
3. events: every row of the window with the SKU's previous row through `events.classify`
   (`compare_snapshots`; drift on any `CONTENT_PATHS` key; our own publish in the window makes
   it `content_published`);
4. Inbox, Kuinn listings only (published, not archived): `plan_monitor_items` opens or repeats
   `monitor` rows (advisory and inert: they never block publish or move a listing status), and
   `plan_closes` closes open rows that a fresh snapshot verifies;
5. re-score: the SKUs with a `RESCORE_KINDS` event, on their newest snapshot, minus snapshots
   already scanned, up to `rescan_headroom` (the monitor's share of the brand's scan budget, of
   the platform scan budget and of the live-scan cap), as normal `health_scan` jobs (`request_scans`, reason `monitor`, no
   user): no Amazon read (`snapshot_scan_inputs`), and no model call or reservation here. A
   listing with no event gets no scan (DOC 2.14: unchanged listings make no model call). Picks
   over the share or refused by the budget go to the result's `pending_rescans` and are offered
   again by the next pass (`rescore.pending_in`), still on the SKU's newest snapshot. A row of a
   watched read (V2 week 2 T40: an edited, refused or blocked listing) opens and closes alerts
   like any other, but its change is never re-scored.

After that transaction, `services.sent_alerts.check_account` (V2 week 2 T61) compares what the seller
sent with the newest reads, in units of work of its own; its failure is logged and leaves the pass
as it is. It also ends the content alerts from before our newest send (T66, `_unproven`).

The pass never writes `agent_runs` (the scans it enqueues tag their own, feature `health_scan`).
One transaction: a failure rolls the pass back and the retry repeats it (opens dedupe by key,
closes are compare-and-set, a live scan is returned, not queued again).

`app.workers.periodic.schedule_monitor_pass()` is the daily periodic: one job per
`(tenant, account)` of `monitor_targets` for which monitoring is on, keyed by account and UTC day
(`monitor_job_key`).
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.codes import ErrorCode

from app.adapters.error_map import adapter_source
from app.adapters.registry import (
    snapshot_enforced,
    snapshot_fact_counts,
    snapshot_own_paths,
    snapshot_price,
    snapshot_shown_keys,
    snapshot_stock,
)
from app.adapters.snapshots import value_digest
from app.core.config import get_settings
from app.core.logging import get_logger
from app.repositories.jobs import MONITOR_ENTITY, MONITOR_PENDING, MONITOR_WATERMARK
from app.repositories.listing_health import SnapshotEventRow, SnapshotSide
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services import sent_alerts
from app.services.budget import BudgetExceededError
from app.services.listing_health.scans import ScanTargetIn, request_scans
from app.services.monitoring.compare import ATTRIBUTE_PREFIX, differing_paths
from app.services.monitoring.events import (
    MONITOR_FIRST_WINDOW_S,
    MONITOR_FRESH_S,
    MONITOR_MAX_SKUS,
    MONITOR_PUBLISH_GRACE_S,
    MONITOR_STALE_DAYS,
    MONITOR_WINDOW_OVERLAP_S,
    SHOWN_KINDS,
    MonitorEvent,
    MonitorEventKind,
    ShownRead,
    asin_before_raise,
    classify_rows,
    follows_told_change,
    own_windows,
    photos_before_raise,
)
from app.services.monitoring.gate import monitoring_gate
from app.services.monitoring.inbox import (
    ASIN_FIELD,
    ATTRIBUTES_FIELD,
    CONTENT_FIELDS,
    FACT_FIELDS,
    MONITOR_SOURCE,
    PRODUCT_TYPE_PATH,
    SHOWN_FIELDS,
    AlertRef,
    ListingRef,
    apply_closes,
    apply_monitor_items,
    apply_texts,
    event_code,
    event_field,
    field_from_key,
    monitor_key,
    only_type_moved,
    plan_closes,
    plan_monitor_items,
    plan_texts,
    settle_drift,
    sku_from_key,
)
from app.services.monitoring.rescore import (
    RescanRef,
    pending_in,
    pending_out,
    pick_rescans,
    rescan_headroom,
)
from app.services.resolution.reassign import CATEGORY_PATH, named_type
from app.workers.registry import JobContext, Outcome

if TYPE_CHECKING:
    from app.db.models.issues import ListingIssue

log = get_logger(__name__)

__all__ = ["ACCOUNT_INACTIVE", "monitor_account", "monitor_job_key", "run_monitor_pass"]

ACCOUNT_INACTIVE: Final = "account_inactive"
ACTIVE: Final = "active"
SENT_CHECK_MAX_S: Final[float] = 300
"""T61: the most time the check of what was sent takes of the job's own limit."""
WATCH_ORIGIN: Final = "monitor"
"""The `listing_snapshots.origin` of a watched read (`app.workers.status_sync`, T40)."""


def _account_id(ctx: JobContext) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(ctx.payload.get("marketplace_account_id")))
    except (TypeError, ValueError):
        return None


def _stopped(stop: str) -> Outcome:
    return Outcome("succeeded", {"stopped": stop})


def _window(watermark: datetime | None, until: datetime) -> tuple[datetime, datetime]:
    if watermark is None:
        after = until - timedelta(seconds=MONITOR_FIRST_WINDOW_S)
    else:
        after = watermark - timedelta(seconds=MONITOR_WINDOW_OVERLAP_S)
    return max(after, until - timedelta(days=MONITOR_STALE_DAYS)), until


async def platform_scan_committed(day: date, reservation: Decimal) -> Decimal:
    """Every tenant's scan spend today plus open reservations, plus `reservation` per queued
    scan, in one short read-only platform session (the monitor's platform share). The read is
    `app.workers.budget.platform_scan_committed`: repo rule R5 keeps the cross-tenant session in
    the budget worker module."""
    from app.workers.budget import platform_scan_committed as committed

    return await committed(day, reservation)


def _with_first_rows(
    rows: list[SnapshotEventRow], suppressed: list[SnapshotEventRow]
) -> list[SnapshotEventRow]:
    seen = {r.snapshot_id for r in rows}
    return [*rows, *(r for r in suppressed if r.snapshot_id not in seen)]


OTHER_IMAGES: Final = "other_images"
"""T51: the one counted fact: its way back is the count from before the alert."""


def _first_raises(
    open_rows: Sequence[ListingIssue],
    events: Sequence[MonitorEvent],
    kuinn_listings: frozenset[uuid.UUID],
    until: datetime,
) -> dict[AlertRef, datetime]:
    """V2 week 2 T52, T51, T53: when each open alert on an ASIN, a lost fact or what the marketplace
    shows was first raised, and `until` for each one this pass may open."""
    own_rule = {ASIN_FIELD, *FACT_FIELDS.values(), *SHOWN_FIELDS.values()}
    raised: dict[AlertRef, datetime] = {}
    for row in open_rows:
        field, sku = field_from_key(row.dedupe_key), sku_from_key(row.dedupe_key)
        if field in own_rule and sku is not None:
            raised[(row.listing_id, sku, field)] = row.first_seen_at
    for event in events:
        listing = event.listing_id
        if (
            event.kind in (MonitorEventKind.ASIN_CHANGED, MonitorEventKind.FACT_LOST, *SHOWN_KINDS)
            and listing is not None
            and listing in kuinn_listings
        ):
            raised.setdefault((listing, event.seller_sku, event_field(event)), until)
    return raised


def _fact_count(marketplace: str, side: SnapshotSide, fact: str) -> int:
    """How many members of `fact` the row has; 0 when its attributes are not recorded: unknown is
    never back."""
    names = [
        path.removeprefix(ATTRIBUTE_PREFIX)
        for path in side.field_digests or {}
        if path.startswith(ATTRIBUTE_PREFIX)
    ]
    return snapshot_fact_counts(marketplace, names).get(fact, 0)


def _loss_over(event: MonitorEvent, rows: Sequence[SnapshotEventRow], marketplace: str) -> bool:
    """T51: a later row of the window (`rows`, oldest first) has the lost fact back. If it is
    missing again on the newest row, that is a new loss, which waits for its own second read."""
    if event.kind is not MonitorEventKind.FACT_LOST:
        return False
    fact = str(event.detail["fact"])
    mine = [r.new for r in rows if r.seller_sku == event.seller_sku]
    at = next(i for i, side in enumerate(mine) if side.snapshot_id == event.snapshot_id)
    had = mine[at].missing_facts[fact].get("had")
    return isinstance(had, int) and any(
        _fact_count(marketplace, side, fact) >= had for side in mine[at + 1 :]
    )


def _own_change_told(
    event: MonitorEvent,
    *,
    told: frozenset[tuple[uuid.UUID | None, str]],
    latest: Mapping[str, SnapshotSide],
    baselines: Mapping[str, SnapshotSide],
    own_paths: Mapping[str, str],
) -> bool:
    """T53: the marketplace shows another title or image because the seller's own one changed
    outside Kuinn. When an open content alert (`told`) already says so, this is no second one."""
    part, sku = SHOWN_KINDS.get(event.kind), event.seller_sku
    if part is None or (event.listing_id, sku) not in told:
        return False
    path = own_paths.get(part)
    if path is None or sku not in latest or sku not in baselines:
        return False
    now, sent = latest[sku].field_digests, baselines[sku].field_digests
    return now is not None and sent is not None and now.get(path) != sent.get(path)


async def _following(
    uow: TenantUnitOfWork,
    *,
    account_id: uuid.UUID,
    marketplace: str,
    events: Sequence[MonitorEvent],
    shown_rows: Mapping[str, Sequence[tuple[datetime, Mapping[str, str]]]],
) -> frozenset[tuple[str, uuid.UUID | None, MonitorEventKind]]:
    """T53: `(SKU, row, kind)` of each event of another shown title or image that only follows a
    change the seller knows (`follows_told_change`), whatever became of the alert of that one."""
    asked = [e for e in events if e.kind in SHOWN_KINDS and e.seller_sku in shown_rows]
    skus = sorted({e.seller_sku for e in asked})
    if not skus:
        return frozenset()
    owns = await uow.listing_snapshots.own_history(
        account_id, skus, paths=snapshot_own_paths(marketplace)
    )
    found = set()
    for event in asked:
        sku, part = event.seller_sku, SHOWN_KINDS[event.kind]
        history = []
        for at, shown in shown_rows[sku]:
            own, asin = owns.get(sku, {}).get(at, ({}, None))
            history.append(ShownRead(at, shown.get(part), own.get(part), asin))
        if follows_told_change(history, event.occurred_at):
            found.add((sku, event.snapshot_id, event.kind))
    return frozenset(found)


def _put_right(
    part: str,
    history: Sequence[tuple[datetime, str | None]],
    newest: SnapshotSide,
    seen_at: datetime | None,
    published_at: datetime | None,
) -> bool:
    """T53: the shown value is right though it is not the one from before: a title that is the
    seller's own, or, after our own publish, any value but the one the open alert told."""
    shown = newest.shown.get(part)
    if shown is None:
        return False
    if part == "title" and shown == (newest.field_digests or {}).get("title"):
        return True
    if seen_at is None or published_at is None or not seen_at < published_at < newest.created_at:
        return False
    told = next((v for at, v in reversed(history) if at <= seen_at and v is not None), None)
    return told is not None and shown != told


async def _restored(
    uow: TenantUnitOfWork,
    *,
    account_id: uuid.UUID,
    marketplace: str,
    raised: Mapping[AlertRef, datetime],
    shown_rows: Mapping[str, Sequence[tuple[datetime, Mapping[str, str]]]],
    latest: Mapping[str, SnapshotSide],
    until: datetime,
    seen: Mapping[AlertRef, datetime],
    last_publish: Mapping[uuid.UUID, datetime],
) -> frozenset[AlertRef]:
    """The alerts of `raised` whose value from before the raise is on the SKU's newest row: the
    ASIN itself (`asin_before_raise`), the count of extra photos, or any member of another fact.
    The stored rows are read only for an ASIN or extra photos. An ASIN alert this pass may open
    (raised at `until`) has one more way back: the ASIN from before the SKU's last alert, which the
    seller knows as the right one, else the one from before a change nobody told. The title and the
    image the marketplace shows (T53, their rows in `shown_rows`) follow the ASIN's rule, and
    `_put_right`; `seen` is when each open alert was last raised."""
    part_of = {field: part for part, field in SHOWN_FIELDS.items()}
    asins = sorted({sku for _, sku, field in raised if field == ASIN_FIELD})
    photos = sorted({sku for _, sku, field in raised if field == FACT_FIELDS[OTHER_IMAGES]})
    asin_rows, photo_rows, passes = {}, {}, []
    if asins:
        asin_rows = await uow.listing_snapshots.asin_history(account_id, asins)
    if photos:
        photo_rows = await uow.listing_snapshots.missing_facts_history(account_id, photos)
    told: dict[AlertRef, datetime] = {}
    for ref in sorted(
        r for r, at in raised.items() if (r[2] == ASIN_FIELD or r[2] in part_of) and at == until
    ):
        last = await uow.listing_issues.latest_closed(
            ref[0], monitor_key(ref[2], ErrorCode.CONTENT_DRIFT, ref[1])
        )
        if last is None:
            continue
        sent = last_publish.get(ref[0])
        # what the marketplace showed before we sent the listing again is no longer the right one
        if ref[2] == ASIN_FIELD or sent is None or sent < last.first_seen_at:
            told[ref] = last.first_seen_at
    if asins or photos or shown_rows:
        since = min([*raised.values(), *told.values()]) - timedelta(
            days=MONITOR_STALE_DAYS
        )  # the longest window
        passes = await uow.job_runs.monitor_watermarks(account_id, since=since)
    fact_of = {field: fact for fact, field in FACT_FIELDS.items()}
    found: set[AlertRef] = set()
    for ref, at in raised.items():
        _, sku, field = ref
        newest = latest.get(sku)
        if newest is None:
            continue
        if field == ASIN_FIELD or field in part_of:
            part = part_of.get(field)
            history: Sequence[tuple[datetime, str | None]]
            if part is None:
                history = asin_rows.get(sku, [])
            else:
                history = [(t, keys.get(part)) for t, keys in shown_rows.get(sku, [])]
                sent = last_publish.get(ref[0])
                if _put_right(part, history, newest, seen.get(ref), sent):
                    found.add(ref)
                    continue
            asin_before, untold = asin_before_raise(history, raised_at=at, passes=passes)
            right = {asin_before}
            if ref in told:
                right.add(asin_before_raise(history, raised_at=told[ref], passes=passes)[0])
            elif at == until:
                right.add(untold)
            # an unknown read says nothing, so the last known ASIN counts
            now = next((asin for _, asin in reversed(history) if asin is not None), None)
            if now is not None and now in right:
                found.add(ref)
            continue
        fact, count = fact_of[field], 1
        if fact == OTHER_IMAGES:
            before = photos_before_raise(
                photo_rows.get(sku, []), fact=fact, raised_at=at, passes=passes
            )
            if before is None:
                continue
            count = before
        if _fact_count(marketplace, newest, fact) >= count:
            found.add(ref)
    return frozenset(found)


def _type_drift(event: MonitorEvent) -> bool:
    return event.kind is MonitorEventKind.CONTENT_DRIFT and only_type_moved(
        event.detail.get("paths")
    )


async def _type_told(
    uow: TenantUnitOfWork,
    *,
    marketplace: str,
    events: Sequence[MonitorEvent],
    open_rows: Sequence[ListingIssue],
    latest: Mapping[str, SnapshotSide],
    baselines: Mapping[str, SnapshotSide],
) -> frozenset[tuple[uuid.UUID, str]]:
    """V2 week 2 T54: each `(listing, SKU)` whose product type of the newest row is the one that
    status sync's open category row names. That row says what to do about it, so the pass tells
    nothing a second time. Without such a row (a watched listing, a type we never sent, another
    size) the pass is the one that tells. Read only when a product type is all that moved."""
    asked = {(e.listing_id, e.seller_sku) for e in events if _type_drift(e)}
    for row in open_rows:
        sku = sku_from_key(row.dedupe_key)
        if (
            sku is not None
            and row.error_code == ErrorCode.CONTENT_DRIFT.value
            and field_from_key(row.dedupe_key) == ATTRIBUTES_FIELD
            and sku in latest
            and sku in baselines
            and only_type_moved(differing_paths(baselines[sku], latest[sku]))
        ):
            asked.add((row.listing_id, sku))
    listings = sorted({listing for listing, _ in asked if listing is not None})
    if not listings:
        return frozenset()
    told = await uow.listing_issues.open_for_source(listings, adapter_source(marketplace).value)
    named = {
        row.listing_id: value_digest(kind)
        for row in told
        if row.error_code == ErrorCode.CATEGORY_MISMATCH.value
        and row.field_path == CATEGORY_PATH
        and (kind := named_type(row.message)) is not None
    }
    return frozenset(
        (listing, sku)
        for listing, sku in asked
        if listing in named
        and sku in latest
        and (latest[sku].field_digests or {}).get(PRODUCT_TYPE_PATH) == named[listing]
    )


async def _unproven(
    uow: TenantUnitOfWork,
    open_rows: Sequence[ListingIssue],
    last_publish: Mapping[uuid.UUID, datetime],
) -> frozenset[uuid.UUID]:
    """T66: the open content alerts from before our newest send, which end only when a read shows
    what was sent (`sent_alerts`). The sends are read only when there is such a row."""
    asked = [
        row
        for row in open_rows
        if row.error_code == ErrorCode.CONTENT_DRIFT.value
        and field_from_key(row.dedupe_key) in CONTENT_FIELDS
        and (sent := last_publish.get(row.listing_id)) is not None
        and row.first_seen_at <= sent
    ]
    if not asked:
        return frozenset()
    sends = await uow.submissions.sends_of([row.listing_id for row in asked])
    return frozenset(row.id for row in asked if row.listing_id in sends)


async def monitor_account(
    uow: TenantUnitOfWork,
    *,
    account_id: uuid.UUID,
    marketplace: str,
    job_id: uuid.UUID,
    settings: Any,
) -> dict[str, Any]:
    """One pass over one account (module docstring, steps 2-5); the job result."""
    from app.workers.budget import HEALTH_SCAN_RESERVATION_USD

    price_of = partial(snapshot_price, marketplace)
    enforced_of = partial(snapshot_enforced, marketplace)
    shown_of = partial(snapshot_shown_keys, marketplace)
    until = await uow.job_runs.db_now()
    watermark = await uow.job_runs.latest_monitor_watermark(account_id)
    after, until = _window(watermark, until)
    snaps = uow.listing_snapshots
    rows = await snaps.changed_since(
        account_id, after, until, price_of=price_of, enforced_of=enforced_of, shown_of=shown_of
    )
    if watermark is None:
        rows = _with_first_rows(
            rows,
            await snaps.latest_suppressed(account_id, price_of=price_of, enforced_of=enforced_of),
        )

    kuinn = await uow.listing_items.published_skus(account_id)  # SKU -> listing
    kuinn_listings = frozenset(kuinn.values())
    monitored = await snaps.monitored_latest(
        account_id, MONITOR_STALE_DAYS, kuinn, limit=MONITOR_MAX_SKUS
    )
    stale_before = until - timedelta(seconds=MONITOR_FRESH_S)
    skus_stale = sum(
        1 for m in monitored if m.latest_created_at is None or m.latest_created_at < stale_before
    )

    # 3. events
    own = await uow.job_runs.publishes_between(own_windows(rows))
    events = classify_rows(rows, own)

    # 4. Inbox (Kuinn listings only); a drift back at the baseline is our content returning
    latest = await snaps.latest_sides(
        account_id,
        list(kuinn),
        price_of=price_of,
        stock_of=partial(snapshot_stock, marketplace),
        enforced_of=enforced_of,
        shown_of=shown_of,
    )
    last_publish = await uow.job_runs.last_publish_at(sorted(kuinn_listings))
    open_rows = await uow.listing_issues.open_for_source(sorted(kuinn_listings), MONITOR_SOURCE)
    since: dict[str, datetime | None] = {
        sku: last_publish.get(row.listing_id)
        for row in open_rows
        if row.error_code == ErrorCode.CONTENT_DRIFT.value
        and field_from_key(row.dedupe_key) in CONTENT_FIELDS
        and (sku := sku_from_key(row.dedupe_key)) is not None
    }
    for event in events:
        if event.kind is MonitorEventKind.CONTENT_DRIFT and event.listing_id is not None:
            since.setdefault(event.seller_sku, last_publish.get(event.listing_id))
    baselines = await snaps.drift_baselines(
        account_id, since, price_of=price_of, landing_s=MONITOR_PUBLISH_GRACE_S
    )
    events = settle_drift(events, {r.snapshot_id: r.new for r in rows}, baselines)
    content_told = frozenset(
        {
            (e.listing_id, e.seller_sku)
            for e in events
            if e.kind is MonitorEventKind.CONTENT_DRIFT and e.listing_id is not None
        }
        | {
            (row.listing_id, sku)
            for row in open_rows
            if row.error_code == ErrorCode.CONTENT_DRIFT.value
            and field_from_key(row.dedupe_key) in CONTENT_FIELDS
            and (sku := sku_from_key(row.dedupe_key)) is not None
        }
    )
    seen_shown = {
        (row.listing_id, sku, field): row.last_seen_at
        for row in open_rows
        if (field := field_from_key(row.dedupe_key)) in SHOWN_FIELDS.values()
        and (sku := sku_from_key(row.dedupe_key)) is not None
    }
    raised = _first_raises(open_rows, events, kuinn_listings, until)
    shown_skus = sorted({sku for _, sku, field in raised if field in SHOWN_FIELDS.values()})
    shown_rows = (
        await snaps.shown_history(account_id, shown_skus, shown_of=shown_of) if shown_skus else {}
    )
    following = await _following(
        uow,
        account_id=account_id,
        marketplace=marketplace,
        events=events,
        shown_rows=shown_rows,
    )
    restored = await _restored(
        uow,
        account_id=account_id,
        marketplace=marketplace,
        raised=raised,
        shown_rows=shown_rows,
        latest=latest,
        until=until,
        seen=seen_shown,
        last_publish=last_publish,
    )
    type_told = await _type_told(
        uow,
        marketplace=marketplace,
        events=events,
        open_rows=open_rows,
        latest=latest,
        baselines=baselines,
    )
    opened = 0
    by_listing: dict[uuid.UUID, list[MonitorEvent]] = {}
    for event in events:
        if _loss_over(event, rows, marketplace):
            continue
        if _type_drift(event) and (event.listing_id, event.seller_sku) in type_told:
            continue
        if (event.seller_sku, event.snapshot_id, event.kind) in following:
            continue
        if _own_change_told(
            event,
            told=content_told,
            latest=latest,
            baselines=baselines,
            own_paths=snapshot_own_paths(marketplace),
        ):
            continue
        if event.listing_id in kuinn_listings and event.listing_id is not None:
            by_listing.setdefault(event.listing_id, []).append(event)
    for listing_id, mine in sorted(by_listing.items(), key=lambda kv: str(kv[0])):
        keys = [
            monitor_key(event_field(e), code, e.seller_sku)
            for e in mine
            if (code := event_code(e)) is not None
        ]
        planned = plan_monitor_items(
            mine,
            listing=ListingRef(listing_id, marketplace),
            seen=await uow.listing_issues.seen_at(listing_id, keys),
            # the previous pass's own watermark, never `after` (which reaches the overlap back):
            # an overlap row that pass already counted must not be raised again
            watermark=watermark if watermark is not None else after,
            bound=until,
            latest_by_sku=latest,
            last_publish_at=last_publish.get(listing_id),
            job_id=job_id,
            baselines=baselines,
            restored=restored,
        )
        opened += await apply_monitor_items(uow, planned)
    # re-read: this pass's own upserts moved `last_seen_at` of the rows they repeated
    open_rows = await uow.listing_issues.open_for_source(sorted(kuinn_listings), MONITOR_SOURCE)
    closes = plan_closes(
        open_rows,
        latest_by_sku=latest,
        baselines=baselines,
        last_publish_at=last_publish,
        restored=restored,
        type_told=type_told,
        unproven=await _unproven(uow, open_rows, last_publish),
    )
    closed = await apply_closes(uow, closes)
    await apply_texts(uow, plan_texts(open_rows, latest_by_sku=latest))

    # 5. re-score (Kuinn SKUs with a content event, plus the previous pass's leftovers; unchanged
    # listings get no scan). Only the picked snapshots are checked for an existing scan. T40: a
    # watched read never asks for one: its listing is being edited, or waits for the seller.
    # The pick lands on the SKU's newest row, so a SKU whose newest row is a watched one is out too.
    looked = {r.snapshot_id for r in rows if r.origin == WATCH_ORIGIN}
    newest_origin = {r.seller_sku: r.origin for r in rows}  # the rows come oldest first
    watched = {sku for sku, origin in newest_origin.items() if origin == WATCH_ORIGIN}
    rescore = [
        e
        for e in events
        if e.listing_id in kuinn_listings
        and e.snapshot_id not in looked
        and e.seller_sku not in watched
    ]
    pending = [
        ref
        for ref in pending_in(await uow.job_runs.latest_monitor_pending(account_id))
        if ref.seller_sku in kuinn and ref.seller_sku not in watched
    ]
    wanted = pick_rescans(rescore, pending, latest, set())
    # only the monitor's own scans count: a manual scan's fresh read may have written the drifted
    # row first, and a score drop is raised by a `monitor` scan alone
    scanned = await uow.health_scans.scanned_snapshot_ids(
        [r.snapshot_id for r in wanted], reason="monitor"
    )
    picks = [r for r in wanted if r.snapshot_id not in scanned]
    skipped: Counter[str] = Counter()
    enqueued = 0
    left: list[RescanRef] = []
    if picks:
        today = until.astimezone(UTC).date()
        cap = settings.health_scan_tenant_daily_budget_usd
        headroom = rescan_headroom(
            await uow.budget.health_scan_spend(today),
            await uow.health_scans.count_live(),
            scan_cap=await uow.budget.scan_cap(cap),
            reservation=HEALTH_SCAN_RESERVATION_USD,
            platform_committed=await platform_scan_committed(today, HEALTH_SCAN_RESERVATION_USD),
            platform_cap=settings.health_scan_daily_budget_usd,
        )
        targets = picks[:headroom]
        left = picks[headroom:]
        skipped["share"] = len(left)
        if targets:
            try:
                await request_scans(
                    uow,
                    [ScanTargetIn(snapshot_id=t.snapshot_id) for t in targets],
                    user_id=None,
                    reservation=HEALTH_SCAN_RESERVATION_USD,
                    tenant_cap=cap,
                    now=until,
                    system_reason="monitor",
                )
                enqueued = len(targets)
            except BudgetExceededError:
                skipped["budget"] = len(targets)
                left = [*targets, *left]
    return {
        MONITOR_WATERMARK: until.isoformat(),
        "window_from": after.isoformat(),
        "skus_monitored": len(monitored),
        "skus_stale": skus_stale,
        "events": dict(sorted(Counter(e.kind.value for e in events).items())),
        "inbox_opened": opened,
        "inbox_closed": closed,
        "rescans_enqueued": enqueued,
        "rescans_skipped": dict(sorted(skipped.items())),
        MONITOR_PENDING: pending_out(left),
        "stopped": None,
    }


async def _sent_alerts(ctx: JobContext, account_id: uuid.UUID, marketplace: str) -> dict[str, Any]:
    """T61, after the pass (module docstring): the counts for the job's result."""
    try:
        async with asyncio.timeout(SENT_CHECK_MAX_S):
            return await sent_alerts.check_account(
                lambda: tenant_uow(ctx.tenant_id),
                account_id=account_id,
                marketplace=marketplace,
                job_id=ctx.job_run_id,
            )
    except Exception as exc:  # the class only: the error could carry the brand's text
        log.warning(
            "monitor.sent_check_failed",
            job_run_id=str(ctx.job_run_id),
            error_class=type(exc).__name__,
        )
        return {"sent_check_failed": True}


async def run_monitor_pass(ctx: JobContext) -> Outcome:
    """The pass body (module docstring)."""
    settings = get_settings()
    stop = monitoring_gate(ctx.tenant_id, settings)
    if stop is not None:
        log.info("monitor.pass_done", job_run_id=str(ctx.job_run_id), stopped=stop)
        return _stopped(stop)
    account_id = _account_id(ctx)
    async with tenant_uow(ctx.tenant_id) as uow:
        account = (
            None if account_id is None else await uow.marketplace_accounts.active_by_id(account_id)
        )
        if account is None or account.status != ACTIVE:
            log.info("monitor.pass_done", job_run_id=str(ctx.job_run_id), stopped=ACCOUNT_INACTIVE)
            return _stopped(ACCOUNT_INACTIVE)
        result = await monitor_account(
            uow,
            account_id=account.id,
            marketplace=account.marketplace,
            job_id=ctx.job_run_id,
            settings=settings,
        )
    result |= await _sent_alerts(ctx, account.id, account.marketplace)
    log.info(
        "monitor.pass_done",
        job_run_id=str(ctx.job_run_id),
        events=sum(result["events"].values()),
        inbox_opened=result["inbox_opened"],
        inbox_closed=result["inbox_closed"],
        rescans_enqueued=result["rescans_enqueued"],
        skus_stale=result["skus_stale"],
        sent_opened=result.get("sent_opened"),
        sent_closed=result.get("sent_closed"),
    )
    return Outcome("succeeded", result)


def monitor_job_key(account_id: uuid.UUID, day: str) -> str:
    """The daily pass's system key: one pass per account and UTC day."""
    return hashlib.sha256(f"{MONITOR_ENTITY}:{account_id}:{day}".encode()).hexdigest()
