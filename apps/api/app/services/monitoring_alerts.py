"""Monitoring alerts and the listing timeline (v2-4 PR-3; V2-W2 design 5.5, 6.4).

It lives outside `app.services.monitoring` because it reads the adapter's snapshot price
(`registry.snapshot_price`), which the pure core may not import.

- `list_alerts`, `get_alert`: `listing_issues` rows of an `ACKABLE_SOURCES` source (the
  monitor's own rows and the adapters' new-marketplace-error rows), never a dry run's row, each
  with the derived `lifecycle` and `reraised`; any other row is 404 here. The `kind` filter
  (V2 week 2 T45) is worked out from each row (`issue_kind.row_kind`), not in SQL, so there is one
  rule; only the sources that can hold the kind are read (`_sources`). It reads at most
  `KIND_READS` chunks of `KIND_CHUNK` rows for a page: a page can hold fewer rows than asked, or
  none, while its cursor says that more follow.
- The values of a change (`services.alert_changes`, T50) are in the answer of one alert only,
  `get_alert` and `acknowledge` (a screen puts that answer in place of the one it read before).
  The list and the timeline never carry them: they stay small, and the texts stay where one person
  asked for one alert.
  The alert on what was sent (T61, `sent_version`) takes them from `services.sent_check`: `before`
  is what was sent, `after` what the marketplace shows now.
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

from app.adapters.registry import snapshot_enforced, snapshot_price, snapshot_shown_keys
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.repositories.listing_issues import (
    ACKABLE_SOURCES,
    INERT_ISSUE_SOURCES,
    KEPT_FIELD,
    PREVIEW_KEY_LIKE,
)
from app.repositories.uow import tenant_uow
from app.services import sent_check
from app.services.alert_changes import alert_changes
from app.services.issue_kind import FOUND_KINDS, KINDS, OTHER, row_kind
from app.services.monitoring.events import (
    MONITOR_PUBLISH_GRACE_S,
    MONITOR_SCORE_DROP,
    MonitorEvent,
    classify_rows,
    own_windows,
)
from app.services.monitoring.inbox import MONITOR_SOURCE, settle_drift, sku_from_key
from app.services.monitoring.lifecycle import lifecycle, reraised
from app.services.monitoring.score_drop import drop_of, score_drop_event

if TYPE_CHECKING:
    from app.core.rbac import Principal
    from app.db.models.issues import ListingIssue
    from app.repositories.uow import TenantUnitOfWork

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
log = get_logger(__name__)
KIND_READS: Final = 5
KIND_CHUNK: Final = 200
Keyset = tuple[datetime, uuid.UUID]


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
        "kind": row_kind(row),
        "created_at": row.created_at,
    }


def _is_alert(row: ListingIssue | None) -> bool:
    """A row the alert routes serve: an `ACKABLE_SOURCES` source, never a dry run's row (its
    key ends `PREVIEW_SUFFIX`; the repository never acknowledges one), nor the record of a
    difference the seller accepted (T66)."""
    return (
        row is not None
        and row.source in ACKABLE_SOURCES
        and not row.dedupe_key.endswith(PREVIEW_SUFFIX)
        and row.field_path != KEPT_FIELD
    )


def _sources(kind: str) -> frozenset[str]:
    """The alert sources that can hold a row of `kind`: `other` is in all of them."""
    if kind == OTHER:
        return ACKABLE_SOURCES
    if kind in FOUND_KINDS:
        return frozenset({MONITOR_SOURCE})
    return ACKABLE_SOURCES - INERT_ISSUE_SOURCES


async def _of_kind(
    uow: TenantUnitOfWork,
    kind: str,
    *,
    listing_id: uuid.UUID | None,
    open_only: bool,
    after: Keyset | None,
    limit: int,
) -> tuple[list[ListingIssue], Keyset | None]:
    """One page of the alerts of `kind` and the next page's cursor (module docstring)."""
    found: list[ListingIssue] = []
    for _ in range(KIND_READS):
        rows, more = await uow.listing_issues.alerts_page(
            listing_id=listing_id,
            open_only=open_only,
            after=after,
            limit=KIND_CHUNK,
            sources=_sources(kind),
        )
        for index, row in enumerate(rows, start=1):
            if row_kind(row) != kind:
                continue
            found.append(row)
            if len(found) == limit:
                rest = more or index < len(rows)
                return found, (row.created_at, row.id) if rest else None
        if not more:
            return found, None
        after = (rows[-1].created_at, rows[-1].id)
    return found, after


async def list_alerts(
    principal: Principal,
    *,
    listing_id: uuid.UUID | None,
    open_only: bool,
    kind: str | None = None,
    after: Keyset | None,
    limit: int,
) -> tuple[list[dict[str, Any]], Keyset | None]:
    """One page of alerts, newest first, and the next page's cursor (None at the end)."""
    if kind is not None and kind not in KINDS:
        return [], None
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        if kind is not None:
            rows, cursor = await _of_kind(
                uow, kind, listing_id=listing_id, open_only=open_only, after=after, limit=limit
            )
        else:
            rows, more = await uow.listing_issues.alerts_page(
                listing_id=listing_id, open_only=open_only, after=after, limit=limit
            )
            cursor = (rows[-1].created_at, rows[-1].id) if more and rows else None
    return [alert_out(r) for r in rows], cursor


async def _one_alert(uow: TenantUnitOfWork, row: ListingIssue) -> dict[str, Any]:
    """`alert_out` with the values of its change (T50)."""
    changes, cut = await alert_changes(uow, row)
    return {**alert_out(row), "changes": changes, "changes_cut": cut}


async def _with_sent(body: dict[str, Any], sent: sent_check.Gathered | None) -> dict[str, Any]:
    """T61: the alert on what was sent gets its values from the record of the send, which the
    object store holds: read once the transaction is over."""
    if sent is None:
        return body
    try:
        changes, cut = await sent_check.told_changes(sent, body["seller_sku"])
    except Exception as exc:  # the alert itself must open; the class only: no text of the brand
        log.warning("alert.sent_changes_failed", error=type(exc).__name__)
        return body
    return {**body, "changes": changes, "changes_cut": cut}


async def get_alert(principal: Principal, alert_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        row = await uow.listing_issues.get_by_id(alert_id)
        if row is None or not _is_alert(row):
            raise NotFoundError(ALERT_ID)
        body, sent = await _one_alert(uow, row), await sent_check.gather_alert(uow, row)
    return await _with_sent(body, sent)


async def acknowledge(principal: Principal, alert_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        current = await uow.listing_issues.get_by_id(alert_id)
        if current is None or not _is_alert(current):
            raise NotFoundError(ALERT_ID)
        row = await uow.listing_issues.acknowledge(alert_id, principal.user_id)
        if row is None:  # pragma: no cover - read above in the same transaction
            raise NotFoundError(ALERT_ID)
        body, sent = await _one_alert(uow, row), await sent_check.gather_alert(uow, row)
    return await _with_sent(body, sent)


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
            shown_of=partial(snapshot_shown_keys, marketplace),
        )
        own = await uow.job_runs.publishes_between(own_windows(rows))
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
    events = classify_rows(rows, own)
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
