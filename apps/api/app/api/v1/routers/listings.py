"""Listing routes: S18's generate, regenerate, status, content patch and validate; S20's preview;
S19's list, detail, history and approve; S21's publish, field retry, submissions and
refresh-status.

`GET /listings` is registered before `GET /listings/{listing_id}`; the batch ops
(`generate|validate|approve|publish`) are POST-only, so they never shadow a listing id.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from fastapi import Path as PathParam
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ListingStatus, Marketplace
from mkos_schemas.jobs import GenerateListingRequest, JobAccepted
from mkos_schemas.publish import MarketplacePreview, SubmissionOut
from mkos_schemas.validation import ValidationSummary

from app.api.errors import ApiError, NotImplementedYet
from app.api.pagination import (
    PageInfo,
    PageParams,
    TaggedPageParams,
    decode_tagged_cursor,
    encode_cursor,
    encode_tagged_cursor,
)
from app.api.v1.admission import admission_error
from app.api.v1.deps import IdempotencyKey, IfMatch, get_current_principal
from app.api.v1.schemas.batches import (
    ApproveRequest,
    BatchAccepted,
    BatchDraftAccepted,
    BatchDraftRequest,
    BatchResult,
    PublishRequest,
)
from app.api.v1.schemas.field_requirements import (
    AttributeRequirementOut,
    FieldRequirementOut,
    ListingRequirementsOut,
)
from app.api.v1.schemas.home import BUCKET_FILTER_DESCRIPTION, ListingBucketFilter
from app.api.v1.schemas.issue_history import IssueHistoryOut
from app.api.v1.schemas.listings import (
    AuditEventOut,
    ListingAnswerOut,
    ListingContentPatch,
    ListingDetail,
    ListingHistoryPage,
    ListingOut,
    ListingPage,
    ListingStatusOut,
    ListingVersionOut,
    ListingVersionPage,
    RegenerateRequest,
    ValidateRequest,
)
from app.api.v1.schemas.resolution import FixesAppliedOut, ResolutionOut
from app.api.v1.schemas.submissions import SubmissionPage
from app.api.v1.surface import OPS, route
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.rbac import Principal
from app.services import (
    field_requirements,
    generation,
    listing_edit,
    listing_preview,
    listing_reads,
    listing_validate,
    monitoring_listings,
    publish,
    review,
    submission_reads,
)
from app.services.budget import BudgetExceededError, CreditPausedError
from app.services.bulk_draft import request as bulk_draft

router = APIRouter()
ListingId = Annotated[UUID, PathParam()]
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


def _budget(exc: BudgetExceededError) -> ApiError:
    return ApiError(
        429,
        ErrorCode.BUDGET_EXCEEDED,
        exc.message,
        headers={"Retry-After": str(exc.retry_after_s)},
    )


def _credit(exc: CreditPausedError) -> ApiError:
    """SI10 decision 7: 503 with the calm text and no `Retry-After` (a top-up is a person's job)."""
    return ApiError(503, exc.code, exc.message)


@route(router, OPS["listings_generate"])
async def listings_generate(
    body: GenerateListingRequest,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> JobAccepted:
    """Start AI generation for one product on one marketplace: 202 with the job."""
    try:
        stored = await generation.accept_generate(
            principal, idempotency_key, request.url.path, body
        )
    except BudgetExceededError as exc:
        raise _budget(exc) from None
    except CreditPausedError as exc:
        raise _credit(exc) from None
    return JobAccepted.model_validate(stored)


@route(router, OPS["listings_generate_batch"])
async def listings_generate_batch(
    body: BatchDraftRequest,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> BatchDraftAccepted:
    """Draft many products (a variant drafts its style) on the given marketplaces, server-side:
    one call, and the run keeps going after the page closes. 202 with the batch and its driver
    job. Any product id that is not the brand's is 404 and nothing starts. One run per brand at
    a time (429 RATE_LIMITED); nothing left to draft is 409; 501 while bulk drafting is off."""
    if not v2_feature_on("LISTING_HEALTH_ENABLED", principal.tenant_id, get_settings()):
        raise NotImplementedYet("listings_generate_batch")
    try:
        stored = await bulk_draft.accept_selection_draft(
            principal,
            idempotency_key,
            request.url.path,
            body.product_ids,
            [m.value for m in body.marketplaces],
            body.model_dump_json().encode(),
        )
    except (BudgetExceededError, CreditPausedError) as exc:
        raise admission_error(exc) from None
    return BatchDraftAccepted.model_validate(stored)


@route(router, OPS["listings_validate"])
async def listings_validate(
    body: ValidateRequest, principal: CurrentPrincipal
) -> ValidationSummary:
    """Schema, rules and vision checks. A rules failure is 200 with `passed: false`, never 422;
    422 is only for a malformed request."""
    return await listing_validate.validate(principal, body.listing_id, body.listing_version_id)


@route(router, OPS["listings_approve"])
async def listings_approve(
    body: ApproveRequest,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> BatchResult:
    """Approve or reject up to 200 listings. The approver is the JWT subject; whoever generated
    or edited a version cannot approve it (403 MAKER_CHECKER_VIOLATION per item). The request is
    200 with each item's own `http_status` and `error`."""
    # CP12 on every item's feedback, not only `regenerate`: a stored reject's feedback joins every
    # later generation context of the listing, which would refuse a secret-shaped key at claim.
    for index, i in enumerate(body.items):
        generation.check_instructions(i.feedback, f"items[{index}].feedback")
    items = [
        review.ReviewItem(
            listing_id=i.listing_id,
            version_id=i.listing_version_id,
            decision=i.decision,
            reason_code=i.reason_code,
            feedback=i.feedback,
            regenerate=i.regenerate,
        )
        for i in body.items
    ]
    stored = await review.accept_review(
        principal, idempotency_key, request.url.path, body.model_dump_json().encode(), items
    )
    return BatchResult.model_validate(stored)


@route(router, OPS["listings_publish"])
async def listings_publish(
    body: PublishRequest,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> BatchAccepted:
    """Publish approved listings (owner or operator): 202 with per-item results. Each item is
    one `listing_publish` job; nothing is sent to the marketplace in the request. An item's own
    `http_status` and `error` say why it was refused (409 for a status, cap or account refusal,
    404 for an unknown or another tenant's listing)."""
    items = [
        publish.PublishItemIn(listing_id=i.listing_id, listing_version_id=i.listing_version_id)
        for i in body.items
    ]
    stored = await publish.accept_publish(
        principal, idempotency_key, request.url.path, body.model_dump_json().encode(), items
    )
    return BatchAccepted.model_validate(stored)


@route(router, OPS["listings_list"])
async def listings_list(
    page: Annotated[TaggedPageParams, Depends()],
    principal: CurrentPrincipal,
    status: Annotated[ListingStatus | None, Query()] = None,
    marketplace: Annotated[Marketplace | None, Query()] = None,
    product_id: Annotated[UUID | None, Query()] = None,
    bucket: Annotated[
        ListingBucketFilter | None, Query(description=BUCKET_FILTER_DESCRIPTION)
    ] = None,
) -> ListingPage:
    """List the brand's listings, filtered by status, marketplace, product or Home bucket.
    `status=validated` or `needs_review` is the review queue, oldest first; any other filter is
    newest first. Each row's `latest_health` is its newest finished health scan (null while
    listing health is off); sort or filter by it on the client."""
    wanted = None if status is None else ListingStatus(status).value
    tag = listing_reads.order_tag(wanted)
    after = None if page.cursor is None else decode_tagged_cursor(page.cursor, tag)
    found = await listing_reads.list_listings(
        principal,
        status=wanted,
        marketplace=None if marketplace is None else Marketplace(marketplace).value,
        product_id=product_id,
        bucket=bucket,
        after=after,
        limit=page.limit,
        health=v2_feature_on("LISTING_HEALTH_ENABLED", principal.tenant_id, get_settings()),
    )
    key = found.next_key
    return ListingPage(
        data=[ListingOut.model_validate(item) for item in found.items],
        page=PageInfo(
            next_cursor=None if key is None else encode_tagged_cursor(found.tag, *key),
            has_more=found.has_more,
            limit=page.limit,
        ),
    )


@route(router, OPS["listings_get"])
async def listings_get(
    listing_id: ListingId, principal: CurrentPrincipal, response: Response
) -> ListingDetail:
    """One listing with its current content and latest validation. `ETag` is the current
    version id: send it as `If-Match` on the content PATCH."""
    health = v2_feature_on("LISTING_HEALTH_ENABLED", principal.tenant_id, get_settings())
    body, etag = await listing_reads.detail(principal, listing_id, health=health)
    if etag is not None:
        response.headers["ETag"] = etag
    return ListingDetail.model_validate(body)


@route(router, OPS["listings_preview"])
async def listings_preview(
    listing_id: ListingId, principal: CurrentPrincipal
) -> MarketplacePreview:
    """What the marketplace adapter would send for the current version, per SKU, with its
    mapping errors. Sends nothing and needs no marketplace account. 409 LISTING_BUSY while the
    listing has no version or is generating; 501 for a marketplace with no adapter yet."""
    # a staged marketplace: the registry raises MarketplaceNotEnabled, the one 501 (MKT-03)
    return await listing_preview.preview_listing(principal, listing_id)


@route(router, OPS["listings_requirements"])
async def listings_requirements(
    listing_id: ListingId, principal: CurrentPrincipal
) -> ListingRequirementsOut:
    """The marketplace's limits and rules for each field of this listing, read from the same
    rules and category template the checks run on: length and count limits, banned words,
    claims that need an attribute, and each attribute's level and allowed values. It gives no
    verdict (the checks decide)."""
    found = await field_requirements.listing_requirements(principal, listing_id)
    return ListingRequirementsOut.model_validate(
        {
            "listing_id": found.listing_id,
            "marketplace": found.marketplace,
            "category": found.category,
            "rules_version": found.rules_version,
            "has_template": found.has_template,
            "fields": [FieldRequirementOut.model_validate(asdict(f)) for f in found.fields],
            "attributes": [
                AttributeRequirementOut.model_validate(asdict(a)) for a in found.attributes
            ],
        }
    )


@route(router, OPS["listings_status"])
async def listings_status(listing_id: ListingId, principal: CurrentPrincipal) -> ListingStatusOut:
    """Status by listing id: a convenience alias; poll `/jobs/{job_id}` for progress."""
    listing, answer = await monitoring_listings.status_with_answer(principal, listing_id)
    return ListingStatusOut(
        listing_id=listing.id,
        status=listing.status,
        status_reason=listing.status_reason,
        marketplace_state=listing.marketplace_state,
        status_changed_at=listing.status_changed_at,
        answer=None if answer is None else ListingAnswerOut(**asdict(answer)),
    )


@route(router, OPS["listings_history"])
async def listings_history(
    listing_id: ListingId, page: Annotated[PageParams, Depends()], principal: CurrentPrincipal
) -> ListingHistoryPage:
    """The listing's audit history (approvals, denials, rejections, edits), newest first."""
    found = await listing_reads.history(principal, listing_id, after=page.after, limit=page.limit)
    key = found.next_key
    return ListingHistoryPage(
        data=[AuditEventOut.model_validate(item) for item in found.items],
        page=PageInfo(
            next_cursor=None if key is None else encode_cursor(*key),
            has_more=found.has_more,
            limit=page.limit,
        ),
    )


@route(router, OPS["listings_versions"])
async def listings_versions(
    listing_id: ListingId, page: Annotated[PageParams, Depends()], principal: CurrentPrincipal
) -> ListingVersionPage:
    """The listing's versions, newest first: who made, edited and approved each one."""
    found = await listing_reads.versions(principal, listing_id, after=page.after, limit=page.limit)
    key = found.next_key
    return ListingVersionPage(
        data=[ListingVersionOut.model_validate(item) for item in found.items],
        page=PageInfo(
            next_cursor=None if key is None else encode_cursor(*key),
            has_more=found.has_more,
            limit=page.limit,
        ),
    )


@route(router, OPS["listings_content_patch"])
async def listings_content_patch(
    listing_id: ListingId,
    body: ListingContentPatch,
    if_match: IfMatch,
    principal: CurrentPrincipal,
    response: Response,
) -> ListingDetail:
    """A human edit: creates a new version, and the editor can no longer approve it. `If-Match`
    names the version the edit is based on (409 STALE_VERSION when it is not current)."""
    try:
        based_on = UUID(if_match.strip('"'))
    except ValueError:  # the header pattern admits 36 hex-or-dash characters that are no UUID
        raise ApiError(422, ErrorCode.VALIDATION_FAILED, "If-Match is not a version id.") from None
    detail = await listing_edit.edit(
        principal,
        listing_id,
        based_on,
        content=body.content,
        keywords=body.keywords,
        attributes=body.attributes,
        unlock=body.unlock,
    )
    health = v2_feature_on("LISTING_HEALTH_ENABLED", principal.tenant_id, get_settings())
    detail["latest_health"] = await listing_reads.health_of(principal, listing_id, enabled=health)
    etag = listing_reads.etag_of(detail.get("current_version_id"))
    if etag is not None:
        response.headers["ETag"] = etag
    return ListingDetail.model_validate(detail)


@route(router, OPS["listings_regenerate"])
async def listings_regenerate(
    listing_id: ListingId,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
    body: Annotated[RegenerateRequest | None, Body()] = None,
) -> JobAccepted:
    """Regenerate an existing listing, or only some `sections` of it; a reviewer may do this,
    but may not generate fresh. The seller's locked edits are never rewritten."""
    instructions = None if body is None else body.instructions
    sections = () if body is None or body.sections is None else tuple(body.sections)
    try:
        stored = await generation.accept_regenerate(
            principal,
            idempotency_key,
            request.url.path,
            listing_id,
            instructions,
            sections,
            for_answers=body is not None and body.for_answers,
        )
    except BudgetExceededError as exc:
        raise _budget(exc) from None
    except CreditPausedError as exc:
        raise _credit(exc) from None
    return JobAccepted.model_validate(stored)


@route(router, OPS["listings_retry_fields"])
async def listings_retry_fields(
    listing_id: ListingId,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> JobAccepted:
    """Retry only the fields that failed to publish (invariant 10): a new attempt that resends
    the fields whose latest result failed, as a `patch`. 409 when nothing may be retried; 501
    "Flipkart is not enabled" for a Flipkart listing while `FLIPKART_ENABLED=false`."""
    stored = await publish.accept_retry_fields(
        principal, idempotency_key, request.url.path, listing_id
    )
    return JobAccepted.model_validate(stored)


@route(router, OPS["listings_submissions"])
async def listings_submissions(
    listing_id: ListingId, page: Annotated[PageParams, Depends()], principal: CurrentPrincipal
) -> SubmissionPage:
    """The listing's publish attempts, newest first: per attempt the operation, the paths a
    field retry resent, the outcome, the justification of a retry, each SKU's field results and
    the one ErrorReport. Storage keys, digests and raw marketplace bodies are never returned."""
    data, key, more = await submission_reads.page(
        principal, listing_id, after=page.after, limit=page.limit
    )
    return SubmissionPage(
        data=[SubmissionOut.model_validate(item) for item in data],
        page=PageInfo(
            next_cursor=None if key is None else encode_cursor(*key),
            has_more=more,
            limit=page.limit,
        ),
    )


@route(router, OPS["listings_resolution"])
async def listings_resolution(listing_id: ListingId, principal: CurrentPrincipal) -> ResolutionOut:
    """SI11: the resolution timeline (state, cycles used, dry-run verdict, attempts newest first
    with their failures and changes, and the next step). A read: the engine never runs here."""
    from app.services.resolution.read import resolution_for

    return ResolutionOut.model_validate(await resolution_for(principal, listing_id))


@route(router, OPS["listings_issue_history"])
async def listings_issue_history(
    listing_id: ListingId, principal: CurrentPrincipal
) -> IssueHistoryOut:
    """Feedback item 20: every marketplace ERROR of the listing in plain words with who handles
    it (Kuinn, you, the marketplace side or Kuinn's team), and each fix Kuinn made with its before
    and after values, reason and outcome. A read: the engine never runs here."""
    from app.services.resolution.history import history_for

    return IssueHistoryOut.model_validate(await history_for(principal, listing_id))


@route(router, OPS["listings_fixes_apply"])
async def listings_fixes_apply(
    listing_id: ListingId, principal: CurrentPrincipal
) -> FixesAppliedOut:
    """Client item 20: with the brand's "Let Kuinn fix safe listing errors automatically" off,
    each fix Kuinn finds waits as a suggestion. This applies them for one listing: the suggested
    repairs go live and the re-check, resend or fix job runs as it would with the setting on.
    409 when the listing is paused, archived or busy, or has no open marketplace error."""
    from app.services.resolution.apply_fixes import apply_fixes

    done = await apply_fixes(principal, listing_id)
    return FixesAppliedOut(released=done.released, job_id=done.job_id)


@route(router, OPS["listings_refresh_status"])
async def listings_refresh_status(
    listing_id: ListingId,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> JobAccepted:
    """Check the marketplace status now: 202 with the sync job (a live one is returned as is).
    Allowed on a `published` listing, or a `failed/publish_partial` one after a partial accept;
    409 otherwise, 429 for a second request within 5 minutes."""
    stored = await publish.accept_refresh_status(
        principal, idempotency_key, request.url.path, listing_id
    )
    return JobAccepted.model_validate(stored)
