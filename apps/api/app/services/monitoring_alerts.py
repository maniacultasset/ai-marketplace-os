"""Monitoring alerts and the listing timeline (v2-4 PR-3; V2-W2 design 5.5, 6.4).

It lives outside `app.services.monitoring` because it reads the adapter's snapshot price
(`registry.snapshot_price`), which the pure core may not import.

- `list_alerts`, `get_alert`: `listing_issues` rows of an `ACKABLE_SOURCES` source (the
  monitor's own rows and the adapters' new-marketplace-error rows), never a dry run's row, each
  with the derived `lifecycle` and `reraised`; any other row is 404 here.
- `acknowledge`: the set-once compare-and-set (`ListingIssueRepository.acknowledge`). The
  status stays `open`, so an acknowledged alert still dedupes and still closes on a fresh
  snapshot; a second call, or a closed alert, returns it as it is (200). Any active member may
  acknowledge (design 9 Q4 default). Not audited (UI state; the who and when are on the row).
- `timeline`: a Kuinn listing's change events, newest first: each stored snapshot row classified
  against the SKU's row before it (a drift back at the SKU's baseline reads `content_changed`,
  as in the pass), plus its succeeded `monitor` scans' score drops. Derived on
  read, never stored (design 9 "No events table"). Event `detail` carries field paths, codes,
  statuses and prices only. Known limit: every pair is read against today's drift baseline
  and the listing's latest publish, so a pair from before an older publish can read
  differently from what the pass raised then (a past drift as `content_changed`, or the
  reverse); the alerts themselves are the record of what was raised.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from functools import partial
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.health import INSUFFICIENT_DATA

from app.adapters.registry import snapshot_enforced, snapshot_price
from app.core.errors import NotFoundError
from app.repositories.listing_issues import ACKABLE_SOURCES, PREVIEW_KEY_LIKE
from app.repositories.uow import tenant_uow
from app.services.monitoring.events import (
    MONITOR_PUBLISH_GRACE_S,
    MONITOR_SCORE_DROP,
    MonitorEvent,
    classify,
    publish_window,
)
from app.services.monitoring.inbox import settle_drift, sku_from_key
from app.services.monitoring.lifecycle import lifecycle, reraised
from app.services.monitoring.score_drop import drop_of, score_drop_event

if TYPE_CHECKING:
    from app.core.rbac import Principal
    from app.db.models.issues import ListingIssue

__all__ = [
    "acknowledge",
    "alert_out",
    "event_out",
    "get_alert",
    "list_alerts",
    "timeline",
]

ALERT_ID: Final = "alert_id"
PREVIEW_SUFFIX: Final = PREVIEW_KEY_LIKE.removeprefix("%")
"""A dry run's key suffix (`services.issues.PREVIEW_SUFFIX`)."""
LISTING_ID: Final = "listing_id"


def alert_out(row: ListingIssue) -> dict[str, Any]:
    """One alert's API body (`MonitoringAlertOut`)."""
    return {
        "id": row.id,
        "listing_id": row.listing_id,
        "marketplace": row.marketplace,
        "source": row.source,
        "error_code": row.error_code,
        "severity": row.severity,
        "field_path": row.field_path,
        "seller_sku": sku_from_key(row.dedupe_key),
        "message": row.message,
        "occurrences": row.occurrences,
        "first_seen_at": row.first_seen_at,
        "last_seen_at": row.last_seen_at,
        "status": row.status,
        "lifecycle": lifecycle(row.status, row.source, row.acknowledged_at, row.last_seen_at),
        "reraised": reraised(row.source, row.acknowledged_at, row.last_seen_at),
        "acknowledged_at": row.acknowledged_at,
        "acknowledged_by": row.acknowledged_by_user_id,
        "resolution": row.resolution,
        "resolved_at": row.resolved_at,
        "created_at": row.created_at,
    }


def _is_alert(row: ListingIssue | None) -> bool:
    """A row the alert routes serve: an `ACKABLE_SOURCES` source, never a dry run's row (its
    key ends `PREVIEW_SUFFIX`; the repository never acknowledges one)."""
    return (
        row is not None
        and row.source in ACKABLE_SOURCES
        and not row.dedupe_key.endswith(PREVIEW_SUFFIX)
    )


async def list_alerts(
    principal: Principal,
    *,
    listing_id: uuid.UUID | None,
    open_only: bool,
    after: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        rows, more = await uow.listing_issues.alerts_page(
            listing_id=listing_id, open_only=open_only, after=after, limit=limit
        )
    return [alert_out(r) for r in rows], more


async def get_alert(principal: Principal, alert_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        row = await uow.listing_issues.get_by_id(alert_id)
    if row is None or not _is_alert(row):
        raise NotFoundError(ALERT_ID)
    return alert_out(row)


async def acknowledge(principal: Principal, alert_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        current = await uow.listing_issues.get_by_id(alert_id)
        if current is None or not _is_alert(current):
            raise NotFoundError(ALERT_ID)
        row = await uow.listing_issues.acknowledge(alert_id, principal.user_id)
    if row is None:  # pragma: no cover - read above in the same transaction
        raise NotFoundError(ALERT_ID)
    return alert_out(row)


def event_out(event: MonitorEvent) -> dict[str, Any]:
    """One timeline event's API body (`MonitoringEventOut`)."""
    return {
        "kind": event.kind.value,
        "severity": event.severity.value,
        "occurred_at": event.occurred_at,
        "marketplace_account_id": event.account_id,
        "seller_sku": event.seller_sku,
        "snapshot_id": event.snapshot_id,
        "scan_id": event.scan_id,
        "detail": event.detail,
    }


async def timeline(
    principal: Principal,
    listing_id: uuid.UUID,
    *,
    before: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> tuple[list[dict[str, Any]], tuple[datetime, uuid.UUID] | None]:
    """The listing's events (module docstring) for one page of its snapshot rows, newest first,
    and the next page's cursor (the oldest row's `(created_at, id)`), or None at the end."""
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        listing = await uow.listings.get(listing_id)
        if listing is None:
            raise NotFoundError(LISTING_ID)
        marketplace = str(listing.marketplace)
        price_of = partial(snapshot_price, marketplace)
        rows, more = await uow.listing_snapshots.pairs_for_listing(
            listing_id,
            before=before,
            limit=limit,
            price_of=price_of,
            enforced_of=partial(snapshot_enforced, marketplace),
        )
        windows = {
            r.snapshot_id: (listing_id, *w) for r in rows if (w := publish_window(r)) is not None
        }
        own = await uow.job_runs.publishes_between(list(windows.values()))
        scans = await uow.health_scans.monitor_scans_since(None, listing_id=listing_id)
        published = (await uow.job_runs.last_publish_at([listing_id])).get(listing_id)
        baselines: dict[str, Any] = {}
        for account_id in sorted({r.account_id for r in rows}, key=str):
            skus = {r.seller_sku: published for r in rows if r.account_id == account_id}
            baselines.update(
                await uow.listing_snapshots.drift_baselines(
                    account_id, skus, price_of=price_of, landing_s=MONITOR_PUBLISH_GRACE_S
                )
            )
    events: list[MonitorEvent] = []
    for row in rows:
        mine = windows.get(row.snapshot_id)
        events.extend(classify(row, published_in_window=mine is not None and mine in own))
    # the pass's rule: a drift back at the baseline is our own content returning
    events = settle_drift(events, {r.snapshot_id: r.new for r in rows}, baselines)
    newest = before[0] if before is not None else None
    oldest = rows[-1].created_at if more and rows else None
    for found in scans:
        at = found.scan.created_at
        if (newest is not None and at >= newest) or (oldest is not None and at < oldest):
            continue
        score, baseline = found.scan.score, found.baseline
        drop = drop_of(score, baseline)
        if score is None or baseline is None or drop is None or drop < MONITOR_SCORE_DROP:
            continue
        if found.scan.band == INSUFFICIENT_DATA:  # the same rule as the score-drop alert
            continue
        events.append(
            score_drop_event(
                account_id=found.account_id,
                seller_sku=found.seller_sku,
                listing_id=found.listing_id,
                snapshot_id=found.scan.snapshot_id,
                scan_id=found.scan.id,
                occurred_at=at,
                score=score,
                baseline=baseline,
            )
        )
    events.sort(key=lambda e: e.occurred_at, reverse=True)
    cursor = (rows[-1].created_at, rows[-1].snapshot_id) if more and rows else None
    return [event_out(e) for e in events], cursor
