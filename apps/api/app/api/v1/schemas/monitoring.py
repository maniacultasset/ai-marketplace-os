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

from typing import Annotated, Any, Final, Literal
from uuid import UUID

from mkos_schemas.base import StrictModel, WireModel
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Marketplace, Severity
from pydantic import AwareDatetime, Field, StringConstraints

from app.api.pagination import Page
from app.api.v1.schemas.issues import KIND_TEXT, IssueResolution, IssueStatus
from app.api.v1.schemas.listings import ListingAnswerOut

__all__ = [
    "AlertLifecycle",
    "MonitoringAlertOut",
    "MonitoringAlertPage",
    "MonitoringChangeOut",
    "MonitoringEventOut",
    "MonitoringListingOut",
    "MonitoringListingPage",
    "MonitoringResendFieldOut",
    "MonitoringResendOut",
    "MonitoringSentFieldOut",
    "MonitoringSentItemOut",
    "MonitoringSentKeepIn",
    "MonitoringSentKeptOut",
    "MonitoringSentOut",
    "MonitoringSentResendIn",
    "MonitoringSentResentOut",
    "MonitoringTimelinePage",
    "MonitoringValueOut",
]

AlertLifecycle = Literal["open", "acknowledged", "resolved", "dismissed"]
AlertState = Literal["open", "all"]


class MonitoringValueOut(WireModel):
    """V2 week 2 T50: one side of a change, as the marketplace showed it. The words are the
    brand's own; they are in the answer of one alert only. No limit is a rule of this model: a
    refused answer would put the text into the error."""

    state: str = Field(
        description=(
            "`known`: `texts` holds it. `none`: the listing had no such value. `not_known`: that "
            "read is no longer stored, or Kuinn cannot show the value as text. Read an unknown "
            "word as `not_known`."
        )
    )
    texts: list[str] = Field(
        default_factory=list,
        description="The value, one entry per bullet point, image address or other value.",
    )
    cut: bool = Field(default=False, description="The value is longer than what is shown here.")
    read_at: AwareDatetime | None = Field(
        default=None, description="When Kuinn read it on the marketplace; null when not known."
    )


class MonitoringChangeOut(WireModel):
    """V2 week 2 T50: one changed field of a listing, before and now."""

    field: str = Field(
        description="The field's path, for example `content.description`; `label` names it."
    )
    label: str = Field(description="The field in the seller's words, for example `Bullet points`.")
    kind: str = Field(
        description=(
            "How to show the two values: `text`, `list` (one entry per line) or `image` (each "
            "entry is an image address). Read an unknown kind as `text`."
        )
    )
    before: MonitoringValueOut
    after: MonitoringValueOut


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
    changes: list[MonitoringChangeOut] | None = Field(
        default=None,
        description=(
            "What changed, for an alert about a change: each field before and at the time the alert "
            "was last raised. Only in the answer of one alert, always null in the list. Null too "
            "for any other alert, and when no stored read is left to tell it from. `before` is the "
            "listing as Kuinn last sent or adopted it, so after two changes by others it is not "
            "the step between them."
        ),
    )
    changes_cut: bool | None = Field(
        default=None, description="More fields changed than `changes` holds; null without it."
    )
    created_at: AwareDatetime


class MonitoringAlertPage(Page[MonitoringAlertOut]):
    pass


class MonitoringEventOut(WireModel):
    kind: str = Field(
        description=(
            "suppressed, unsuppressed, buyable_lost, status_change, marketplace_error, "
            "content_drift, content_published, content_changed, enforced, asin_changed, "
            "amazon_title_changed, amazon_image_changed, fact_lost, price_change or score_drop; "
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


class MonitoringSentFieldOut(WireModel):
    """V2 week 2 T60: one field as it was sent and as the marketplace shows it."""

    field: str = Field(
        description="The field's path, for example `content.description`; `label` names it."
    )
    label: str = Field(description="The field in the seller's words, for example `Fabric`.")
    kind: str = Field(description="As the `kind` of a change: `text`, `list` or `image`.")
    result: str = Field(
        description=(
            "`same`. `different`: another value. `missing_on_amazon`: sent, and not there. "
            "`only_on_amazon`: there, and not sent by Kuinn; not a fault. `not_known`: Kuinn "
            "cannot compare it, for example a photo, which has an address of its own there. Read "
            "an unknown word as `not_known`."
        )
    )
    sent: MonitoringValueOut
    amazon: MonitoringValueOut
    difference_id: str | None = Field(
        default=None,
        description=(
            "Names this difference in an answer to it; null when the two sides do not differ. "
            "Another value on either side, or another send, is another difference."
        ),
    )
    can_resend: bool = Field(
        default=False,
        description="The version that was sent can be sent again for this field alone.",
    )
    can_keep: bool = Field(
        default=False, description="The seller may keep the marketplace's version of this field."
    )
    kept_at: AwareDatetime | None = Field(
        default=None,
        description="The seller kept the marketplace's version then; no alert tells this difference.",
    )


class MonitoringSentItemOut(WireModel):
    seller_sku: str
    read_at: AwareDatetime | None = Field(
        default=None,
        description="When Kuinn read this item; null (and no `fields`) when not since the send.",
    )
    fields: list[MonitoringSentFieldOut] = Field(default_factory=list)
    cut: bool = Field(
        default=False,
        description="It has more fields than `fields` holds. Fields with a difference are kept first.",
    )


class MonitoringResendOut(WireModel):
    """V2 week 2 T66: a send again that the seller asked for and that is not done yet."""

    state: str = Field(
        default="none",
        description=(
            "`none`. `waiting_for_approval`, then `approved` until a person publishes it, then "
            "`sending`. `rejected`: a person turned it down; it can be asked for again. "
            "`not_sent`: it was approved and did not go through. Read an unknown word as `none`."
        ),
    )
    listing_version_id: UUID | None = Field(
        default=None, description="The version to approve and publish; null for `none`."
    )


class MonitoringSentOut(WireModel):
    """V2 week 2 T61: what was sent beside the newest marketplace read, for each item that is
    sold (a size or a colour, never the parent)."""

    state: str = Field(
        description=(
            "`compared`: `items` holds the comparison. Else `items` is empty. `not_sent`: Kuinn "
            "never sent this listing. `not_recorded`: it was sent before Kuinn kept what it "
            "sends. `waiting`: the marketplace still works on it, or Kuinn has not read it since. "
            "`last_send_unfinished`: the newest send is running, was refused or was taken only "
            "in part. `not_available`: try again later. Read an unknown word as `waiting`."
        )
    )
    sent_at: AwareDatetime | None = Field(
        default=None, description="When the marketplace answered the newest send."
    )
    read_at: AwareDatetime | None = Field(
        default=None, description="The newest read among `items`."
    )
    alert_after: AwareDatetime | None = Field(
        default=None,
        description="A difference is no alert before this time: the marketplace may need days.",
    )
    unsent_edits: bool = Field(
        default=False,
        description="The listing has a newer version that was not sent; it is not compared.",
    )
    listing_version_id: UUID | None = Field(
        default=None, description="The version that was sent last: the one a send again repeats."
    )
    resend: MonitoringResendOut = Field(default_factory=MonitoringResendOut)
    items: list[MonitoringSentItemOut] = Field(default_factory=list)


DifferenceId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]
DIFFERENCES_MAX: Final = 200


class MonitoringSentKeepIn(StrictModel):
    """V2 week 2 T66: keep the marketplace's version of the named differences."""

    difference_ids: list[DifferenceId] = Field(min_length=1, max_length=DIFFERENCES_MAX)


class MonitoringSentResendIn(StrictModel):
    """V2 week 2 T66: ask for the last sent version to go out again for the named differences."""

    listing_version_id: UUID = Field(description="`listing_version_id` of `sent`.")
    difference_ids: list[DifferenceId] = Field(min_length=1, max_length=DIFFERENCES_MAX)


class MonitoringResendFieldOut(WireModel):
    seller_sku: str
    field: str
    label: str
    difference_id: str


class MonitoringSentResentOut(WireModel):
    """V2 week 2 T66: a version that waits for a person's approval. Nothing was sent."""

    listing_id: UUID
    listing_version_id: UUID = Field(description="The version to approve and publish.")
    status: str = Field(description="The listing's status now.")
    fields: list[MonitoringResendFieldOut] = Field(description="All that goes out.")
    price_sent: bool = Field(description="Always false: the price does not go out with it.")
    note: str = Field(description="What happens next, in the seller's words.")


class MonitoringSentKeptOut(WireModel):
    """V2 week 2 T66: the differences are accepted. Nothing was sent."""

    listing_id: UUID
    difference_ids: list[str]
    alerts_closed: int = Field(description="The open alerts that told kept differences only.")
    note: str = Field(description="What a later full send does, in the seller's words.")
