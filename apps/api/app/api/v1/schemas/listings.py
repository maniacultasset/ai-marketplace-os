"""Listing read, edit, validate and regenerate models (owner steps S18, S19)."""

from __future__ import annotations

from typing import Annotated, Any, Literal
from uuid import UUID

from mkos_schemas.base import AttrKey, Slug, StrictModel, WireModel
from mkos_schemas.enums import ListingStatus, Marketplace, MarketplaceState
from mkos_schemas.health import HealthConfidence, OverallBand
from mkos_schemas.listing import AttributeValue, CanonicalListing, ListingContent, ListingKeywords
from mkos_schemas.validation import ValidationSummary
from pydantic import AwareDatetime, Field, model_validator
from pydantic_core import PydanticCustomError

from app.api.pagination import Page
from app.api.v1.schemas.batches import Instructions
from app.api.v1.schemas.issues import KIND_TEXT
from app.api.v1.schemas.listing_health import Fraction, Score
from app.api.v1.schemas.resolution import RemoteCheckOut
from app.core.text import CONTROL_CHAR_MESSAGE, has_control_char
from app.services.listing_display import DisplayState, PublishState
from app.services.sections import LOCK_PATTERN, MAX_LOCKS, Section

LockPath = Annotated[str, Field(pattern=LOCK_PATTERN, max_length=80)]


class ListingHealthOut(WireModel):
    """A listing's newest finished health scan, in the terms of `HealthScanSummaryOut`."""

    scan_id: UUID
    score: Score = Field(description="The scan's Content Quality score (T S A K only).")
    band: OverallBand | None = Field(
        default=None,
        description=(
            "The scan's `overall` band: the worse of Content Quality and compliance, or "
            "`insufficient_data` when the scan had too little data to rate."
        ),
    )
    coverage: Fraction | None = None
    confidence: HealthConfidence | None = None
    finished_at: AwareDatetime


class ListingOut(WireModel):
    id: UUID
    product_id: UUID
    marketplace: Marketplace
    status: ListingStatus
    status_reason: str | None = None
    display_state: DisplayState = Field(
        default="draft",
        description=(
            "The state every screen shows, computed by the server. `needs_you`: open blocking "
            "issues on the current version (`needs_you_count` of them) keep a person from "
            "approving it, whatever `status` says. `draft` also when only a missing marketplace "
            "format holds it back (`publish_state`). The other values follow `status` (validated "
            "is ready_to_approve, approved is ready_to_list, publishing is submitting, failed is "
            "error). A stale reviewable listing is checked again with today's rules on read. "
            "Always sent; an older payload without it reads as its status's value."
        ),
    )
    needs_you_count: int = Field(
        default=0,
        ge=0,
        description=(
            "Open blocking issues on the current version (the seller's fixes). A missing "
            "marketplace format is not one (`publish_state`)."
        ),
    )
    publish_state: PublishState | None = Field(
        default=None,
        description=(
            "Whether the marketplace's format holds this listing back. `waiting_for_format`: "
            "Kuinn holds no format for its category yet, so the draft is kept and nobody can "
            "approve or send it. `open`: a missing format is not what holds it back; other "
            "problems still can. Shown beside `display_state` and `needs_you_count`, not in "
            "their place. Null when the listing has no version yet, and in an older payload."
        ),
    )
    marketplace_state: MarketplaceState
    category: Slug | None = None
    current_version_id: UUID | None = None
    approved_version_id: UUID | None = None
    live_url: str | None = None
    external_id: str | None = Field(
        default=None,
        max_length=128,
        description=(
            "The marketplace's id for the product (the Amazon ASIN), set once the marketplace "
            "reads it. With status published and marketplace_state inactive the product is on "
            "the marketplace but not buyable yet."
        ),
    )
    remote_check: RemoteCheckOut | None = Field(
        default=None,
        description=(
            "SI11: the marketplace's dry-run check of a version before approval (Amazon "
            "VALIDATION_PREVIEW): pending, clean, issues or failed. Null when none ran."
        ),
    )
    latest_health: ListingHealthOut | None = Field(
        default=None,
        description=(
            "The newest finished health scan of this listing (a scan of a draft version or of "
            "its marketplace snapshot, whatever its status). Null while listing health is off "
            "for the brand, when the listing has no finished scan, or when that newest scan has "
            "no score (a failed or unavailable scan, or one with too little data to rate): an "
            "older scan never stands in. Filled on the list, the detail and the content edit."
        ),
    )
    status_changed_at: AwareDatetime
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @model_validator(mode="before")
    @classmethod
    def _display_from_status(cls, data: Any) -> Any:
        # an older payload (or example) without the display state reads as its status's value
        if isinstance(data, dict) and "display_state" not in data and "status" in data:
            from app.services.listing_display import display_state

            class _Row:
                status = str(data["status"])

            return {**data, "display_state": display_state(_Row, 0)}
        return data


class ListingDetail(ListingOut):
    content: CanonicalListing | None = None
    validation: ValidationSummary | None = None
    can_approve: bool | None = Field(
        default=None,
        description=(
            "Whether your role and maker-checker let you approve the current version (SI10). "
            "Null unless the listing is reviewable with a current version. The approve call "
            "still checks the rest (permission, stale checks, images)."
        ),
    )
    approve_hint: (
        Literal["own_work", "no_other_approver", "not_approver", "owner_can_enable"] | None
    ) = Field(
        default=None,
        description=(
            "Why `can_approve` is false: `own_work` (you made or edited this version), "
            "`no_other_approver` (and nobody else in the brand can approve it yet), "
            "`owner_can_enable` (the same, and you are an owner: turning on the brand's "
            "`owner_self_approval` lets you approve your own work, ADR-0031) or `not_approver` "
            "(your role does not approve)."
        ),
    )
    self_approval: bool | None = Field(
        default=None,
        description=(
            "ADR-0031: true when `can_approve` is true and you made or edited this version (an "
            "owner under the brand's `owner_self_approval`): the approval is recorded as a "
            "self-approval. Null when `can_approve` is null."
        ),
    )
    locked_paths: list[str] = Field(
        default_factory=list,
        description=(
            "The paths the seller edited (`content.title`, `content.bullets`, "
            "`content.description`, `keywords.search_terms`, `keywords.hidden_terms`, "
            "`attributes.<key>`). No regenerate changes them; `unlock` on the content PATCH "
            "releases one. Sorted."
        ),
    )
    affected_sections: list[Section] = Field(
        default_factory=list,
        description=(
            "The sections that use a fact the seller answered after the last AI run that "
            "wrote that section (a generation, a whole regenerate, or a section regenerate or "
            "AI fix that covered it), in card order. A seller's edit or a fact-only version "
            "is not an AI run, so it never hides them; a fully locked section is left out. "
            "Regenerate with these `sections` and `for_answers: true` to use the answers."
        ),
    )


class ListingPage(Page[ListingOut]):
    pass


class AuditReviewOut(WireModel):
    """The decision behind an approve or reject event (prod QA 2026-11-09, the Activity tab)."""

    listing_version_id: UUID | None = None
    version: int | None = Field(default=None, ge=1, description="The version's number.")
    reason_code: str | None = Field(
        default=None,
        description="The reject reason. The reviewer's free-text feedback is never sent here.",
    )
    self_approval: bool = Field(
        default=False,
        description=(
            "ADR-0031: an owner approved its own work under the brand's `owner_self_approval`."
        ),
    )


class AuditEventOut(WireModel):
    """One `audit_log` row of a listing. No `actor_email` and no `ip`: the history is a seller
    read, and both are personal data (DATABASE.md §5.2)."""

    id: UUID
    action: str
    actor_type: Literal["user", "system", "staff"]
    actor_user_id: UUID | None = None
    entity_type: str
    entity_id: UUID
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    reason: str | None = None
    request_id: str | None = None
    job_id: UUID | None = None
    occurred_at: AwareDatetime
    actor_name: str | None = Field(
        default=None,
        description=(
            "Item 17: for a person (`actor_type` `user`) who is a member of this brand, the "
            "display name, else the email. Null for Kuinn, the support team, an erased account "
            "and anyone who is not a member."
        ),
    )
    review: AuditReviewOut | None = Field(
        default=None,
        description=(
            "For `listing.approved` and `listing.rejected`: the version decided on, the "
            "reason code (never the free-text feedback) and whether the approval was a "
            "self-approval. Null for other events (a `listing.self_approved` event, ADR-0031, "
            "sits beside its `listing.approved`)."
        ),
    )


class ListingHistoryPage(Page[AuditEventOut]):
    pass


class VersionPersonOut(WireModel):
    """A member of this brand named on a version (item 17, client feedback 11 Nov 2026)."""

    user_id: UUID
    name: str | None = Field(
        default=None,
        description="The display name, else the email. Null for an erased account.",
    )


class ListingVersionOut(WireModel):
    """Who made, edited and approved one version of a listing (item 17). The content itself is
    read through `listings_get`."""

    id: UUID
    version: int = Field(ge=1, description="The version's number.")
    origin: Literal["generation", "regeneration", "edit", "import"]
    written_by: Literal["kuinn", "person"] = Field(
        description=(
            "Who wrote the content: `kuinn` for a generation or regeneration (an automatic fix "
            "included), `person` for an edit or an import."
        )
    )
    created_at: AwareDatetime
    generated_by: VersionPersonOut = Field(
        description=(
            "The maker: the member who asked Kuinn for the draft (or imported it); an edit "
            "keeps its parent's."
        )
    )
    edited_by: VersionPersonOut | None = Field(
        default=None, description="The member whose edit made this version."
    )
    approved_by: VersionPersonOut | None = None
    approved_at: AwareDatetime | None = None
    self_approved: bool = Field(
        default=False,
        description="ADR-0031: an owner approved its own work under `owner_self_approval`.",
    )


class ListingVersionPage(Page[ListingVersionOut]):
    pass


class ListingAnswerOut(WireModel):
    """V2 week 2 T48: one plain answer for a listing the marketplace has shown live."""

    answer: str = Field(
        description=(
            "good: the marketplace shows it and buyers can buy it, and none of its open alerts is a "
            "problem to solve. A lower health score, or a warning of the marketplace that stops "
            "nothing, can still be open. "
            "needs_you: a problem is open; `reason` is the first one. not_read_since: Kuinn cannot "
            "say, its last answered read (`last_read_at`) is too old, the listing is paused, or "
            "its account is not connected. Read an unknown answer as not_read_since."
        )
    )
    reason: str | None = Field(default=None, description="The first problem, for `needs_you`.")
    kind: str | None = Field(
        default=None, description=f"{KIND_TEXT} Null when `answer` is not needs_you."
    )
    last_read_at: AwareDatetime | None = Field(
        default=None, description="When the marketplace last answered a read of this listing."
    )


class ListingStatusOut(WireModel):
    listing_id: UUID
    status: ListingStatus
    status_reason: str | None = None
    marketplace_state: MarketplaceState
    status_changed_at: AwareDatetime
    answer: ListingAnswerOut | None = Field(
        default=None,
        description=(
            "What the marketplace shows of the listing, whatever `status` says of Kuinn's own "
            "draft. Null when the marketplace has never shown it, while it still works on what "
            "was sent, and while monitoring is off for the brand."
        ),
    )


class ValidateRequest(StrictModel):
    listing_id: UUID
    listing_version_id: UUID | None = None


class ListingContentPatch(StrictModel):
    """A human edit: it creates a new version, and the editor can no longer approve it."""

    content: ListingContent
    keywords: ListingKeywords | None = None
    attributes: Annotated[dict[AttrKey, AttributeValue] | None, Field(max_length=200)] = None
    unlock: Annotated[list[LockPath], Field(max_length=MAX_LOCKS)] = Field(
        default_factory=list,
        description=(
            "Locked paths to release, so a regenerate may rewrite them again. Every path this "
            "edit changes is locked (an edited path stays locked). Content sent unchanged with "
            "only `unlock` makes no new version."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _no_unknown_nested_keys(cls, data: Any) -> Any:
        # Invariant 4: `ListingContent`/`ListingKeywords` are shared WireModels that drop unknown
        # keys; on a human edit a marketplace-only or unknown key is a 422, never a silent drop.
        if isinstance(data, dict):
            for name, model in (("content", ListingContent), ("keywords", ListingKeywords)):
                value = data.get(name)
                if isinstance(value, dict) and not set(value) <= set(model.model_fields):
                    raise PydanticCustomError(
                        "mkos_invalid", "Unknown key in {name}.", {"name": name}
                    )
        return data

    @model_validator(mode="after")
    def _no_control_chars(self) -> ListingContentPatch:
        # NUL breaks jsonb (a 500); other C0 controls are refused as well (\n and \t pass).
        if has_control_char(self.model_dump(mode="python")):
            raise PydanticCustomError("mkos_invalid", CONTROL_CHAR_MESSAGE)
        return self


class RegenerateRequest(StrictModel):
    instructions: Instructions | None = None
    sections: Annotated[list[Section] | None, Field(min_length=1, max_length=5)] = Field(
        default=None,
        description=(
            "Rewrite only these sections; every other part of the listing stays as it is. "
            "Locked paths are never rewritten (422 VALIDATION_FAILED on `sections` when every "
            "path asked for is locked). Omitted: the whole listing, locked paths kept."
        ),
    )
    for_answers: bool = Field(
        default=False,
        description=(
            "The seller's answers asked for it (`affected_sections`); recorded as the run's "
            "reason. Needs `sections`."
        ),
    )

    @model_validator(mode="after")
    def _sections(self) -> RegenerateRequest:
        if self.sections is not None and len(set(self.sections)) != len(self.sections):
            raise PydanticCustomError("mkos_invalid", "A section appears more than once.")
        if self.for_answers and not self.sections:
            raise PydanticCustomError("mkos_invalid", "for_answers needs sections.")
        return self


class DryRunRequest(StrictModel):
    listing: CanonicalListing
