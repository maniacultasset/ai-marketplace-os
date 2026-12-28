"""Continuous monitoring models (v2-4 PR-3; V2-W2 design 5.5; 3.x MINOR, new paths only).

An alert is a `listing_issues` row of the monitor (`source` `monitor`) or of an adapter (the
v1.1 "new marketplace error" alert, which status sync opens). `status` keeps the issue's own
values; `lifecycle` is the derived `open | acknowledged | resolved | dismissed` the seller sees.
`reraised` is true when a monitor alert was raised again by a new event after it was
acknowledged, so it reads `open` again (and may be acknowledged again); an adapter alert that
status sync only repeats while the same error persists is never re-raised. Event `kind` and `severity` are documented strings, not enums, so a later kind is not a
closed-vocabulary change.
"""

from __future__ import annotations

from typing import Any, Literal
from uuid import UUID

from mkos_schemas.base import WireModel
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Marketplace, Severity
from pydantic import AwareDatetime, Field

from app.api.pagination import Page
from app.api.v1.schemas.issues import KIND_TEXT, IssueResolution, IssueStatus
from app.api.v1.schemas.listings import ListingAnswerOut

__all__ = [
    "AlertLifecycle",
    "MonitoringAlertOut",
    "MonitoringAlertPage",
    "MonitoringEventOut",
    "MonitoringListingOut",
    "MonitoringListingPage",
    "MonitoringTimelinePage",
]

AlertLifecycle = Literal["open", "acknowledged", "resolved", "dismissed"]
AlertState = Literal["open", "all"]


class MonitoringAlertOut(WireModel):
    id: UUID
    listing_id: UUID
    marketplace: Marketplace
    source: ErrorSource
    error_code: ErrorCode
    severity: Severity
    field_path: str
    seller_sku: str | None = Field(
        default=None, description="The SKU a monitor alert is about; null for an adapter alert."
    )
    message: str
    occurrences: int
    first_seen_at: AwareDatetime
    last_seen_at: AwareDatetime
    status: IssueStatus
    lifecycle: AlertLifecycle = Field(
        description=(
            "open, acknowledged, resolved or dismissed. An acknowledged alert raised again "
            "reads open (see `reraised`). An alert resolves only when a fresh marketplace read "
            "verifies it."
        )
    )
    reraised: bool = Field(
        description=(
            "A monitor alert raised again by a new event after it was acknowledged; it can be "
            "acknowledged again. Always false for an adapter alert (status sync repeating the "
            "same error is not a re-raise)."
        )
    )
    acknowledged_at: AwareDatetime | None = None
    acknowledged_by: UUID | None = None
    resolution: IssueResolution | None = None
    resolved_at: AwareDatetime | None = None
    kind: str | None = Field(default=None, description=KIND_TEXT)
    created_at: AwareDatetime


class MonitoringAlertPage(Page[MonitoringAlertOut]):
    pass


class MonitoringEventOut(WireModel):
    kind: str = Field(
        description=(
            "suppressed, unsuppressed, buyable_lost, status_change, marketplace_error, "
            "content_drift, content_published, content_changed, price_change or score_drop; "
            "read an unknown kind as a generic change."
        )
    )
    severity: str = Field(description="critical, high, medium or low.")
    occurred_at: AwareDatetime
    marketplace_account_id: UUID
    seller_sku: str
    snapshot_id: UUID | None = None
    scan_id: UUID | None = None
    detail: dict[str, Any] = Field(
        default_factory=dict,
        description="Field paths, error codes, statuses, prices or scores; never listing text.",
    )


class MonitoringTimelinePage(Page[MonitoringEventOut]):
    pass


class MonitoringListingOut(WireModel):
    """V2 week 2 T48: one line per listing the marketplace has shown live."""

    listing_id: UUID
    product_id: UUID
    product_title: str | None = None
    marketplace: Marketplace
    answer: ListingAnswerOut | None = Field(
        default=None,
        description="Null while the marketplace still works on what was sent.",
    )


class MonitoringListingPage(Page[MonitoringListingOut]):
    pass
