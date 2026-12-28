"""Continuous monitoring routes (v2-4 PR-3; V2-W2 design 5.5, 6.4; 3.x MINOR, new paths).

Every op answers 501 `NOT_IMPLEMENTED` while monitoring is off for the caller's tenant: on only
when `MONITORING_ENABLED` **and** `LISTING_HEALTH_ENABLED` are on for it (`monitoring_gate`,
each switch read through `v2_feature_on`, never the setting itself).
- `GET /monitoring/alerts?listing_id=&state=open|all&kind=&limit=&cursor=`: alerts (monitor rows
  and the adapters' new-marketplace-error rows), newest first, each with its derived `lifecycle`.
  With `kind`, only the alerts of that kind; such a page can be short or empty while its cursor
  says that more follow.
- `GET /monitoring/alerts/{alert_id}`: one alert; 404 for an unknown or foreign id, or a row
  that is not an alert (a health mirror row, a rules row).
- `POST /monitoring/alerts/{alert_id}/acknowledge`: mark it seen, once per raise. The status
  stays `open`; a second call, or a closed alert, answers the alert as it is. A monitor alert
  raised again by a new event after the acknowledgement reads `open` (`reraised`) and can be
  acknowledged again; an adapter alert repeated by status sync is never re-raised.
- `GET /monitoring/listings?limit=&cursor=`: one line per listing the marketplace has shown live,
  newest first, each with its plain answer (`services.listing_answer`).
- `GET /monitoring/listings/{listing_id}/timeline?limit=&cursor=`: the listing's change events,
  newest first (one page of its stored snapshot rows, each compared with the row before it,
  plus its monitor scans' score drops); 404 for an unknown or foreign listing.
- `GET /monitoring/listings/{listing_id}/sent`: what was sent beside the newest stored read, field
  by field (`services.sent_check`); 404 for an unknown or foreign listing.
Alerts never block a publish or move a listing status. Routes import no `sqlalchemy` or `app.db`.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.api.errors import NotImplementedYet
from app.api.pagination import PageInfo, PageParams, encode_cursor
from app.api.v1.deps import get_current_principal
from app.api.v1.schemas.monitoring import (
    AlertState,
    MonitoringAlertOut,
    MonitoringAlertPage,
    MonitoringEventOut,
    MonitoringListingOut,
    MonitoringListingPage,
    MonitoringSentOut,
    MonitoringTimelinePage,
)
from app.api.v1.surface import OPS, route
from app.core.config import get_settings
from app.core.rbac import Principal
from app.services import monitoring_alerts as alerts
from app.services import monitoring_listings, sent_check
from app.services.monitoring.gate import monitoring_on

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]
KIND_FILTER = (
    "Only the alerts of one `kind` (see the alert's `kind`); an unknown one finds "
    "nothing. A page can hold fewer alerts than `limit`, or none, while `has_more` is true: go on "
    "with `next_cursor`."
)


def _gate(principal: Principal, op_id: str) -> None:
    if not monitoring_on(principal.tenant_id, get_settings()):
        raise NotImplementedYet(op_id)


@route(router, OPS["monitoring_alerts_list"])
async def monitoring_alerts_list(
    principal: CurrentPrincipal,
    page: Annotated[PageParams, Depends()],
    listing_id: Annotated[UUID | None, Query()] = None,
    state: Annotated[AlertState, Query()] = "open",
    kind: Annotated[str | None, Query(max_length=32, description=KIND_FILTER)] = None,
) -> MonitoringAlertPage:
    """Monitoring alerts, newest first (`state=open` by default: open and acknowledged)."""
    _gate(principal, "monitoring_alerts_list")
    rows, next_at = await alerts.list_alerts(
        principal,
        listing_id=listing_id,
        open_only=state == "open",
        kind=kind,
        after=page.after,
        limit=page.limit,
    )
    data = [MonitoringAlertOut.model_validate(r) for r in rows]
    cursor = None if next_at is None else encode_cursor(*next_at)
    return MonitoringAlertPage(
        data=data,
        page=PageInfo(next_cursor=cursor, has_more=next_at is not None, limit=page.limit),
    )


@route(router, OPS["monitoring_alerts_get"])
async def monitoring_alerts_get(alert_id: UUID, principal: CurrentPrincipal) -> MonitoringAlertOut:
    """One alert with its derived lifecycle."""
    _gate(principal, "monitoring_alerts_get")
    return MonitoringAlertOut.model_validate(await alerts.get_alert(principal, alert_id))


@route(router, OPS["monitoring_alerts_acknowledge"])
async def monitoring_alerts_acknowledge(
    alert_id: UUID, principal: CurrentPrincipal
) -> MonitoringAlertOut:
    """Acknowledge an open alert (once per raise). It stays open until a fresh marketplace read
    resolves it; a new change raises a monitor alert again, and it can then be acknowledged
    again."""
    _gate(principal, "monitoring_alerts_acknowledge")
    return MonitoringAlertOut.model_validate(await alerts.acknowledge(principal, alert_id))


@route(router, OPS["monitoring_listings_list"])
async def monitoring_listings_list(
    principal: CurrentPrincipal, page: Annotated[PageParams, Depends()]
) -> MonitoringListingPage:
    """One plain answer for each listing the marketplace has shown live, newest listing first."""
    _gate(principal, "monitoring_listings_list")
    rows, next_at = await monitoring_listings.list_answers(
        principal, after=page.after, limit=page.limit
    )
    data = [
        MonitoringListingOut.model_validate(
            {**row, "answer": None if row["answer"] is None else asdict(row["answer"])}
        )
        for row in rows
    ]
    cursor = None if next_at is None else encode_cursor(*next_at)
    return MonitoringListingPage(
        data=data,
        page=PageInfo(next_cursor=cursor, has_more=next_at is not None, limit=page.limit),
    )


@route(router, OPS["monitoring_listing_timeline"])
async def monitoring_listing_timeline(
    listing_id: UUID,
    principal: CurrentPrincipal,
    page: Annotated[PageParams, Depends()],
) -> MonitoringTimelinePage:
    """A listing's change events, newest first. The cursor pages its stored marketplace
    reads; a page can hold none, one or several events per read."""
    _gate(principal, "monitoring_listing_timeline")
    events, next_at = await alerts.timeline(
        principal, listing_id, before=page.after, limit=page.limit
    )
    data = [MonitoringEventOut.model_validate(e) for e in events]
    cursor = None if next_at is None else encode_cursor(*next_at)
    return MonitoringTimelinePage(
        data=data,
        page=PageInfo(next_cursor=cursor, has_more=next_at is not None, limit=page.limit),
    )


@route(router, OPS["monitoring_listing_sent"])
async def monitoring_listing_sent(
    listing_id: UUID, principal: CurrentPrincipal
) -> MonitoringSentOut:
    """What the seller sent beside what the marketplace shows on Kuinn's newest read, for each
    item that is sold. Nothing is read on the marketplace for it."""
    _gate(principal, "monitoring_listing_sent")
    return MonitoringSentOut.model_validate(await sent_check.sent_view(principal, listing_id))
