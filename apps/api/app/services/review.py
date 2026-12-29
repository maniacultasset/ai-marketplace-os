"""Approve and reject, with maker-checker in the API and the database (S19 T8-T12; invariants
1, 2, 3, 10; DATABASE.md §7.1, :791-829; CANON.md:152 D13; T15, T40, T42, T88).

`approve_batch(uow, principal, items, http_key=)` runs in the caller's one transaction (the
`idempotent` one, so a replay returns the stored body and nothing runs twice):

1. one `batches` row (kind `approve` if any item approves, else `reject`; `item_count` = the
   request size, which the bulk backstop reads);
2. every target listing locked in one `ORDER BY id FOR UPDATE` statement, their current versions
   read, and the stored image reports of every approved version read in one SELECT (S17b);
3. each item in its own SAVEPOINT, so a refused item rolls back alone and a retry touches only
   the failed items. An approve, in order: missing → 404; paused/archived → 409; generating or
   publishing → 409 `LISTING_BUSY`; not the current version → 409 `STALE_VERSION`; status not
   `validated|needs_review`, or the version already approved once (CP-D4) → 409
   `INVALID_STATUS_TRANSITION`; a multi-item batch and not `validated` → 409
   `BULK_APPROVE_REQUIRES_VALIDATED`; a blocking image finding → 422 `IMAGE_NON_COMPLIANT`
   (S17b's gate: an unchecked image blocks, vision only warns; V1.1: an unresolved photo match
   `mismatch` blocks and `unsure` warns); a blocking marketplace check on
   the version (SI9 B4, `adapter_check`: mapping and the stored definition) → 422
   `VALIDATION_FAILED` with its items, so a stale verdict never approves what the adapter would
   refuse; the keyword value over its byte limit (`_keywords_gate`) → the same 422; no passed
   `rules_engine` run with the currently resolved pins → 409 `STALE_VERSION` (G9); the approver in the contributor
   chain, or not an active reviewer or owner (read `FOR SHARE`; an account whose email is
   unverified, made from a copied invite link, counts as not active: V1 hardening #12) → audit
   `listing.approve_denied`, item 403 `MAKER_CHECKER_VIOLATION`. ADR-0031: with the brand's
   `owner_self_approval` on, an active owner in the chain is allowed; its approval is a
   self-approval (`lv_guard` sets `listing_versions.self_approved` with the approval, and a
   `listing.self_approved` audit row sits beside `listing.approved`). Then the version's approval
   (`lv_guard` checks it again: MKC01 → the savepoint rolls back, the denial is audited, 403),
   the `approve` decision with the run's `facts_digest`, the move to `approved`, and the audit
   `listing.approved`.
   A reject checks the same up to the status (no pins, no maker-checker: a maker may reject),
   then writes the `reject` decision and moves to `blocked/rejected`; with `regenerate` it first
   passes the budget pre-check (429) and the photo check (an open clash between the Front photo
   and the details refuses the item 409 `IMAGE_NON_COMPLIANT`, `photo_match.refuse_open_clash`;
   the due checks were queued before the transaction; a plain reject stays allowed), enqueues a
   `listing_generate` job naming this request's key, writes the decision naming the job, and
   moves to `generating` (event `reject_regenerate`, the approval voided). The reviewer becomes the maker of the regenerated
   version.

v2-5 W2-A (PLAN D8, CD14, CD15): on an adopted listing (root version origin `import`, read once
per item with no switch) the image gate does not run and the marketplace-check and preview gates
refuse only on the text the publish would send (`adopted_changed`: published vs approved). Text
the approved version removes refuses it (`_removal_gate`): a PATCH cannot remove text.

The approver is always `principal.user_id`; nothing in the request names one. Feedback and
reasons are never logged. No adapter is imported and no publish job is written (invariant 1).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from mkos_schemas.codes import ERROR_CODE_META, ErrorCode
from mkos_schemas.enums import ErrorSource, RetryClass, Severity
from mkos_schemas.errors import MAX_ERROR_ITEMS, ErrorItem, ErrorReport
from mkos_schemas.images import ImageReport
from mkos_schemas.listing import CanonicalListing

from app.core.errors import ConflictError, DomainError, NotFoundError
from app.core.logging import get_logger
from app.core.rbac import Principal
from app.core.request_context import current_request_id
from app.core.seller_text import without_api_text
from app.repositories.listings import UserActor
from app.repositories.uow import TenantUnitOfWork, repositories_on
from app.services.adapter_check import adapter_check
from app.services.ai_credit import Refusal
from app.services.budget import (
    CREDIT_MESSAGES,
    BudgetExceededError,
    CreditPausedError,
    admit,
    refuse,
)
from app.services.generation import enqueue_generate
from app.services.generation_context import previous_listing
from app.services.image_gate import evaluate_image_gate
from app.services.listing_health.adopt import is_adopted
from app.services.listing_health.fixes import on_approved as on_fix_approved
from app.services.listing_health.fixes import on_rejected as on_fix_rejected
from app.services.listings import current_pins
from app.services.maker_checker import (
    ApproveBlock,
    VersionLink,
    approve_block,
    contributor_chain,
)
from app.services.photo_match import CLASH_MESSAGE, queue_ahead, refuse_open_clash
from app.services.photo_views import listing_findings
from app.services.publish_rules import (
    ADOPTED_REMOVAL_MESSAGE,
    adopted_patch_paths,
    adopted_removed_paths,
    blocks_adopted,
    resend_paths,
)
from app.services.rules_engine import evaluate
from app.services.rules_engine.text import limits_sent_keywords
from app.services.rules_loader import load_rules

log = get_logger(__name__)

REVIEWABLE: Final = frozenset({"validated", "needs_review"})
BUSY: Final = frozenset({"generating", "publishing"})
REJECTED: Final = "rejected"
# (from, event, to, reason): the transitions S19 makes, each a `listing_status_transitions` row
REVIEW_EDGES: Final = (
    ("validated", "approve", "approved", None),
    ("needs_review", "approve", "approved", None),
    ("validated", "reject", "blocked", REJECTED),
    ("needs_review", "reject", "blocked", REJECTED),
    ("validated", "reject_regenerate", "generating", None),
    ("needs_review", "reject_regenerate", "generating", None),
)
_MESSAGES: Final[Mapping[ErrorCode, str]] = {
    ErrorCode.NOT_FOUND: "listing_id not found.",
    ErrorCode.LISTING_PAUSED: "The listing is paused.",
    ErrorCode.LISTING_ARCHIVED: "The listing is archived.",
    ErrorCode.LISTING_BUSY: "The listing is generating or publishing.",
    ErrorCode.STALE_VERSION: "The version is not current, or its checks are out of date.",
    ErrorCode.INVALID_STATUS_TRANSITION: "The listing cannot be decided in its current status.",
    ErrorCode.BULK_APPROVE_REQUIRES_VALIDATED: (
        "A multi-item approve accepts only validated listings."
    ),
    ErrorCode.MAKER_CHECKER_VIOLATION: (
        "Whoever generated or edited this version cannot approve it."
    ),
    ErrorCode.BUDGET_EXCEEDED: "The daily generation budget is spent.",
    ErrorCode.AI_CREDIT_EXHAUSTED: CREDIT_MESSAGES["credit_exhausted"],
    ErrorCode.AI_PROVIDER_KEY_INVALID: CREDIT_MESSAGES["key_invalid"],
    ErrorCode.IMAGE_NON_COMPLIANT: "An image blocks the approval.",
    ErrorCode.VALIDATION_FAILED: "The marketplace check blocks the approval.",
    ErrorCode.INTERNAL_ERROR: "Internal error.",
}
_STATUS: Final[Mapping[ErrorCode, int]] = {
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.MAKER_CHECKER_VIOLATION: 403,
    ErrorCode.IMAGE_NON_COMPLIANT: 422,
    ErrorCode.VALIDATION_FAILED: 422,
    ErrorCode.BUDGET_EXCEEDED: 429,
    ErrorCode.AI_CREDIT_EXHAUSTED: 503,
    ErrorCode.AI_PROVIDER_KEY_INVALID: 503,
    ErrorCode.INTERNAL_ERROR: 500,
}
ALREADY_APPROVED: Final = "edit or regenerate to approve again"
# ADR-0031: the `reason` of a `listing.self_approved` audit row (the brand setting that allowed it)
SELF_APPROVAL_REASON: Final = "owner_self_approval"


@dataclass(frozen=True, slots=True)
class ReviewItem:
    listing_id: uuid.UUID
    version_id: uuid.UUID
    decision: str
    reason_code: str | None = None
    feedback: str | None = None
    regenerate: bool = False


@dataclass(frozen=True, slots=True)
class ItemOutcome:
    listing_id: uuid.UUID
    http_status: int
    listing_status: str | None = None
    job_id: uuid.UUID | None = None
    error: ErrorReport | None = None


@dataclass(frozen=True, slots=True)
class BatchOutcome:
    batch_id: uuid.UUID
    items: list[ItemOutcome]


class Refused(Exception):  # noqa: N818 - a per-item answer, not a fault
    """One item's refusal: its status and `ErrorReport`. Raised inside the item's SAVEPOINT, so
    whatever the item wrote rolls back."""

    def __init__(
        self, code: ErrorCode, report: ErrorReport | None = None, *, status: int | None = None
    ) -> None:
        super().__init__(code.value)
        self.code = code
        self.status = _STATUS.get(code, 409) if status is None else status
        self.report = report or item_report(code)


def item_report(code: ErrorCode, message: str | None = None) -> ErrorReport:
    retryable = ERROR_CODE_META[code].retry_class is RetryClass.AUTO_RETRY
    return ErrorReport(
        status="failed",
        error_code=code,
        retryable=retryable,
        errors=[
            ErrorItem(
                field="listing",
                error_code=code,
                message=message or _MESSAGES.get(code, "The item was refused."),
                source=ErrorSource.SYSTEM,
                retryable=retryable,
            )
        ],
        request_id=current_request_id(),
    )


@dataclass(frozen=True, slots=True)
class _Ctx:
    uow: TenantUnitOfWork
    principal: Principal
    http_key: str
    batch_id: uuid.UUID
    multi: bool
    versions: Mapping[uuid.UUID, Any]
    image_reports: Mapping[uuid.UUID, Mapping[Any, ImageReport]]
    regenerate_refusal: Refusal | None = None
    # V1.1 (client feedback item 9): the unresolved photo matches (`mismatch` or `unsure`)
    photo_matches: Mapping[uuid.UUID, str] = field(default_factory=dict)


def _gate(listing: Any | None, item: ReviewItem) -> Any:
    """The checks an approve and a reject share, in the documented order."""
    if listing is None:
        raise Refused(ErrorCode.NOT_FOUND)
    if listing.paused_at is not None:
        raise Refused(ErrorCode.LISTING_PAUSED)
    if listing.archived_at is not None:
        raise Refused(ErrorCode.LISTING_ARCHIVED)
    if listing.status in BUSY:
        raise Refused(ErrorCode.LISTING_BUSY)
    if listing.current_version_id is None or item.version_id != listing.current_version_id:
        raise Refused(ErrorCode.STALE_VERSION)
    if listing.status not in REVIEWABLE:
        raise Refused(ErrorCode.INVALID_STATUS_TRANSITION)
    return listing


def bulk_check(multi: bool, status: str) -> None:
    """T42: a multi-item approve accepts only `validated` (the database's REV01 backstop
    checks the same)."""
    if multi and status != "validated":
        raise Refused(ErrorCode.BULK_APPROVE_REQUIRES_VALIDATED)


def _version_images(listing: Any, version: Any) -> list[uuid.UUID]:
    canonical = previous_listing(listing, version)
    return [] if canonical is None else [ref.image_id for ref in canonical.images]


async def adopted_changed(uow: Any, listing: Any, version: Any) -> frozenset[str] | None:
    """v2-5 W2-A T24 (PLAN D8, CD14, CD15): None for a Kuinn listing (every gate as before);
    for an adopted (import-rooted) listing, the paths the publish would send: the
    `adopted_patch_paths` of its published version and `version`, never `changed_paths`. One
    read per listing, no switch read."""
    if not await is_adopted(uow, listing.id):
        return None
    paths = await adopted_paths(uow, listing, previous_listing(listing, version))
    # T66: a send again has the published text, so its own difference is empty
    return paths | resend_paths(getattr(version, "changed_paths", None))


async def adopted_paths(
    uow: Any, listing: Any, approved: CanonicalListing | None
) -> frozenset[str]:
    """`adopted_changed` for an adopted listing whose new text is `approved` (a seller edit reads
    it before its version is written): the published -> `approved` text diff."""
    if approved is None:  # unreadable: the strictest gate, every text path counts as changed
        return frozenset({"content.title", "content.bullets", "content.description"})
    published_id = listing.published_version_id
    published = (
        None if published_id is None else await uow.listing_versions.get(listing.id, published_id)
    )
    return frozenset(adopted_patch_paths(previous_listing(listing, published), approved))


async def _removal_gate(
    ctx: _Ctx, listing: Any, version: Any, changed: frozenset[str] | None
) -> None:
    """v2-5 W2-A (review finding 2): on an adopted listing (`changed` set), text the approved
    version removes or blanks refuses the item 422 `VALIDATION_FAILED`, one item per path: the
    PATCH only replaces, so the marketplace would keep it while the ledger says it is gone.
    Provisional (fail closed) until the owner rules on removals."""
    if changed is None:
        return
    approved = previous_listing(listing, version)
    published_id = listing.published_version_id
    row = (
        None
        if published_id is None
        else await ctx.uow.listing_versions.get(listing.id, published_id)
    )
    published = previous_listing(listing, row)
    if approved is None or published is None:
        return  # nothing readable to compare: the diff gate already counts every path
    removed = adopted_removed_paths(published, approved)
    if not removed:
        return
    report = ErrorReport(
        status="failed",
        error_code=ErrorCode.VALIDATION_FAILED,
        retryable=False,
        errors=[
            ErrorItem(
                field=path,
                error_code=ErrorCode.VALIDATION_FAILED,
                severity=Severity.ERROR,
                message=ADOPTED_REMOVAL_MESSAGE,
                source=ErrorSource.SYSTEM,
                retryable=False,
            )
            for path in removed[:MAX_ERROR_ITEMS]
        ],
        request_id=current_request_id(),
        listing_id=listing.id,
    )
    raise Refused(ErrorCode.VALIDATION_FAILED, report)


def _blocking(items: Sequence[ErrorItem], changed: frozenset[str] | None) -> list[ErrorItem]:
    if changed is None:
        return list(items)
    return [item for item in items if blocks_adopted(item.field, changed)]


async def _image_gate(
    ctx: _Ctx, listing: Any, version: Any, changed: frozenset[str] | None = None
) -> None:
    """S17b's gate over the version's images, plus (feedback 7 and 8) the product's missing
    required photo views and size chart, which block even a listing with no image. v2-5 W2-A
    (D8): never on an adopted listing (`changed` set): its images are neither managed nor sent,
    so a missing view or size chart cannot block the approval of a text diff."""
    if changed is not None:
        return
    canonical = previous_listing(listing, version)
    if canonical is None:
        return
    views = await listing_findings(ctx.uow, canonical)
    if not canonical.images and not views:
        return
    market = canonical.marketplace
    stored = {
        image_id: reports[market]
        for image_id, reports in ctx.image_reports.items()
        if market in reports
    }
    pipeline = [ImageReport.model_validate(r) for r in (version.image_reports_json or [])]
    result = evaluate_image_gate(canonical, stored, pipeline, views, ctx.photo_matches)
    if result.blocking:
        report = ErrorReport(
            status="failed",
            error_code=ErrorCode.IMAGE_NON_COMPLIANT,
            retryable=False,
            errors=[*result.blocking, *result.warnings],
            request_id=current_request_id(),
            listing_id=listing.id,
        )
        raise Refused(ErrorCode.IMAGE_NON_COMPLIANT, report)


async def _adapter_gate(ctx: _Ctx, listing: Any, changed: frozenset[str] | None = None) -> None:
    """SI9 B4: the marketplace check on the current version (the one approved); a blocking item
    refuses the item 422 `VALIDATION_FAILED` with the check's items. v2-5 W2-A (D8): on an
    adopted listing only an item that `blocks_adopted` refuses (a text path outside the
    diff does not)."""
    adapter = await adapter_check(ctx.uow, listing.id)
    if adapter is None or not _blocking(adapter.blocking, changed):
        return
    report = ErrorReport(
        status="failed",
        error_code=ErrorCode.VALIDATION_FAILED,
        retryable=False,
        errors=list(adapter.errors),
        request_id=current_request_id(),
        listing_id=listing.id,
    )
    raise Refused(ErrorCode.VALIDATION_FAILED, report)


async def full_keywords(uow: Any, listing: Any, version: Any) -> ErrorReport | None:
    """The refusal of `version` for the byte limit of the one keyword value that is sent, or None
    when it fits (or the version is unreadable). Read by the approve and by the publish, each of
    which then asks whether it would send the keywords."""
    canonical = previous_listing(listing, version)
    if canonical is None:
        return None
    ruleset = (
        await load_rules(
            uow,
            tenant_id=listing.tenant_id,
            marketplace=listing.marketplace,
            category=listing.category,
        )
    ).ruleset
    limits = [rule for rule in ruleset.rules if limits_sent_keywords(rule)]
    report = evaluate(canonical, ruleset.model_copy(update={"rules": limits}))
    if not report.blocking:
        return None
    return report.model_copy(update={"request_id": current_request_id()})


async def _keywords_gate(
    ctx: _Ctx, listing: Any, version: Any, changed: frozenset[str] | None = None
) -> None:
    """The byte limit of the one keyword value that is sent, asked again at the approve with or
    without a stored marketplace definition: a run stored before that limit read both lists
    still says "passed" under the same pins, and an approve needs no read first."""
    report = await full_keywords(ctx.uow, listing, version)
    if report is not None and _blocking(report.blocking, changed):
        raise Refused(ErrorCode.VALIDATION_FAILED, report)


async def _preview_gate(ctx: _Ctx, listing: Any, changed: frozenset[str] | None = None) -> None:
    """SI11 T8 (P:A3, D6): an open ERROR of the marketplace's dry run on the current version
    refuses the item 422 `VALIDATION_FAILED` with those rows as items. A check that is pending or
    failed, a WARNING, or a row of an older version never refuses. v2-5 W2-A (D8): on an adopted
    listing only a row that `blocks_adopted` refuses."""
    rows = [
        row
        for row in await ctx.uow.listing_issues.open_errors(
            listing.id, ["amazon_adapter"], channel="preview"
        )
        if row.listing_version_id == listing.current_version_id
        and (changed is None or blocks_adopted(row.field_path, changed))
    ]
    if not rows:
        return
    items = [
        ErrorItem(
            field=row.field_path,
            error_code=ErrorCode(row.error_code),
            severity=Severity.ERROR,
            message=without_api_text(row.plain_message or row.message) or row.message,
            source=ErrorSource.AMAZON_ADAPTER,
            retryable=False,
            raw_code=row.marketplace_code,
        )
        for row in rows[:MAX_ERROR_ITEMS]
    ]
    report = ErrorReport(
        status="failed",
        error_code=ErrorCode.VALIDATION_FAILED,
        retryable=False,
        errors=items,
        request_id=current_request_id(),
        listing_id=listing.id,
    )
    raise Refused(ErrorCode.VALIDATION_FAILED, report)


async def _pins_digest(
    ctx: _Ctx, listing: Any, version: Any, changed: frozenset[str] | None = None
) -> bytes:
    """The passed run's `facts_digest` when a run with the current pins passed, else 409.
    v2-5 W2-A (D8): on an adopted listing (`changed` set) a run whose every blocking item is one
    `blocks_adopted` lets through (a seller fact or text the PATCH never sends) counts as passed:
    an imported product has no MRP, price or colour, and none of them is sent."""
    pins = await current_pins(ctx.uow, listing)
    run = await ctx.uow.validation_runs.find_equal_pins(
        version.id, pins.rules_version, pins.template_id, pins.template_version, pins.facts_digest
    )
    # lazy: `adopted_checks` reads `adopted_paths` from this module
    from app.services.adopted_checks import adopted_passed

    if run is None or run.facts_digest is None:
        raise Refused(ErrorCode.STALE_VERSION)
    if not run.passed and (changed is None or not adopted_passed(run, changed)):
        raise Refused(ErrorCode.STALE_VERSION)
    digest: bytes = run.facts_digest
    return digest


async def version_chain(
    uow: TenantUnitOfWork, listing_id: uuid.UUID, version_id: uuid.UUID
) -> frozenset[uuid.UUID]:
    """Every contributor of `version_id` since the last generation (maker_checker module)."""
    links = {
        row.id: VersionLink(
            id=row.id,
            origin=row.origin,
            parent_version_id=row.parent_version_id,
            changed_paths=row.changed_paths,
            generated_by_user_id=row.generated_by_user_id,
            edited_by_user_id=row.edited_by_user_id,
        )
        for row in await uow.listing_versions.chain_links(listing_id)
    }
    return contributor_chain(version_id, links)


async def _maker_checker(ctx: _Ctx, listing: Any, version: Any) -> ApproveBlock | None:
    """The approve block, None when the approver is an active reviewer or owner outside the
    chain, or (ADR-0031) an active owner in it while the brand's `owner_self_approval` is on.
    Whether an approval is a self-approval is `lv_guard`'s mark (`listing_versions.self_approved`),
    not decided here."""
    approver = ctx.principal.user_id
    chain = await version_chain(ctx.uow, listing.id, version.id)
    member = await ctx.uow.members.approver_state(approver)
    return approve_block(
        approver,
        role=None if member is None else member[0],
        active=member is not None and member[1],
        chain=chain,
        owner_self_approval=await ctx.uow.tenants.owner_self_approval(),
    )


async def _audit(ctx: _Ctx, listing: Any, action: str, **kw: Any) -> None:
    await ctx.uow.audit.write(
        tenant_id=ctx.principal.tenant_id,
        actor_type="user",
        actor_user_id=ctx.principal.user_id,
        action=action,
        entity_type="listing",
        entity_id=listing.id,
        **kw,
    )


async def _deny(ctx: _Ctx, listing_id: uuid.UUID, status: str) -> ItemOutcome:
    await ctx.uow.audit.write(
        tenant_id=ctx.principal.tenant_id,
        actor_type="user",
        actor_user_id=ctx.principal.user_id,
        action="listing.approve_denied",
        entity_type="listing",
        entity_id=listing_id,
        reason=ErrorCode.MAKER_CHECKER_VIOLATION.value,
    )
    log.info("listing.approve_denied", listing_id=str(listing_id))
    refused = Refused(ErrorCode.MAKER_CHECKER_VIOLATION)
    return ItemOutcome(listing_id, refused.status, status, error=refused.report)


async def _approve_one(ctx: _Ctx, listing: Any, item: ReviewItem) -> ItemOutcome:
    _gate(listing, item)
    version = ctx.versions.get(item.version_id)
    if version is None:  # the listing's own current version: unreachable unless deleted
        raise Refused(ErrorCode.STALE_VERSION)
    if version.approved_by_user_id is not None:
        raise Refused(ErrorCode.INVALID_STATUS_TRANSITION)  # CP-D4: ALREADY_APPROVED
    bulk_check(ctx.multi, listing.status)
    changed = await adopted_changed(ctx.uow, listing, version)  # v2-5 W2-A: None = Kuinn
    await _image_gate(ctx, listing, version, changed)
    await _adapter_gate(ctx, listing, changed)
    await _keywords_gate(ctx, listing, version, changed)
    await _preview_gate(ctx, listing, changed)
    await _removal_gate(ctx, listing, version, changed)
    digest = await _pins_digest(ctx, listing, version, changed)
    block = await _maker_checker(ctx, listing, version)
    if block is not None:
        return await _deny(ctx, listing.id, listing.status)
    uow = ctx.uow
    # lv_guard alone decides and marks a self-approval; the audit follows its mark
    self_approved = await uow.listing_versions.approve(
        listing.id, version.id, ctx.principal.user_id
    )
    if self_approved is None:
        raise Refused(ErrorCode.INVALID_STATUS_TRANSITION)
    await uow.review_decisions.insert_approve(
        listing.id,
        version.id,
        batch_id=ctx.batch_id,
        facts_digest=digest,
        request_id=current_request_id(),
    )
    # v2-5 T22: a listing-health fix of this version is approved with it (the fix guard needs
    # the version's approval first); one indexed read when there is none
    await on_fix_approved(uow, listing.id, version.id)
    from_status = listing.status
    moved = await uow.listings.move(
        listing,
        to="approved",
        event="approve",
        actor=UserActor(ctx.principal.user_id),
        approved_version_id=version.id,
    )
    await _audit(
        ctx,
        listing,
        "listing.approved",
        before=json.dumps({"status": from_status}),
        after=json.dumps({"status": "approved"}),
    )
    if self_approved:
        # ADR-0031: every approval of one's own work is visibly recorded
        await _audit(
            ctx,
            listing,
            "listing.self_approved",
            after=json.dumps({"status": "approved"}),
            reason=SELF_APPROVAL_REASON,
        )
    log.info(
        "listing.approved",
        listing_id=str(listing.id),
        version_id=str(version.id),
        self_approval=self_approved,
    )
    return ItemOutcome(listing.id, 200, moved.status)


async def _reject_one(ctx: _Ctx, listing: Any, item: ReviewItem) -> ItemOutcome:
    _gate(listing, item)
    if item.reason_code is None or item.feedback is None:  # the request model refuses it first
        raise Refused(ErrorCode.INVALID_STATUS_TRANSITION)
    uow = ctx.uow
    actor = UserActor(ctx.principal.user_id)
    from_status = listing.status
    job_id: uuid.UUID | None = None
    if item.regenerate:
        try:
            refuse(ctx.regenerate_refusal, datetime.now(UTC))
        except BudgetExceededError:
            raise Refused(ErrorCode.BUDGET_EXCEEDED) from None
        except CreditPausedError as exc:
            raise Refused(exc.code) from None
        try:
            await refuse_open_clash(uow, listing.product_id)
        except ConflictError as exc:
            report = item_report(exc.code, CLASH_MESSAGE)
            raise Refused(exc.code, report, status=409) from None
        job_id = await enqueue_generate(uow, ctx.principal, ctx.http_key, listing.id, None)
    await uow.review_decisions.insert_reject(
        listing.id,
        item.version_id,
        reason_code=item.reason_code,
        feedback=item.feedback,
        batch_id=ctx.batch_id,
        regeneration_job_id=job_id,
        request_id=current_request_id(),
    )
    await on_fix_rejected(  # v2-5 T22; DOC 2.15: the reason is kept as fix feedback
        uow,
        listing.id,
        item.version_id,
        reason_code=item.reason_code,
        note=item.feedback,
        user_id=ctx.principal.user_id,
    )
    if job_id is None:
        moved = await uow.listings.move(
            listing, to="blocked", event="reject", reason=REJECTED, actor=actor
        )
    else:
        moved = await uow.listings.move(
            listing,
            to="generating",
            event="reject_regenerate",
            actor=actor,
            clear_approval=True,
        )
    await _audit(
        ctx,
        listing,
        "listing.rejected",
        before=json.dumps({"status": from_status}),
        after=json.dumps({"status": moved.status, "status_reason": moved.status_reason}),
        reason=item.reason_code,
    )
    log.info("listing.rejected", listing_id=str(listing.id), regenerate=item.regenerate)
    return ItemOutcome(listing.id, 200, moved.status, job_id=job_id)


def _code_of(exc: DomainError) -> ErrorCode:
    if isinstance(exc, NotFoundError):
        return ErrorCode.NOT_FOUND
    if isinstance(exc, ConflictError):
        return exc.code
    return ErrorCode.INTERNAL_ERROR


async def _one(ctx: _Ctx, listings: Mapping[uuid.UUID, Any], item: ReviewItem) -> ItemOutcome:
    listing = listings.get(item.listing_id)
    # read before the savepoint: after a rollback the row's attributes are not touched again
    status: str | None = None if listing is None else listing.status
    try:
        async with ctx.uow.session.begin_nested():
            if item.decision == "approve":
                return await _approve_one(ctx, listing, item)
            return await _reject_one(ctx, listing, item)
    except Refused as refused:
        return ItemOutcome(item.listing_id, refused.status, status, error=refused.report)
    except DomainError as exc:
        # a guard's refusal (the savepoint is rolled back): MKC01 is the maker-checker backstop
        code = _code_of(exc)
        if code is ErrorCode.MAKER_CHECKER_VIOLATION and status is not None:
            async with ctx.uow.session.begin_nested():
                return await _deny(ctx, item.listing_id, status)
        if code is ErrorCode.INTERNAL_ERROR:
            raise
        mapped = Refused(code)
        return ItemOutcome(item.listing_id, mapped.status, status, error=mapped.report)


async def _photo_matches(uow: TenantUnitOfWork, image_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    """V1.1: what the gate says of these images' photo matches (`photo_match.unresolved`), read
    only while `PHOTO_MATCH_ENABLED` is on (off: nothing blocks or warns)."""
    from app.core.config import get_settings
    from app.services.photo_match import live_jobs, read_state, unresolved

    if not image_ids or not get_settings().photo_match_enabled:
        return {}
    now = datetime.now(UTC)
    found: dict[uuid.UUID, str] = {}
    stored = await uow.images.photo_matches_for_images(image_ids)
    live = await live_jobs(uow, [raw for raw, _clean in stored.values()])
    for image_id, (raw, clean) in stored.items():
        verdict = unresolved(read_state(raw, clean_hash=clean, now=now, live=live))
        if verdict is not None:
            found[image_id] = verdict
    return found


async def approve_batch(
    uow: TenantUnitOfWork,
    principal: Principal,
    items: Sequence[ReviewItem],
    *,
    http_key: str,
    regenerate_refusal: Refusal | None = None,
) -> BatchOutcome:
    """`regenerate_refusal` is the admission answer the caller read before its transaction
    (`services.budget.admit`); every reject-and-regenerate item refuses with it."""
    if not items:
        raise ValueError("an approve batch has at least one item")
    kind = "approve" if any(i.decision == "approve" for i in items) else "reject"
    batch = await uow.batches.insert(
        kind, len(items), principal.user_id, request_id=current_request_id()
    )
    listings = await uow.listings.lock_many([i.listing_id for i in items])
    current = [lst.current_version_id for lst in listings.values() if lst.current_version_id]
    versions = await uow.listing_versions.get_many(current)
    image_ids = [
        image_id
        for i in items
        if i.decision == "approve"
        and (lst := listings.get(i.listing_id)) is not None
        and (v := versions.get(i.version_id)) is not None
        and v.listing_id == lst.id
        for image_id in _version_images(lst, v)
    ]
    reports = await uow.images.live_reports_for_images(image_ids) if image_ids else {}
    matches = await _photo_matches(uow, image_ids)
    ctx = _Ctx(
        uow=uow,
        principal=principal,
        http_key=http_key,
        batch_id=batch.id,
        multi=len(items) > 1,
        versions=versions,
        image_reports=reports,
        regenerate_refusal=regenerate_refusal,
        photo_matches=matches,
    )
    return BatchOutcome(batch.id, [await _one(ctx, listings, item) for item in items])


def outcome_body(outcome: BatchOutcome) -> dict[str, Any]:
    """The `BatchResult` body (JSON-ready; the router validates it)."""
    return {
        "batch_id": str(outcome.batch_id),
        "items": [
            {
                "listing_id": str(i.listing_id),
                "http_status": i.http_status,
                "listing_status": i.listing_status,
                "job_id": None if i.job_id is None else str(i.job_id),
                "error": None if i.error is None else i.error.model_dump(mode="json"),
            }
            for i in outcome.items
        ],
    }


async def accept_review(
    principal: Principal, key: str, path: str, payload: bytes, items: Sequence[ReviewItem]
) -> dict[str, Any]:
    """The route's idempotent transaction: 200 with per-item results, stored under the key."""
    from app.services.idempotency import idempotent

    # the admission read runs first, holding no connection, and only for a batch that may spend
    regenerates = [i.listing_id for i in items if i.decision == "reject" and i.regenerate]
    refusal = await admit(principal.tenant_id, datetime.now(UTC)) if regenerates else None
    if regenerates and refusal is None:  # the due photo checks, kept when the item is refused
        await queue_ahead(principal, listing_ids=regenerates)

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        outcome = await approve_batch(
            uow, principal, items, http_key=key, regenerate_refusal=refusal
        )
        return 200, outcome_body(outcome)

    _status, stored = await idempotent(principal, key, "POST", path, payload, handler)
    return stored
