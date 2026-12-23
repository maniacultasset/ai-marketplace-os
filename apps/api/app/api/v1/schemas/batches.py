"""Batch-shaped approve and publish (DATABASE.md §7.1, T42; S3 D11).

API-local until `mkos_schemas.batches` exists (S2 Decision 2); the names are exactly DATABASE.md's
so S19's move keeps the OpenAPI component names. There is no `reviewer_id`: the approver is the
JWT subject, and a client-sent one is refused by `extra="forbid"`.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Final, Literal
from uuid import UUID

from mkos_schemas.base import NonBlankStr, Slug, StrictModel, WireModel
from mkos_schemas.enums import ADAPTER_MARKETPLACES, JobState, ListingStatus, Marketplace
from mkos_schemas.errors import ErrorReport
from pydantic import AfterValidator, Field, field_serializer, field_validator, model_validator
from pydantic_core import PydanticCustomError

from app.api.pagination import Page
from app.core.text import reject_control_chars

MAX_BATCH_ITEMS: Final = 200
# `ck_review_decisions_reason_code` (DATABASE.md:799); checked here so a bad reason is a 422, not a
# refused INSERT. Python-only: the declared contract keeps `reason_code` a slug.
REASON_CODES: Final = frozenset(
    {
        "inaccurate_fact",
        "off_brand_voice",
        "policy_violation",
        "poor_quality",
        "wrong_category",
        "image_issue",
        "other",
    }
)
Feedback = Annotated[NonBlankStr, Field(max_length=2000), AfterValidator(reject_control_chars)]
Instructions = Annotated[NonBlankStr, Field(max_length=2000), AfterValidator(reject_control_chars)]


def _unique_listings(ids: list[UUID]) -> None:
    if len(set(ids)) != len(ids):
        raise PydanticCustomError("mkos_invalid", "Each listing_id may appear once per batch.")


class ApproveItem(StrictModel):
    listing_id: UUID
    listing_version_id: UUID
    decision: Literal["approve", "reject"]
    reason_code: Slug | None = None
    feedback: Feedback | None = None
    regenerate: bool = False

    @model_validator(mode="after")
    def _reject_needs_reason(self) -> ApproveItem:
        if self.decision == "reject" and (self.reason_code is None or self.feedback is None):
            raise PydanticCustomError("mkos_invalid", "A reject needs reason_code and feedback.")
        if self.decision == "approve" and self.regenerate:
            raise PydanticCustomError("mkos_invalid", "regenerate applies to a reject only.")
        if self.reason_code is not None and self.reason_code not in REASON_CODES:
            raise PydanticCustomError("mkos_invalid", "Unknown reason_code.")
        return self


class ApproveRequest(StrictModel):
    items: Annotated[list[ApproveItem], Field(min_length=1, max_length=MAX_BATCH_ITEMS)]

    @model_validator(mode="after")
    def _unique(self) -> ApproveRequest:
        _unique_listings([item.listing_id for item in self.items])
        return self


class PublishItem(StrictModel):
    """S21 D4: `listing_version_id`, when given, must be the listing's current version (else the
    item is 409 `STALE_VERSION`), so a client publishes exactly what it reviewed."""

    listing_id: UUID
    listing_version_id: UUID | None = None


class PublishRequest(StrictModel):
    items: Annotated[list[PublishItem], Field(min_length=1, max_length=MAX_BATCH_ITEMS)]

    @model_validator(mode="after")
    def _unique(self) -> PublishRequest:
        _unique_listings([item.listing_id for item in self.items])
        return self


class RegenerateItem(StrictModel):
    """One item of S19's batch regenerate (Site L8121-8123). The path-scoped
    `POST /listings/{listing_id}/regenerate` takes `RegenerateRequest` instead."""

    listing_id: UUID
    instructions: Instructions | None = None


class BatchItemResult(WireModel):
    listing_id: UUID
    http_status: Annotated[int, Field(ge=100, le=599)]
    listing_status: ListingStatus | None = None
    job_id: UUID | None = None
    error: ErrorReport | None = None


class BatchResult(WireModel):
    batch_id: UUID
    items: list[BatchItemResult]


class BatchAccepted(WireModel):
    batch_id: UUID
    items: list[BatchItemResult]
    poll_url: NonBlankStr


# ---- v2-2: bulk draft (T11; AC17) ----

MAX_DRAFT_PRODUCTS: Final = MAX_BATCH_ITEMS
MAX_DRAFT_ITEMS: Final = 20_000  # 0045: a `generate` batch holds up to 20,000 items
COUNT_STATES: Final[tuple[str, ...]] = (
    "waiting",
    "queued",
    "running",
    "succeeded",
    "partial",
    "failed",
    "cancelled",
    "dead_letter",
)
"""The closed `counts_by_state` keys: `waiting` is a queued generation the per-brand backlog
holds back; `queued` is one sent to the worker queue."""
SKIP_REASONS: Final[tuple[str, ...]] = (
    "variant_style_taken",
    "archived",
    "not_draftable",
    "busy",
    "no_category",
    "no_template",
    "category_off",
    "no_permission",
)
"""The closed `skipped` keys of a bulk draft run."""
StopReason = Literal["budget", "ai_paused"]
Marketplaces = Annotated[list[Marketplace], Field(min_length=1, max_length=2)]


def _unique_marketplaces(values: list[Marketplace]) -> list[Marketplace]:
    if len(set(values)) != len(values):
        raise PydanticCustomError("mkos_invalid", "Each marketplace may appear once.")
    if any(m not in ADAPTER_MARKETPLACES for m in values):
        raise PydanticCustomError("mkos_invalid", "Kuinn cannot draft for this marketplace yet.")
    return values


class ImportDraftRequest(StrictModel):
    """`POST /imports/{import_id}/draft`: draft every imported product on these marketplaces."""

    marketplaces: Marketplaces

    @field_validator("marketplaces")
    @classmethod
    def _unique(cls, values: list[Marketplace]) -> list[Marketplace]:
        return _unique_marketplaces(values)


class BatchDraftRequest(StrictModel):
    """`POST /listings/generate/batch`: draft these products (a variant drafts its style)."""

    product_ids: Annotated[list[UUID], Field(min_length=1, max_length=MAX_DRAFT_PRODUCTS)]
    marketplaces: Marketplaces

    @field_validator("product_ids")
    @classmethod
    def _unique_ids(cls, values: list[UUID]) -> list[UUID]:
        if len(set(values)) != len(values):
            raise PydanticCustomError("mkos_invalid", "Each product_id may appear once.")
        return values

    @field_validator("marketplaces")
    @classmethod
    def _unique(cls, values: list[Marketplace]) -> list[Marketplace]:
        return _unique_marketplaces(values)


class BatchDraftAccepted(WireModel):
    """202 for a bulk draft: the batch and its driver job. Poll `batch_url` at most once per 3 s;
    the run keeps going after the page closes. The driver job (`poll_url`) tracks sending only:
    for a run with per-row state, the run's status is the batch's `items.outcome`."""

    batch_id: UUID
    job_id: UUID
    item_count: Annotated[int, Field(ge=1, le=MAX_DRAFT_ITEMS)]
    poll_url: NonBlankStr
    batch_url: NonBlankStr


def _closed_counts(values: dict[str, int], keys: tuple[str, ...], *, all_keys: bool) -> None:
    unknown = set(values) - set(keys)
    if unknown:
        raise PydanticCustomError("mkos_invalid", "Unknown count key.")
    if all_keys and set(values) != set(keys):
        raise PydanticCustomError("mkos_invalid", "Every count key must be present.")
    if any(v < 0 for v in values.values()):
        raise PydanticCustomError("mkos_invalid", "A count is never negative.")


class BatchDriverOut(WireModel):
    """The bulk draft driver of a batch: how many items it sent, skipped (by reason) or left
    unsent, and why it stopped early (`budget`: the brand's daily AI budget; `ai_paused`)."""

    job_id: UUID
    status: JobState
    sent: Annotated[int, Field(ge=0)]
    skipped: dict[str, int]
    not_sent: Annotated[int, Field(ge=0)]
    stopped_reason: StopReason | None = None

    @field_validator("skipped")
    @classmethod
    def _skipped(cls, values: dict[str, int]) -> dict[str, int]:
        _closed_counts(values, SKIP_REASONS, all_keys=False)
        return values


# ---- Week 1 v1.1 item 5: per-row state, the failed-rows report, cost (DOC:302-305) ----

ITEM_STATES: Final[tuple[str, ...]] = ("queued", "drafting", "drafted", "failed", "skipped")
"""The closed `items.counts` keys: one per `batch_items` state."""
BatchOutcome = Literal["running", "stopped", "succeeded", "partial", "failed"]
# no digit cap: a summed cost must never fail the read (the column is numeric(12,6) per row)
Usd = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
ErrorCodeText = Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{1,63}$")]


class BatchItemsOut(WireModel):
    """A bulk draft run's rows (runs accepted since Week 1 v1.1; null for an older batch).

    `counts` holds every row state: `queued` (not sent yet, or waiting for its retry), `drafting`,
    `drafted`, `failed` and `skipped` (an archived style, a listing that needs no draft, and so
    on: the driver's `skipped` says why). `needs_attention` is the failed rows, the ones
    `failed_items_url` lists. `drafted_blocked` is how many of the `drafted` rows have a listing
    that is blocked right now, so a person must act on it before it can be approved; `drafted`
    still counts them. `outcome` is the run's status, read from its rows (the driver job
    tracks sending only): `running`, `stopped` (rows the daily budget or the AI pause left
    unsent, in `counts.queued`; retry sends them), `succeeded`, `partial` (some rows failed) or
    `failed` (every row failed). `cost_usd` is the AI cost of every try of every row (from
    `agent_runs`), `cost_usd_per_drafted` that cost over the drafted rows (null with none)."""

    counts: dict[str, int]
    needs_attention: Annotated[int, Field(ge=0)]
    drafted_blocked: Annotated[int, Field(ge=0)] = 0
    outcome: BatchOutcome
    cost_usd: Usd
    cost_usd_per_drafted: Usd | None = None
    failed_items_url: NonBlankStr
    failed_items_csv_url: NonBlankStr
    retry_url: NonBlankStr

    @field_validator("counts")
    @classmethod
    def _counts(cls, values: dict[str, int]) -> dict[str, int]:
        _closed_counts(values, ITEM_STATES, all_keys=True)
        return values

    @field_serializer("cost_usd", "cost_usd_per_drafted", when_used="json")
    def _usd(self, value: Decimal | None) -> str | None:
        return None if value is None else str(value)


class BatchEnvelope(WireModel):
    """A batch and its jobs by state (`GET /batches/{batch_id}`). `driver` is the bulk draft
    driver, null for a batch without one. `items` is the run's per-row state, null for a batch
    made before per-row state (its counts are the jobs' only)."""

    batch_id: UUID
    kind: Literal["generate", "regenerate", "approve", "reject", "publish", "status_refresh"]
    item_count: Annotated[int, Field(ge=1, le=MAX_DRAFT_ITEMS)]
    import_id: UUID | None = None
    counts_by_state: dict[str, int]
    driver: BatchDriverOut | None = None
    items: BatchItemsOut | None = None
    created_at: datetime

    @field_validator("counts_by_state")
    @classmethod
    def _counts(cls, values: dict[str, int]) -> dict[str, int]:
        _closed_counts(values, COUNT_STATES, all_keys=True)
        return values


class FailedItemOut(WireModel):
    """One failed row of a bulk draft run: why it failed (`reason`, fixed text per
    `error_code`), what to do (`next_step`), whether the failure was temporary (`retryable`: it
    was retried up to 3 times first), its tries and its AI cost."""

    item_id: UUID
    position: Annotated[int, Field(ge=0, le=MAX_DRAFT_ITEMS - 1)]
    product_id: UUID
    sku: str | None = None
    marketplace: Marketplace
    listing_id: UUID | None = None
    error_code: ErrorCodeText
    retryable: bool
    reason: Annotated[str, Field(min_length=1, max_length=1000)]
    next_step: Annotated[str, Field(min_length=1, max_length=1000)]
    attempts: Annotated[int, Field(ge=0)]
    cost_usd: Usd
    finished_at: datetime | None = None

    @field_serializer("cost_usd", when_used="json")
    def _usd(self, value: Decimal) -> str:
        return str(value)


class FailedItemPage(Page[FailedItemOut]):
    pass
