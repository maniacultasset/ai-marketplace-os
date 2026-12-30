"""Job payloads v1 of the publish family (S21 CP11; DW8; EXECUTION-PLAN.md:291-293).

`job_runs.payload_json` of a `listing_publish` job is `PublishJobPayload` and of a
`listing_status_sync` job `StatusSyncPayload`. Both ignore unknown keys, so the previous worker
still runs a job the new API enqueued; a change is additive only (a new optional key), and a `v`
other than 1 is refused (`ValueError`), never guessed. The retry paths are computed by the job from
`publish_field_results` (DATABASE.md:887), never carried in the payload.

SI11 (ADR-0028): `trigger = "resolution"` marks a job the resolution engine enqueued (an automatic
resend, a re-check); the engine counts those jobs for its 3-cycle cap. `trigger = "read"` marks a
publish job that only reads: it settles a first send that had no answer, and never sends (a worker
that does not know the value refuses the job). A `listing_status_sync` job
with `op = "preview"` is the marketplace dry run of `version_id`, not a status read.
"""

from __future__ import annotations

from typing import Any, Literal, Self
from uuid import UUID

from mkos_schemas.jobs import MAX_TARGET_FIELDS
from pydantic import BaseModel, ConfigDict, Field, model_validator

PublishMode = Literal["publish", "retry_fields", "resume"]
SyncReason = Literal["scheduled", "refresh", "daily"]
Trigger = Literal["user", "resolution", "read"]
SyncTrigger = Literal["system", "resolution"]
SyncOp = Literal["sync", "preview"]


class _Payload(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    v: Literal[1] = 1


class PublishJobPayload(_Payload):
    listing_id: UUID
    listing_version_id: UUID
    mode: PublishMode = "publish"
    trigger: Trigger = "user"


class StatusSyncPayload(_Payload):
    listing_id: UUID
    reason: SyncReason = "scheduled"
    op: SyncOp = "sync"
    version_id: UUID | None = None
    trigger: SyncTrigger = "system"
    # fix round 3: a preview's inputs key (version, repairs, seller facts); a replay is taken
    # only from the version's newest preview, and only when this matches
    basis: str | None = None


class AutoFixPayload(_Payload):
    """SI11 T15: a `listing_generate` job the resolution engine enqueued to fix content. Stored
    whole (never through `dump`): `trigger` must stay in `payload_json`, so the 3-cycle cap counts
    the job and the human mark never takes it for a member's request."""

    listing_id: UUID
    mode: Literal["auto_fix", "ai_field"] = "auto_fix"
    base_version_id: UUID
    issue_ids: tuple[UUID, ...] = Field(default=(), max_length=50)
    trigger: Literal["resolution"] = "resolution"
    # T16 (`ai_field`): the paths the model may rewrite and one feedback line per refusal
    target_fields: tuple[str, ...] = Field(default=(), max_length=MAX_TARGET_FIELDS)
    feedback: tuple[str, ...] = Field(default=(), max_length=5)


class HealthFixPayload(_Payload):
    """v2-5 T18: a person's listing-health fix, a `listing_generate` job with `mode health_fix`.
    `run_listing_generate` routes it to `run_health_fix` before any reservation (the body
    reserves its own), so it never reaches the whole regenerate. `fix_id` names the
    `optimization_versions` row the job drafts; `base_version_id` is the version the fix is built
    on. An older worker reads an unknown mode as a whole regenerate: the dispatch must ship
    before the API enqueues one (the rollout guard refuses a payload whose fix row is gone)."""

    listing_id: UUID
    mode: Literal["health_fix"] = "health_fix"
    base_version_id: UUID
    fix_id: UUID
    scan_id: UUID
    # empty only for a rollback, which has no issue to fix
    issue_keys: tuple[str, ...] = Field(default=(), max_length=50)
    target_fields: tuple[str, ...] = Field(min_length=1, max_length=MAX_TARGET_FIELDS)
    # a rollback: the fix whose earlier text this one puts back, with no model writing text. An
    # older worker does not know the key and refuses the empty `issue_keys`, so it never runs a
    # model on it.
    rollback_of: UUID | None = None
    # DOC 2.13 (fix safety): set only on the apply job of a deferred fix, which drafts the
    # changes of this passing `validation` event with no model call, as version `version_id`
    # with the after-scan `after_scan_id` (its input digest `after_digest`, hex, and the
    # category pack version its re-score request carried, `after_pack_version`). An older
    # worker ignores them and runs the whole fix on the `generating` listing (no harm: a person
    # still approves it).
    checked_event_id: UUID | None = None
    version_id: UUID | None = None
    after_scan_id: UUID | None = None
    after_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    after_pack_version: int | None = None

    @model_validator(mode="after")
    def _issues_or_rollback(self) -> HealthFixPayload:
        if bool(self.issue_keys) == (self.rollback_of is not None):
            raise ValueError("a fix names its issues, a rollback names its fix")
        return self


# V2 (0042, v2-5 CR2): `health_fix`, a proposed listing-health fix's model call
RunReason = Literal[
    "generate", "regenerate", "section_regenerate", "answers_applied", "resolution", "health_fix"
]


class SectionPayload(_Payload):
    """Client feedback 14: a seller's section regenerate, a `listing_generate` job with `mode
    sections`. The model's result is merged so only `target_fields` change (the `ai_field`
    merge), and every locked path stays the base version's. `reason` is `section_regenerate`
    (the seller's button) or `answers_applied` (Update these sections). The instructions ride on
    the `regenerate_requested` row, as on a whole regenerate. No `trigger`: a person asked, so
    the resolution cap never counts it. An older worker reads an unknown mode as a whole
    regenerate, so a job enqueued during a rollout still runs."""

    listing_id: UUID
    mode: Literal["sections"] = "sections"
    base_version_id: UUID
    target_fields: tuple[str, ...] = Field(min_length=1, max_length=MAX_TARGET_FIELDS)
    reason: Literal["section_regenerate", "answers_applied"] = "section_regenerate"


# SI11 keys left out at their default, so every payload written before SI11 (and every user job
# since) stays byte-equal: an older worker, the fixtures and the job keys see no change.
_OMIT_AT_DEFAULT = frozenset(
    {
        "trigger",
        "op",
        "version_id",
        "basis",
        "checked_event_id",
        "after_scan_id",
        "after_digest",
        "after_pack_version",
        "rollback_of",
    }
)


def dump(payload: _Payload) -> dict[str, Any]:
    """The JSON stored in `job_runs.payload_json`."""
    data = payload.model_dump(mode="json")
    fields = type(payload).model_fields
    for key in _OMIT_AT_DEFAULT & set(data):
        if getattr(payload, key) == fields[key].default:
            del data[key]
    return data


class DiagnosisPayload(_Payload):
    """SI13 T12: a `brand_embed` job with `entity_type 'error_proposal'` that drafts one
    error-map proposal (CP-D1). Holds ids only, never marketplace text."""

    op: Literal["diagnose"] = "diagnose"
    proposal_id: UUID
    sample_issue_id: UUID


class CatalogImportPayload(_Payload):
    """v2-1 T23: a `bulk_import` job about a `catalog_import` (entity = the account)."""

    op: Literal["catalog_import"]
    marketplace_account_id: UUID


class CompetitorRefreshPayload(_Payload):
    """v2-6 W3CA-25 (PLAN NAMES): a `bulk_import` job about a `competitor_refresh` (entity = the
    listing, or since V2 Week 2 T15 the product; `listing_id` stays NULL on the row, D5). It names
    exactly one of the two. Ids only. Unlike the older payloads it
    refuses an unknown key, so a mistyped field fails the job instead of being dropped."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    op: Literal["competitor_refresh"]
    listing_id: UUID | None = None
    product_id: UUID | None = None
    marketplace_account_id: UUID

    @model_validator(mode="after")
    def _one_owner(self) -> Self:
        if (self.listing_id is None) == (self.product_id is None):
            raise ValueError("a competitor refresh names a listing or a product")
        return self
