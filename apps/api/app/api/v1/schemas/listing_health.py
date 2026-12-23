"""The `/listing-health/*` API models (v2-0 T24a, M1-02; frozen by contract 3.0.0).

The seven ops are declared now with their final request and response shapes, so no stub shape
ever ships and changes (rollup decision 4, O6). Field lists come from their owner plans: the scans
from v2-3 (PLAN NAMES "API models"), the fixes and the adopt from v2-5 (PLAN NAMES "API models"),
the snapshots from v2-1 (CODE-PLAN T28). Inputs refuse unknown keys; outputs never carry raw
marketplace jsonb or the report's `agent_runs`.

Scan fields after the append-only change: `id` is the pre-drawn scan id (`job_runs.entity_id`);
`status` is the job's `queued|running` while no scan row exists, else the row's
`succeeded|unavailable|failed`; `created_at` is when the scan was asked for (the job's
`queued_at`); `finished_at` is the scan row's `created_at`, null while queued or running; the score
fields are null until the row exists.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Final, Literal
from uuid import UUID

from mkos_schemas.agent import AgentRunRecord
from mkos_schemas.base import StrictModel, WireModel
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import Marketplace
from mkos_schemas.health import (
    CheckId,
    HealthConfidence,
    HealthReport,
    IssueKey,
    KeywordIntel,
    OverallBand,
)
from pydantic import AwareDatetime, Field, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from app.api.pagination import Page

MAX_FIX_ISSUES: Final = 50
# The most scan targets or fix items one body may carry. Well above the 200 business cap, so
# 201..1000 still get the service's own code; more is refused before any item is read. Checked in
# a validator, not in `Field`, so the published contract stays as it is.
MAX_BODY_ITEMS: Final = 1000


def _at_most_body_items(value: object) -> object:
    """Refuse a list longer than MAX_BODY_ITEMS before its items are parsed (a 422)."""
    if isinstance(value, list) and len(value) > MAX_BODY_ITEMS:
        raise ValueError(f"List should have at most {MAX_BODY_ITEMS} items")
    return value


HealthScanStatus = Literal["queued", "running", "succeeded", "unavailable", "failed"]
HealthScanReason = Literal["creation_gate", "manual", "bulk", "monitor", "fix_verify"]
# 3.0.0 (v1.1, migration 0046): `validated`, a fix that passed its safety checks and waits for
# review (DOC:283, 379)
HealthFixState = Literal[
    "proposed", "validated", "approved", "rejected", "published", "verified_live", "verify_failed"
]
HealthFixVerifyFailedReason = Literal["not_live", "superseded"]
HealthFixSkipReason = Literal["locked", "not_fixable", "below_threshold", "over_cap"]
# 3.0.0 (owner, 10 Dec; migration 0049): `scan_refresh`, the fresh read a scan of a published
# listing makes before it scores (P0-3)
SnapshotOrigin = Literal["status_sync", "catalog_import", "monitor", "fix_verify", "scan_refresh"]
SnapshotStatus = Literal["BUYABLE", "DISCOVERABLE"]
SuppressedSignal = Literal["search_suppressed", "listing_suppressed", "buyable_not_discoverable"]
Score = Annotated[Decimal, Field(ge=0, le=100)]
Fraction = Annotated[Decimal, Field(ge=0, le=1)]


# ---- scans (v2-3) ----


class HealthScanTarget(StrictModel):
    """One listing to scan: a Kuinn listing (its current version) or a marketplace snapshot."""

    listing_id: UUID | None = None
    snapshot_id: UUID | None = None

    @model_validator(mode="after")
    def _exactly_one(self) -> HealthScanTarget:
        if (self.listing_id is None) == (self.snapshot_id is None):
            raise ValueError("name exactly one of listing_id and snapshot_id")
        return self


class HealthScanCreateIn(StrictModel):
    """One scan or a selection. No model maximum: the service refuses an oversized batch with
    its own code (v2-3 B10)."""

    targets: Annotated[list[HealthScanTarget], Field(min_length=1)]

    _targets_bound = field_validator("targets", mode="before")(_at_most_body_items)

    @model_validator(mode="after")
    def _unique(self) -> HealthScanCreateIn:
        keys = [(t.listing_id, t.snapshot_id) for t in self.targets]
        if len(keys) != len(set(keys)):
            raise ValueError("targets must be unique")
        return self


class HealthScanSummaryOut(WireModel):
    id: UUID
    status: HealthScanStatus
    reason: HealthScanReason
    listing_id: UUID | None = None
    listing_version_id: UUID | None = None
    snapshot_id: UUID | None = None
    score: Score | None = Field(
        default=None, description="The report's Content Quality score (T S A K only)."
    )
    band: OverallBand | None = Field(
        default=None,
        description=(
            "The report's `overall` band: the worse of Content Quality and compliance, or "
            "`insufficient_data` when the scan had too little data to rate."
        ),
    )
    score_change: int | None = Field(
        default=None,
        description=(
            "How many points `score` moved since the listing's previous scored scan of the same"
            " kind: a scan of the live listing is compared with the live scan before it, a draft"
            " scan with the draft scan before it (both scores as whole numbers). Null when there"
            " is no such scan, either scan had too little data to rate, or the two were scored"
            " with other checks or another engine version."
        ),
    )
    coverage: Fraction | None = None
    confidence: HealthConfidence | None = None
    hard_gates: list[CheckId] = Field(default_factory=list)
    checks_version: Annotated[int, Field(ge=1)] | None = None
    engine_version: Annotated[str, Field(max_length=120)] | None = None
    created_at: AwareDatetime
    finished_at: AwareDatetime | None = None


class HealthReportOut(HealthReport):
    """The stored report as the API shows it: without `agent_runs` (cost and model records stay
    with the staff views)."""

    agent_runs: SkipJsonSchema[list[AgentRunRecord]] = Field(default_factory=list, exclude=True)
    # v2-6: hidden as well, so this op's schema is unchanged; the keyword set has its own read
    # (`keywords_listing_get`) behind its own switch
    keywords: SkipJsonSchema[KeywordIntel | None] = Field(default=None, exclude=True)


class HealthScanBatchOut(WireModel):
    """The 202 body of a scan request: one summary per target, in request order."""

    data: list[HealthScanSummaryOut]


class HealthScanOut(HealthScanSummaryOut):
    """One scan with its report: `report` only when `succeeded`, `error_code` only when `failed`."""

    report: HealthReportOut | None = None
    error_code: ErrorCode | None = None


class HealthScanPage(Page[HealthScanSummaryOut]):
    pass


# ---- fixes and adopt (v2-5) ----


class HealthFixIn(StrictModel):
    """Which issues to fix; no body (or `issue_keys` null) fixes the default selection."""

    issue_keys: Annotated[list[IssueKey], Field(min_length=1, max_length=MAX_FIX_ISSUES)] | None = (
        None
    )

    @model_validator(mode="after")
    def _unique(self) -> HealthFixIn:
        if self.issue_keys is not None and len(self.issue_keys) != len(set(self.issue_keys)):
            raise ValueError("issue_keys must be unique")
        return self


class HealthFixOut(WireModel):
    """One `optimization_versions` row with its scores from the before, after and verify scans."""

    id: UUID
    listing_id: UUID
    state: HealthFixState
    before_version_id: UUID
    after_version_id: UUID | None = None
    before_scan_id: UUID
    after_scan_id: UUID | None = None
    verify_scan_id: UUID | None = None
    before_score: Score | None = None
    after_score: Score | None = None
    verify_score: Score | None = None
    changed_paths: list[str] = Field(default_factory=list)
    job_id: UUID | None = None
    proposed_at: AwareDatetime
    approved_at: AwareDatetime | None = None
    published_at: AwareDatetime | None = None
    verified_at: AwareDatetime | None = None
    verify_failed_reason: HealthFixVerifyFailedReason | None = Field(
        default=None,
        description=(
            "Set only when `state` is `verify_failed`: `not_live` when the marketplace did not"
            " show the fix in its window (an Inbox warning is open for it); `superseded` when a"
            " later edit was approved and published over it, or the seller asked for its earlier"
            " text back while Kuinn was still checking it (`rolled_back_by`): not a marketplace"
            " failure."
        ),
    )
    rollback_of: UUID | None = Field(
        default=None,
        description="Set on a rollback: the fix whose replaced text this one puts back.",
    )
    rolled_back_by: UUID | None = Field(
        default=None,
        description=(
            "The newest fix that asked to put back the text this one replaced, whatever its"
            " state (a dropped or rejected one changed nothing)."
        ),
    )


class HealthFixChangeOut(WireModel):
    """One changed field: its text before and after the fix (null when the field was empty; a
    list has one item per line)."""

    path: str
    before: str | None = None
    after: str | None = None


class HealthFixDetailOut(HealthFixOut):
    """One fix, with the old and new text of its changed fields."""

    changes: list[HealthFixChangeOut] = Field(
        default_factory=list,
        description=(
            "The changed fields' text in the version the fix started from and in the version it"
            " wrote, also after the listing moved on. Empty while the fix has no version."
        ),
    )


class HealthFixPage(Page[HealthFixOut]):
    pass


# ---- the fix history (DOC 2.13, M5-02: every fix event, readable through the API) ----

HealthFixEventKind = Literal["state", "request", "validation", "seller_edit", "feedback"]
HealthFixCheckName = Literal["deterministic", "marketplace", "rescore", "regression"]
HealthFixCheckOutcome = Literal["passed", "failed", "not_validated", "unavailable", "not_run"]


class HealthFixCheckOut(WireModel):
    """One of the four safety checks of a round (`FixValidation.checks`)."""

    check: HealthFixCheckName
    outcome: HealthFixCheckOutcome
    reasons: list[str] = Field(
        default_factory=list, description="Why, as plain sentences to show to the seller."
    )


class HealthFixEventOut(WireModel):
    """One `fix_events` row: a state move (`from_state`, `to_state`), the request (the listing's
    status, reason and approval pointer when the fix was asked for), a safety-check round
    (`round`, `passed`, `checks`), a seller edit (`version_id`, `changed_paths`) or a rejection's
    feedback (`reason_code`, `note`). The full before and after content stays in the versions."""

    id: UUID
    fix_id: UUID
    listing_id: UUID
    seq: int
    kind: HealthFixEventKind
    from_state: HealthFixState | None = None
    to_state: HealthFixState | None = None
    round: int | None = None
    prior_status: str | None = None
    prior_status_reason: str | None = None
    prior_approved_version_id: UUID | None = None
    issue_keys: list[str] = Field(default_factory=list)
    target_fields: list[str] = Field(default_factory=list)
    version_id: UUID | None = None
    passed: bool | None = None
    checks: list[HealthFixCheckOut] = Field(default_factory=list)
    changed_paths: list[str] = Field(default_factory=list)
    reason_code: str | None = None
    note: str | None = None
    cost_usd: Annotated[Decimal, Field(max_digits=12, decimal_places=6, ge=0)] = Decimal("0")
    actor_user_id: UUID | None = None
    job_run_id: UUID | None = None
    rollback_of: UUID | None = Field(
        default=None,
        description="On the request of a rollback: the fix whose replaced text it puts back.",
    )
    created_at: AwareDatetime


class HealthFixHistoryOut(WireModel):
    """A fix's (or a listing's) events, oldest first (`seq`). `truncated`: only the newest
    events of a long listing history are here."""

    listing_id: UUID
    fix_id: UUID | None = None
    events: list[HealthFixEventOut] = Field(default_factory=list)
    truncated: bool = False


class HealthFixAsk(WireModel):
    """An issue the fix cannot write itself: the seller is asked (an Inbox task)."""

    issue_key: IssueKey
    check_ids: list[CheckId]
    task_id: UUID | None = None


class HealthFixSkip(WireModel):
    issue_key: IssueKey
    reason: HealthFixSkipReason


class HealthFixAcceptedOut(WireModel):
    """The 202 body of a fix request: the fix (null when nothing is fixable), asks and skips."""

    fix: HealthFixOut | None = None
    asks: list[HealthFixAsk] = Field(default_factory=list)
    skipped: list[HealthFixSkip] = Field(default_factory=list)


class HealthFixBatchItem(StrictModel):
    """One scan to fix in a bulk "fix selected", with the same issue choice as a single fix."""

    scan_id: UUID
    issue_keys: Annotated[list[IssueKey], Field(min_length=1, max_length=MAX_FIX_ISSUES)] | None = (
        None
    )

    @model_validator(mode="after")
    def _unique(self) -> HealthFixBatchItem:
        if self.issue_keys is not None and len(self.issue_keys) != len(set(self.issue_keys)):
            raise ValueError("issue_keys must be unique")
        return self


class HealthFixBatchIn(StrictModel):
    """Bulk "fix selected" (W2-C). No model maximum: the service refuses more than 200 items
    with 422 `BATCH_TOO_LARGE` (the v2-3 B10 rule)."""

    items: Annotated[list[HealthFixBatchItem], Field(min_length=1)]

    _items_bound = field_validator("items", mode="before")(_at_most_body_items)

    @model_validator(mode="after")
    def _unique(self) -> HealthFixBatchIn:
        ids = [i.scan_id for i in self.items]
        if len(ids) != len(set(ids)):
            raise ValueError("scan_id must be unique")
        return self


class HealthFixBatchItemOut(WireModel):
    """One item's answer: the fix and its job, or the code that refused it (`NOT_FOUND`,
    `LISTING_BUSY`, `STALE_VERSION`, ...). Fix, job and code all null: only seller questions were opened.
    """

    scan_id: UUID
    fix_id: UUID | None = None
    job_id: UUID | None = None
    error_code: ErrorCode | None = None
    message: Annotated[str, Field(max_length=300)] | None = Field(
        default=None,
        description=(
            "What the seller has to do, when `error_code` alone does not say it: show it instead"
            " of the code's own text. Set today for `INVALID_STATUS_TRANSITION` of a listing"
            " brought in from the marketplace whose edit is not published yet."
        ),
    )


class HealthFixBatchOut(WireModel):
    """The 202 body of a bulk fix: one item per request item, in request order."""

    data: list[HealthFixBatchItemOut]


class AdoptOut(WireModel):
    """A marketplace listing brought into Kuinn; `created` false on a replay."""

    product_id: UUID
    listing_id: UUID
    listing_version_id: UUID
    created: bool


# ---- snapshots (v2-1) ----


class SnapshotPrice(WireModel):
    amount: Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class ListingSnapshotOut(WireModel):
    """The latest read of one marketplace listing. No raw `attributes`, `issues`, `offers` or
    `changes` jsonb (v2-1 PLAN §6 Security)."""

    id: UUID
    marketplace_account_id: UUID
    marketplace: Marketplace
    seller_sku: Annotated[str, Field(min_length=1, max_length=200)]
    asin: Annotated[str, Field(max_length=20)] | None = None
    listing_id: UUID | None = None
    in_kuinn: bool
    origin: SnapshotOrigin
    product_type: Annotated[str, Field(max_length=64)] | None = None
    statuses: list[SnapshotStatus] = Field(default_factory=list)
    suppressed: bool
    suppressed_signal: SuppressedSignal | None = None
    title: Annotated[str, Field(max_length=500)] | None = None
    price: SnapshotPrice | None = None
    content_digest: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    fetched_at: AwareDatetime


class ListingSnapshotPage(Page[ListingSnapshotOut]):
    pass


# ---- catalog import (v2-1 Week 2) ----


class CatalogImportIn(StrictModel):
    """The Amazon account whose existing listings are read into Listing Health."""

    marketplace_account_id: UUID
