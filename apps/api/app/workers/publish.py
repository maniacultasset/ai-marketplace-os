"""The `listing_publish` job body (S21 T12-T14; DATABASE.md :871-887, :947-949; PLAN §2, D5, D8,
D9, D11; CP1, CP2, CP12; invariants 1, 6, 8, 9, 10).

The only caller of a mutating marketplace adapter (invariant 1), after the API pre-check, the
0004 publish gate and `ls_guard`. No transaction is open during storage or marketplace I/O, and the
listing is locked only in the short write-ahead transaction.

1. **Read** (one short transaction, no lock): the listing (must be `publishing`), its approved =
   current version, the approve decision's `facts_digest`, the open submission, the adapter input
   (`preview_source`), the images, the account and, for a field retry, the retry payload.
   With the publish kill switch off (`AMAZON_PUBLISH_ENABLED=false`, `core.flags`) the job ends
   here, `failed NOT_IMPLEMENTED` "Publishing to Amazon is paused", with an audit row
   `listing.publish_paused`: no pin read, adapter, write-ahead row (so no attempt counts) or call.
2. **Resolve an open row first** (CP1): a `pending` row of this job or of an ended one is
   resolved by reading the marketplace before anything is resent (D8): a `create` whose every SKU
   is found and is Kuinn's (see **One SKU**) is `accepted`; one with a SKU found that is not stays
   `pending` and nothing is sent; otherwise this job's own row is resent on the same row and key
   (uncounted), and an ended job's row becomes `error SUBMISSION_NOT_APPLIED` and the next attempt
   follows (its 3rd unresolved attempt sends nothing: `blocked/publish_attempts_exhausted`).
   An older version's row is never resent: found and Kuinn's → `accepted` (attempt 1 supersedes
   it), else `error SUBMISSION_NOT_APPLIED`; this version's attempt 1 follows. Once any version
   reached the marketplace, the next send is an `update`, never a `create`.
   A job with `trigger = "read"` (Kuinn's own look, minutes after a send with no answer) does only
   the first half of this step and ends (`_settle_sent`): it never reaches the steps below.
3. **Pins, outside any transaction** (D9, C:48): the product's facts digest must equal the approve
   row's, and each sent image must be `passed`, carry a `content_hash` (NULL = never checked:
   refused) and re-hash to it (read capped at 10 MiB). A mismatch sends nothing, revalidates the
   listing (approval voided, CP10) and fails the job.
4. **Write-ahead** (Tx A, under the listing lock): re-check the status and the pins, supersede an
   older version's open `accepted` row (attempt 1), INSERT the `pending` row (snapshot written
   first under a pre-minted id, deleted again if Tx A refuses), upsert the items, set the account.
   COMMIT before any marketplace call.
5. **Send**: stamp `sent_at` only while this run owns the job and the row is open (`_mark_sent`;
   the write-ahead asks for the job too: a run whose lease was reaped sends nothing), use the
   adapter (opened before step 4, so a switched-off marketplace, S22 T21, fails the job with its 501 report before any row is written), hand it
   the images' stable public URLs (SI1, ADR-0026: made after the pins and before the write-ahead
   by `ensure_public`; with images and no public hosting configured the job fails closed with
   `INTERNAL_ERROR`, never a signed URL), `create`/`update`/`patch` with the submission key and
   attempt, buffer the raw bodies, store them once.

**One SKU** (`publish_rules.sku_rule`): just before the write-ahead, and again before a row that is
taken up again is sent, each SKU of the send that the marketplace never accepted from Kuinn is read
once (`_require_skus`; an adopted listing's SKU always, and nothing is sent when it is gone).
Found: the seller already has it, so nothing is sent and no attempt counts. Not found: it is sent,
and the snapshot notes it (`not_there`); only the retry of a whole item the marketplace never took
is not sent where an update cannot make it (`makes_missing`). No usable answer: the job is retried with no row. With no
answer to a `create`, a SKU found later is Kuinn's only when that note names it; a send from before
the note has none, so its item is never claimed and never sent again.

**Adopted listings** (v2-5 W2-A; PLAN D6, CD5, CD14; approval A4): a listing whose root version
came from a marketplace import (Kuinn did not create it) is read as such in step 1, with no switch
read. Every attempt is then a `patch` of its one standalone SKU carrying only
`adopted_patch_paths(published, approved)`, the text that changed (a field retry: the failed paths
inside that diff). Never `create` or `update`, never images, price or seller facts. An empty diff,
an adopted listing with no published version or a family fails the job before any adapter call
(`DUPLICATE_SUBMISSION_BLOCKED` / `INVALID_STATUS_TRANSITION`), and so does text the approved
version removes (`VALIDATION_FAILED`: a PATCH only replaces, it cannot remove). Its images and MRP
are never read or checked. Review gap D: the Rules run the approve passed (the approved
version's newest `rules_engine` run with the approval's facts digest) is judged again by this
publish's own diff (`adopted_passed`), as the published pointer may have moved since the approve:
an error it now carries fails the job `VALIDATION_FAILED` at that field, and no such run
`STALE_VERSION`, before any adapter call; either way the listing goes back to `needs_review`
with its approval voided. A Kuinn listing plans as before.

**A send again** (V2 week 2 T66): an approved version that `sent_resend` made carries the chosen
fields in its `changed_paths`. Every attempt is a `patch` of these fields on their own items, for a
Kuinn listing and an adopted one, and `_require_resend` compares the record of the send with them
before the write-ahead. It never carries a price.

6. **Route** (`publish_ledger`): every ledger write happens in the wrapper's terminal transaction
   (`persist`), fenced on this job's `pending` row; a definitive RATE_LIMITED first writes the
   `error` row in its own transaction and raises `RetryableJobError`; an ambiguous or connect
   failure leaves the row `pending` for the next run.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.publish import ListingResult

from app.adapters.base import (
    PRICE_PATHS,
    AdapterError,
    AdapterListing,
    AdapterRepair,
    AuthExpired,
    ListingNotFound,
    MarketplaceAdapter,
    MarketplaceAmbiguous,
    MarketplaceDisabled,
    MarketplaceUnavailable,
    PermissionDenied,
    ProductTypeSchema,
    RateLimited,
    RawResponseSink,
    fact_paths,
    submitted_fields,
    whole_item,
)
from app.adapters.registry import family_has_parent, repairer, sent_record, unsent_identifiers
from app.adapters.storage import (
    StorageNotFound,
    StorageObjectTooLarge,
    get_storage,
    images_bucket,
    submissions_bucket,
)
from app.core.config import get_settings
from app.core.errors import ConflictError, DomainError
from app.core.flags import PAUSED_REASON, publish_enabled, publishing_paused_report
from app.core.logging import get_logger
from app.core.resolved_facts import listing_facts_digest
from app.repositories.listings import JobActor, PreviewSource, SourceVersion
from app.repositories.submissions import NewItem, NewSubmission
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services import public_images
from app.services.adapter_input import FamilyFacts, build_adapter_listing, canonical_listing
from app.services.adopted_checks import adopted_passed
from app.services.listing_health.adopt import is_adopted
from app.services.product_type_schema import current_schemas
from app.services.publish import missing_mrp
from app.services.publish_ledger import Decision, ErrorKind, route_error, route_result
from app.services.publish_outcome import AttemptCtx, apply_decision, refusal_report, revalidate
from app.services.publish_rules import (
    ADOPTED_REMOVAL_MESSAGE,
    PreviousAttempt,
    adopted_patch_paths,
    adopted_removed_paths,
    blocks_adopted,
    choose_justification,
    choose_operation,
    resend_only,
    resends_failed_only,
    sku_rule,
    submission_key,
)
from app.services.repair_input import adapter_repairs
from app.services.submission_store import (
    BufferedSink,
    read_not_there,
    read_sent,
    snapshot_bytes,
    write_raw,
    write_snapshot,
)
from app.workers.errors import JobFailed, RetryableJobError
from app.workers.payloads import PublishJobPayload
from app.workers.registry import JobContext, Outcome

log = get_logger(__name__)

IMAGE_MAX_BYTES: Final = 10 * 1024 * 1024
MAX_SUBMISSIONS: Final = 3
# outcomes after which (part of) the listing is on the marketplace
APPLIED_OUTCOMES: Final = ("partially_accepted", "accepted", "live", "superseded")
TERMINAL_JOB: Final = frozenset({"succeeded", "partial", "failed", "cancelled", "dead_letter"})

AdapterFactory = Callable[[uuid.UUID, uuid.UUID, RawResponseSink], Awaitable[MarketplaceAdapter]]


async def _open_adapter(
    tenant_id: uuid.UUID, account_id: uuid.UUID, sink: RawResponseSink
) -> MarketplaceAdapter:
    from app.workers.adapters import open_adapter

    return await open_adapter(tenant_id, account_id, sink=sink)


_factory: AdapterFactory = _open_adapter


def set_adapter_factory(factory: AdapterFactory | None) -> None:
    """Tests install an in-process adapter (the FakeAdapter, or the AmazonAdapter on the in-process
    fake SP-API); None restores `open_adapter`. Never called by app code."""
    global _factory
    _factory = factory or _open_adapter


@dataclass(frozen=True, slots=True)
class ImageCheck:
    id: uuid.UUID
    index: int
    storage_key: str | None
    content_hash: str | None
    compliance_status: str | None
    # SI1 T19: the clean copy and the public copy (ADR-0026)
    clean_content_hash: str | None = None
    clean_mime_type: str | None = None
    public_id: str | None = None
    public_written_at: Any | None = None


@dataclass
class Prepared:
    """What the read transaction found (step 1)."""

    listing: Any
    version_id: uuid.UUID
    created_by: uuid.UUID
    account_id: uuid.UUID
    source: PreviewSource
    approve_digest: bytes | None
    facts: bytes | None
    images: list[ImageCheck] = field(default_factory=list)
    open_row: Any | None = None
    open_row_job_ended: bool = False
    prev: Any | None = None
    count: int = 0
    retry_paths: dict[str, tuple[str, ...]] = field(default_factory=dict)
    justification: str | None = None
    applied_before: bool = False
    listing_applied: bool = False
    # DW2: the current Amazon definition, read at job time (None: no check, AC10). SI2 D3: the
    # LISTING one for sellable items, the PRODUCT_ONLY one for a family's parent
    ptd: ProductTypeSchema | None = None
    ptd_parent: ProductTypeSchema | None = None
    # SI2 T14/T15: the style's and each child's resolved facts (the pins and the adapter input)
    family_facts: FamilyFacts | None = None
    # SI11 T10: the listing's live adapter-side repairs (the adapter applies the unchanged ones)
    repairs: tuple[AdapterRepair, ...] = ()
    # SI11 T13: an automatic resend (`trigger = resolution`) and the repairs its payload applies
    # (seller SKU, field path, from digest, to digest)
    trigger: str = "user"
    trail: tuple[tuple[str, str, str, str], ...] = ()
    # v2-5 W2-A: an import-rooted listing (Kuinn did not create it), its one SKU and the only
    # paths it may be sent: the published -> approved text diff (`adopted_patch_paths`)
    adopted: bool = False
    adopted_sku: str | None = None
    adopted_paths: tuple[str, ...] = ()
    # the text the approved version removes (`adopted_removed_paths`): refused, never sent
    adopted_removed: tuple[str, ...] = ()
    # V2 week 2 T66: the only fields a send again of the last version may carry, by seller SKU
    # (`publish_rules.resend_only` of the approved version); empty for any other version
    resend: dict[str, tuple[str, ...]] = field(default_factory=dict)

    @property
    def only(self) -> dict[str, tuple[str, ...]] | None:
        """The only paths this job may send, by seller SKU; None: the whole listing."""
        if self.resend:
            return self.resend
        if self.adopted:
            return {self.adopted_sku or self.source.product.sku: self.adopted_paths}
        return None


def _fail(
    code: ErrorCode, message: str, *, field_path: str = "listing", persist: Any = None
) -> JobFailed:
    return JobFailed(refusal_report(code, field_path, message), persist=persist)


# ---- step 1: read ----


async def _read(ctx: JobContext, payload: PublishJobPayload) -> Prepared:
    async with tenant_uow(ctx.tenant_id) as uow:
        job = await uow.job_runs.get_by_id(ctx.job_run_id)
        if job is None or job.created_by is None:
            raise _fail(ErrorCode.INTERNAL_ERROR, "the publish job has no requesting member")
        listing = await uow.listings.get(payload.listing_id)
        if listing is None or listing.status != "publishing":
            raise _fail(ErrorCode.INVALID_STATUS_TRANSITION, "the listing is not publishing")
        version = listing.approved_version_id
        if version is None or version != listing.current_version_id:
            raise _fail(ErrorCode.STALE_VERSION, "the approved version is not current")
        if version != payload.listing_version_id:
            raise _fail(ErrorCode.STALE_VERSION, "the job names another version")
        account = await uow.marketplace_accounts.active_for_publish(
            listing.marketplace, listing.marketplace_account_id
        )
        if account is None:
            raise _fail(ErrorCode.AUTH_EXPIRED, "the marketplace account is not active")
        source = await uow.listings.preview_source(listing.id)
        if source is None or source.version is None:
            raise _fail(ErrorCode.INVALID_STATUS_TRANSITION, "the listing has no version")
        family = await uow.product_facts.resolve_family(listing.product_id)
        # v2-5 W2-A: read once, no switch (CD14). An adopted listing sends neither price nor
        # images (T26), so neither its MRP nor its images are read, checked or hosted here
        adopted = await is_adopted(uow, listing.id)
        # SI1 D8: a unit without MRP is never sent (the request checked it; facts can change)
        missing = None if adopted else await missing_mrp(uow, listing.product_id)
        if missing is not None:
            raise _fail(ErrorCode.CRITICAL_FACT_MISSING, missing.message, field_path=missing.field)
        prep = Prepared(
            listing=listing,
            version_id=version,
            created_by=job.created_by,
            account_id=account,
            source=source,
            approve_digest=await uow.review_decisions.approve_digest(version),
            # SI2 D9: a family's pin covers every child's facts (price included)
            facts=None if family is None else listing_facts_digest(*family),
            family_facts=family,
        )
        approved = await uow.listing_versions.get(listing.id, version)
        prep.resend = resend_only(getattr(approved, "changed_paths", None))
        pinned = source.template
        prep.ptd, prep.ptd_parent = await current_schemas(
            uow,
            marketplace=listing.marketplace,
            product_type=None if pinned is None else pinned.product_type,
            with_parent=source.product.variation_theme is not None,
        )
        canonical = canonical_listing(source)
        for index, ref in enumerate(() if adopted else canonical.images):
            row = await uow.images.get_live(ref.image_id)
            prep.images.append(
                ImageCheck(
                    ref.image_id,
                    index,
                    None if row is None else row.storage_key,
                    None if row is None else row.content_hash,
                    None if row is None else row.compliance_status,
                    None if row is None else row.clean_content_hash,
                    None if row is None else row.clean_mime_type,
                    None if row is None else row.public_id,
                    None if row is None else row.public_written_at,
                )
            )
        open_row = await uow.submissions.open_for_listing(listing.id)
        if open_row is not None and open_row.outcome == "pending":
            owner = await uow.job_runs.get_by_id(open_row.job_id)
            prep.open_row = open_row
            prep.open_row_job_ended = owner is None or owner.status in TERMINAL_JOB
            if open_row.job_id != ctx.job_run_id and not prep.open_row_job_ended:
                raise _fail(ErrorCode.SUBMISSION_IN_FLIGHT, "another job's submission is open")
        skus = {row.id: row.seller_sku for row in await uow.listing_items.for_listing(listing.id)}
        prep.repairs = adapter_repairs(await uow.listing_repairs.live_for_listing(listing.id), skus)
        prep.count = await uow.submissions.count_for_version(listing.id, version)
        prep.prev = await uow.submissions.last_for_version(listing.id, version)
        prep.retry_paths = await uow.field_results.retry_payload(listing.id, version)
        prep.applied_before = await uow.submissions.has_outcome(
            listing.id, version, ("partially_accepted",)
        )
        # any version's attempt that reached the marketplace: the next send is never a create
        prep.listing_applied = await uow.submissions.listing_has_outcome(
            listing.id, APPLIED_OUTCOMES
        )
        if prep.prev is not None and prep.prev.outcome != "pending":
            prep.justification = await _justify(uow, listing, prep.prev)
        if adopted:
            await _read_adopted(uow, prep, canonical)
            await _recheck_adopted(ctx, uow, prep)
    return prep


async def _read_adopted(uow: TenantUnitOfWork, prep: Prepared, approved: Any) -> None:
    """v2-5 W2-A: mark `prep` adopted with its SKU and its published -> approved diff. A family,
    a marketplace SKU that is not the product's SKU, or no readable published version fails the
    job here: nothing is planned or sent."""
    listing, source = prep.listing, prep.source
    if source.product.variation_theme is not None:
        raise _fail(
            ErrorCode.INVALID_STATUS_TRANSITION,
            "An adopted listing is a single item, not a family.",
        )
    marketplace_sku = listing.marketplace_sku
    if marketplace_sku is not None and marketplace_sku != source.product.sku:
        # the PATCH names the product's SKU: never another marketplace item (T0 fact 10)
        raise _fail(
            ErrorCode.INVALID_STATUS_TRANSITION,
            "The adopted listing's marketplace SKU is not its product's SKU.",
        )
    published_id = listing.published_version_id
    row = None if published_id is None else await uow.listing_versions.get(listing.id, published_id)
    if row is None:
        raise _fail(
            ErrorCode.INVALID_STATUS_TRANSITION, "The adopted listing has no published version."
        )
    published = canonical_listing(
        dataclasses.replace(
            source,
            version=SourceVersion(
                row.id, row.version, dict(row.content_json or {}), row.category_template_id
            ),
        )
    )
    prep.adopted = True
    prep.adopted_sku = source.product.sku
    # T66: a send again has the published text, so its difference is the chosen fields
    prep.adopted_paths = (
        prep.resend.get(source.product.sku, ())
        if prep.resend
        else adopted_patch_paths(published, approved)
    )
    prep.adopted_removed = adopted_removed_paths(published, approved)


def _void_persist(ctx: JobContext, listing_id: uuid.UUID) -> Any:
    """Review gap D: the listing leaves `publishing` for `needs_review` with its approval voided
    (event `revalidate`), so a person looks again; nothing was sent. Not `revalidate`, whose
    whole-report re-check would block an adopted listing on the facts it never sends."""

    async def persist(uow: TenantUnitOfWork) -> None:
        listing = await uow.listings.get_for_update(listing_id)
        if listing is None or listing.status != "publishing":
            return
        await uow.listings.move(
            listing,
            to="needs_review",
            event="revalidate",
            reason=None,
            actor=JobActor(ctx.job_run_id),
            clear_approval=True,
        )

    return persist


async def _recheck_adopted(ctx: JobContext, uow: TenantUnitOfWork, prep: Prepared) -> None:
    """Review gap D (module docstring): the approve's Rules run judged by this publish's diff.
    No approval digest is left to `_check_pins`, which refuses it."""
    if prep.approve_digest is None:
        return
    persist = _void_persist(ctx, prep.listing.id)
    runs = [
        run
        for run in await uow.validation_runs.for_version(prep.version_id)
        if run.source == ErrorSource.RULES_ENGINE.value and run.facts_digest == prep.approve_digest
    ]
    if not runs:
        raise _fail(
            ErrorCode.STALE_VERSION, "The approved version has no checked run.", persist=persist
        )
    run = runs[-1]
    if adopted_passed(run, frozenset(prep.adopted_paths)):
        return
    field = "listing"
    try:
        blocking = ErrorReport.model_validate(run.error_report_json or {}).blocking
    except ValueError:
        blocking = []
    sent = [
        item.field for item in blocking if blocks_adopted(item.field, frozenset(prep.adopted_paths))
    ]
    if sent:
        field = sent[0]
    raise _fail(
        ErrorCode.VALIDATION_FAILED, ADOPTED_RECHECK_MESSAGE, field_path=field, persist=persist
    )


async def _justify(uow: TenantUnitOfWork, listing: Any, prev: Any) -> str | None:
    applied = False
    if prev.resolved_at is not None:
        tasks = await uow.listing_issues.task_ids_for_job(prev.job_id)
        applied = await uow.human_tasks.any_applied_after(tasks, prev.resolved_at)
    moved = (
        listing.marketplace_state_changed_at is not None
        and prev.resolved_at is not None
        and listing.marketplace_state_changed_at > prev.resolved_at
    )
    return choose_justification(
        PreviousAttempt(prev.outcome, prev.error_report_json, prev.resolved_at),
        applied_task_after=applied,
        marketplace_changed_after=moved,
    )


# ---- step 3: pins ----


def _revalidate_persist(ctx: JobContext, listing_id: uuid.UUID) -> Any:
    async def persist(uow: TenantUnitOfWork) -> None:
        await revalidate(uow, ctx.job_run_id, listing_id)

    return persist


async def _check_pins(ctx: JobContext, prep: Prepared) -> None:
    persist = _revalidate_persist(ctx, prep.listing.id)
    if prep.facts is None or prep.approve_digest is None or prep.facts != prep.approve_digest:
        raise _fail(
            ErrorCode.FACTS_CHANGED_SINCE_APPROVAL,
            "The product's facts changed after the approval; review the listing again.",
            persist=persist,
        )
    storage = get_storage() if prep.images else None
    for image in prep.images:
        where = f"images[{image.index}]"
        refused = _fail(
            ErrorCode.IMAGE_NON_COMPLIANT,
            "The image is not the checked, compliant image that was approved.",
            field_path=where,
            persist=persist,
        )
        if (
            image.storage_key is None
            or image.content_hash is None
            or image.compliance_status != "passed"
        ):
            raise refused
        if storage is None:  # unreachable: set whenever there are images
            raise refused
        try:
            data = await storage.get(images_bucket(), image.storage_key, max_bytes=IMAGE_MAX_BYTES)
        except (StorageNotFound, StorageObjectTooLarge):
            raise refused from None
        if hashlib.sha256(data).hexdigest() != image.content_hash:
            raise refused


# ---- step 4: write-ahead ----


@dataclass(frozen=True, slots=True)
class Attempt:
    submission_id: uuid.UUID
    attempt: int
    operation: str
    key: str
    per_sku: dict[str, tuple[str, ...]] | None
    justification: str | None
    previous_id: uuid.UUID | None


def _items(source: PreviewSource) -> list[NewItem]:
    """The ledger's items: what the adapter sends. A family on a marketplace with no parent row
    (Flipkart, S22 C9) has its children only (DATABASE.md:754-755)."""
    product = source.product
    if product.variation_theme is None:
        return [NewItem(product.id, "standalone", product.sku)]
    children = [NewItem(c.id, "child", c.sku) for c in source.children]
    if not family_has_parent(source.marketplace):
        return children
    return [NewItem(product.id, "parent", product.sku), *children]


def _listing_sku(prep: Prepared) -> bool:
    """Whether the listing itself has a marketplace SKU: not a parentless family (S22 C9), whose
    style SKU names no marketplace row (each child has its own SKU and external id)."""
    return prep.source.product.variation_theme is None or family_has_parent(
        prep.listing.marketplace
    )


def _image_tags(prep: Prepared) -> dict[uuid.UUID, str]:
    return {i.id: f"image:{i.id}@{i.content_hash}" for i in prep.images}


async def _hold(ctx: JobContext, uow: TenantUnitOfWork) -> None:
    """This run still owns the job: its row, locked before the listing as the wrapper does. A run
    whose lease was reaped stops here, and the newer run of the job sends."""
    if await uow.job_runs.lock_running(ctx.job_run_id, ctx.attempt) is None:
        raise _taken_over(ctx)


def _taken_over(ctx: JobContext) -> RetryableJobError:
    # the wrapper drops the retry of a run that no longer owns the job
    log.warning("publish.taken_over", job_run_id=str(ctx.job_run_id), attempt=ctx.attempt)
    return RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE)


async def _write_ahead(ctx: JobContext, prep: Prepared, plan: Attempt, snapshot: bytes) -> None:
    storage = get_storage()
    key, digest = await write_snapshot(storage, ctx.tenant_id, plan.submission_id, snapshot)
    system = prep.trigger == "resolution" and plan.attempt > 1
    try:
        async with tenant_uow(ctx.tenant_id, user_id=prep.created_by) as uow:
            await _hold(ctx, uow)
            listing = await uow.listings.get_for_update(prep.listing.id)
            if listing is None or listing.status != "publishing":
                raise _fail(ErrorCode.INVALID_STATUS_TRANSITION, "the listing is not publishing")
            if (
                listing.approved_version_id != prep.version_id
                or listing.current_version_id != prep.version_id
            ):
                raise _fail(ErrorCode.STALE_VERSION, "the approved version changed")
            if await uow.review_decisions.approve_digest(prep.version_id) != prep.approve_digest:
                raise _fail(ErrorCode.FACTS_CHANGED_SINCE_APPROVAL, "the approval changed")
            for image in prep.images:
                row = await uow.images.get_live(image.id)
                if row is None or row.content_hash != image.content_hash:
                    raise _fail(
                        ErrorCode.IMAGE_NON_COMPLIANT,
                        "The image changed after the check.",
                        field_path=f"images[{image.index}]",
                        persist=_revalidate_persist(ctx, prep.listing.id),
                    )
            if plan.attempt == 1:
                await uow.submissions.supersede_open_accepted(listing.id, prep.version_id)
            await uow.submissions.insert_pending(
                NewSubmission(
                    id=plan.submission_id,
                    listing_id=listing.id,
                    listing_version_id=prep.version_id,
                    marketplace=listing.marketplace,
                    marketplace_account_id=prep.account_id,
                    job_id=ctx.job_run_id,
                    attempt=plan.attempt,
                    operation=plan.operation,
                    payload_sha256=digest,
                    payload_storage_key=key,
                    facts_digest=prep.approve_digest or b"",
                    idempotency_key=plan.key,
                    requested_by_user_id=(
                        prep.prev.requested_by_user_id
                        if system and prep.prev is not None
                        else prep.created_by
                    ),
                    actor_type="system" if system else "user",
                    corrections=(
                        [
                            {
                                "field": path,
                                "seller_sku": sku,
                                "from_digest": before,
                                "to_digest": after,
                                "source": "adapter_remap",
                            }
                            for sku, path, before, after in prep.trail
                        ]
                        if system
                        else None
                    ),
                    field_paths=(
                        None
                        if plan.per_sku is None
                        else sorted({p for paths in plan.per_sku.values() for p in paths})
                    ),
                    retry_justification=plan.justification,
                    previous_submission_id=plan.previous_id,
                )
            )
            await uow.listing_items.upsert_for_submission(
                listing.id, listing.marketplace, _items(prep.source)
            )
            if listing.marketplace_account_id is None:
                await uow.listings.set_columns(listing.id, marketplace_account_id=prep.account_id)
    except (JobFailed, RetryableJobError, DomainError) as exc:
        try:
            await storage.delete(submissions_bucket(), key)
        except Exception as cleanup:  # an orphan under the tenant prefix is tolerated, logged
            log.warning("publish.snapshot_orphan", error_class=type(cleanup).__name__)
        if isinstance(exc, JobFailed | RetryableJobError):
            raise
        raise _db_refusal(exc) from None


_GUARD_MESSAGES: Final[Mapping[ErrorCode, str]] = {
    ErrorCode.SUBMISSION_IN_FLIGHT: "Another submission of this listing is open.",
    ErrorCode.SUBMISSION_ATTEMPTS_EXHAUSTED: "This version was already submitted 3 times.",
    ErrorCode.DUPLICATE_SUBMISSION_BLOCKED: "The retry is not justified.",
    ErrorCode.FACTS_CHANGED_SINCE_APPROVAL: "The facts changed after the approval.",
}


def _db_refusal(exc: DomainError) -> JobFailed:
    code = exc.code if isinstance(exc, ConflictError) else ErrorCode.INTERNAL_ERROR
    if code is ErrorCode.INTERNAL_ERROR:
        code = ErrorCode.INVALID_STATUS_TRANSITION  # a GRD01 refusal of ls_guard or li_guard
    return _fail(code, _GUARD_MESSAGES.get(code, "The submission was refused."))


# ---- step 5: send ----


def _fields_for(item: AdapterListing) -> dict[str, list[str]]:
    paths = submitted_fields(item.listing)
    # SI2: each item also answers for its seller facts (`facts.*`; price on sellable items)
    return {u.seller_sku: sorted({*paths, *fact_paths(u)}) for u in item.units()}


def _adapter_listing(
    prep: Prepared,
    *,
    image_refs: Mapping[uuid.UUID, str],
    idempotency_key: str,
    attempt: int,
) -> AdapterListing:
    """The adapter input for this job (SI2 T15): the family's facts, both stored definitions and
    local `http://` images only under APP_ENV=local."""
    if prep.family_facts is None:  # `_check_pins` refused it first; never sent without facts
        raise _fail(ErrorCode.FACTS_CHANGED_SINCE_APPROVAL, "The product's facts are gone.")
    return build_adapter_listing(
        prep.source,
        facts=prep.family_facts,
        image_refs=image_refs,
        idempotency_key=idempotency_key,
        attempt=attempt,
        product_type_schema=prep.ptd,
        parent_type_schema=prep.ptd_parent,
        allow_http_images=get_settings().app_env == "local",
        repairs=prep.repairs,
    )


async def _image_urls(ctx: JobContext, prep: Prepared) -> dict[uuid.UUID, str]:
    """The stable public URL of every image the adapter will send (`prep.images`: the version's
    images, which hold every approved colour image too). Runs after the pins and before the
    write-ahead, so a storage failure leaves no `pending` row (SI1 T19, CP1)."""
    if not prep.images:
        return {}
    if not public_images.hosting_configured():
        raise _fail(ErrorCode.INTERNAL_ERROR, "image hosting is not configured")
    persist = _revalidate_persist(ctx, prep.listing.id)
    urls: dict[uuid.UUID, str] = {}
    for image in prep.images:
        urls[image.id] = await public_images.ensure_public(
            ctx.tenant_id,
            public_images.PublicImage(
                id=image.id,
                index=image.index,
                storage_key=image.storage_key,
                clean_content_hash=image.clean_content_hash,
                clean_mime_type=image.clean_mime_type,
                public_id=image.public_id,
                public_written_at=image.public_written_at,
            ),
            persist=persist,
        )
    return urls


async def _mark_sent(ctx: JobContext, prep: Prepared, submission_id: uuid.UUID) -> None:
    """The last step before a send: this run owns the job and the row is still open, or it stops."""
    async with tenant_uow(ctx.tenant_id, user_id=prep.created_by) as uow:
        await _hold(ctx, uow)
        if not await uow.submissions.mark_sent(submission_id):
            raise _taken_over(ctx)


def _patched(item: AdapterListing, per_sku: Any) -> Mapping[str, Sequence[str]]:
    """The paths an update sends, by SKU: the planned ones, else every path of the item."""
    return per_sku if per_sku else _fields_for(item)


async def _send(
    adapter: MarketplaceAdapter, item: AdapterListing, operation: str, per_sku: Any
) -> ListingResult:
    if operation == "create":
        return await adapter.create_listing(item)
    return await adapter.update_listing(item, fields=_patched(item, per_sku))


def _sent_record(
    marketplace: str, item: AdapterListing, operation: str, per_sku: Any
) -> dict[str, Any] | None:
    """T60: what this send puts on the marketplace, kept in its private file so the next read can
    be compared with it. It never stops a send: on an error nothing is recorded, and only the
    error's class is logged (the message may hold a seller's value)."""
    try:
        fields = None if operation == "create" else _patched(item, per_sku)
        return sent_record(marketplace, item, operation=operation, fields=fields)
    except Exception as exc:
        log.warning("publish.sent_not_recorded", error_class=type(exc).__name__)
        return None


async def _unsent_barcodes(
    ctx: JobContext, prep: Prepared, item: AdapterListing
) -> dict[str, ErrorItem] | None:
    """The barcodes and exemptions changed since the marketplace accepted their item, by SKU: an
    update never carries them. Judged by the record of the listing's `create` and, where one
    differs, by the newest read since. None when there is no such record or it cannot be read now:
    nothing is claimed, and the send goes on."""
    listing_id = prep.listing.id
    try:
        async with tenant_uow(ctx.tenant_id) as uow:
            sends = (await uow.submissions.sends_of([listing_id])).get(listing_id, [])
            accepted = await uow.submissions.accepted_skus(listing_id)
        answered = [
            s for s in sends if s.operation == "create" and s.outcome not in ("pending", "error")
        ]
        sent = await read_sent(get_storage(), answered[-1].payload_key) if answered else None
        if sent is None:
            return None
        taken = {sku: one for sku, one in sent.items() if sku in accepted}
        found = unsent_identifiers(prep.listing.marketplace, item, taken, {})
        since = answered[-1].responded_at
        if found and since is not None:
            async with tenant_uow(ctx.tenant_id) as uow:
                reads = await uow.listing_snapshots.reads_after(
                    prep.account_id, sorted(found), after=since
                )
            shown = {sku: read.attributes for sku, read in reads.items()}
            found = unsent_identifiers(prep.listing.marketplace, item, taken, shown)
        return found
    except Exception as exc:
        log.warning("publish.barcode_not_compared", error_class=type(exc).__name__)
        return None


SKU_EXISTS_MESSAGE: Final = (
    "The SKU {sku} is already on {name}, so nothing was sent. To list this product from Kuinn, "
    "delete it in Kuinn and add it again with another SKU. Or remove that SKU in your {name} "
    "seller account, then send again."
)
# after any earlier send the product cannot be deleted in Kuinn (`services/product_delete`)
SKU_EXISTS_SENT_MESSAGE: Final = (
    "The SKU {sku} is already on {name}, and Kuinn cannot tell whether it is this product, so "
    "nothing was sent. Change it in your {name} seller account, or ask Kuinn support."
)
SKU_UNSURE_MESSAGE: Final = (
    "{name} did not answer an earlier send, and the SKU {sku} is there now. Kuinn cannot tell "
    "whether it is this product, so nothing more was sent. Check it in your {name} seller account."
)
SKU_GONE_MESSAGE: Final = (
    "The SKU {sku} is no longer on {name}, so nothing was sent. Check it in your {name} seller "
    "account."
)
SKU_NOT_MADE_MESSAGE: Final = (
    "{name} never took the SKU {sku}, and an update cannot add it, so nothing was sent. Ask Kuinn "
    "support."
)


def _sku_stop(prep: Prepared, code: ErrorCode, message: str, sku: str) -> JobFailed:
    log.info("publish.sku_stopped", listing_id=str(prep.listing.id), code=code.value)
    return _fail(code, message.format(sku=sku, name=prep.listing.marketplace.capitalize()))


async def _shown(
    adapter: MarketplaceAdapter, item: AdapterListing, skus: Sequence[str]
) -> dict[str, bool]:
    """Whether the marketplace has each SKU now, one read each. A read with no usable answer
    raises its `AdapterError`: it is never taken for a yes or a no."""
    shown: dict[str, bool] = {}
    for sku in skus:
        try:
            await adapter.get_listing(sku, listing_id=item.listing_id)
        except ListingNotFound:
            shown[sku] = False
        else:
            shown[sku] = True
    return shown


async def _accepted_skus(ctx: JobContext, prep: Prepared) -> frozenset[str]:
    async with tenant_uow(ctx.tenant_id) as uow:
        return await uow.submissions.accepted_skus(prep.listing.id)


async def _unanswered(ctx: JobContext, prep: Prepared) -> tuple[bool, frozenset[str]]:
    """(a `create` of the listing went out with no answer, the SKUs noted as not there before it)."""
    async with tenant_uow(ctx.tenant_id) as uow:
        keys = await uow.submissions.unanswered_creates(prep.listing.id)
    storage = get_storage()
    noted = [await read_not_there(storage, key) for key in keys]
    return bool(keys), frozenset().union(*noted)


async def _exists_message(ctx: JobContext, prep: Prepared) -> str:
    async with tenant_uow(ctx.tenant_id) as uow:
        sent_before = await uow.submissions.latest(prep.listing.id) is not None
    return SKU_EXISTS_SENT_MESSAGE if sent_before else SKU_EXISTS_MESSAGE


async def _require_skus(
    ctx: JobContext,
    prep: Prepared,
    adapter: MarketplaceAdapter,
    item: AdapterListing,
    per_sku: Mapping[str, Sequence[str]] | None,
) -> tuple[str, ...]:
    """The rule of each SKU this send touches, after one read (module docstring, **One SKU**):
    returns the SKUs that are not there, or fails the job before anything is sent."""
    skus = [u.seller_sku for u in item.units() if not per_sku or u.seller_sku in per_sku]
    if not prep.adopted:
        accepted = await _accepted_skus(ctx, prep)
        skus = [sku for sku in skus if sku not in accepted]
    shown = await _shown(adapter, item, skus)
    unanswered, noted = False, frozenset[str]()
    if any(shown.values()) and not prep.adopted:
        unanswered, noted = await _unanswered(ctx, prep)
    for sku, there in shown.items():
        step = sku_rule(accepted=sku in noted, shown=there, adopted=prep.adopted)
        if step == "stop_exists":
            message = SKU_UNSURE_MESSAGE if unanswered else await _exists_message(ctx, prep)
            raise _sku_stop(prep, ErrorCode.SKU_CONFLICT, message, sku)
        if step == "stop_gone":
            raise _sku_stop(prep, ErrorCode.SUBMISSION_NOT_APPLIED, SKU_GONE_MESSAGE, sku)
        again = whole_item(sku, (per_sku or {}).get(sku, ()))
        if again and not there and not adapter.makes_missing:
            raise _sku_stop(prep, ErrorCode.SUBMISSION_NOT_APPLIED, SKU_NOT_MADE_MESSAGE, sku)
    return tuple(sku for sku, there in shown.items() if not there)


def _read_later(ctx: JobContext, exc: AdapterError) -> RetryableJobError:
    """A read before a send had no usable answer: nothing is sent or counted, the job is retried."""
    kind = _kind_of(exc)
    log.info("publish.read_failed", job_run_id=str(ctx.job_run_id), kind=kind)
    return RetryableJobError(
        ErrorCode.RATE_LIMITED if kind == "rate_limited" else ErrorCode.MARKETPLACE_UNAVAILABLE
    )


async def _read_sent_skus(
    ctx: JobContext, prep: Prepared, adapter: MarketplaceAdapter, item: AdapterListing
) -> tuple[bool, str | None]:
    """D8, a `create` that went out with no answer: (the marketplace has every SKU of it, the first
    SKU found that is not Kuinn's)."""
    try:
        shown = await _shown(adapter, item, [u.seller_sku for u in item.units()])
    except AdapterError as exc:
        raise _read_later(ctx, exc) from None
    found = [sku for sku, there in shown.items() if there]
    if not found:
        return False, None
    _, noted = await _unanswered(ctx, prep)
    return len(found) == len(shown), next((sku for sku in found if sku not in noted), None)


async def _aclose(adapter: MarketplaceAdapter) -> None:
    close = getattr(adapter, "aclose", None)
    if close is not None:
        await close()


# ---- the body ----


EMPTY_DIFF_MESSAGE: Final = "The approved version changes nothing on the marketplace."
ADOPTED_RECHECK_MESSAGE: Final = (
    "The text this publish would send fails a check the approval did not cover; review the "
    "listing again."
)


def _only_recorded(
    prep: Prepared,
    only: Mapping[str, Sequence[str]],
    narrow: Mapping[str, Sequence[str]] | None,
) -> dict[str, tuple[str, ...]]:
    """v2-5 W2-A, T66: the paths a row that may send `only` answers for when it is only resolved,
    never sent: these paths (inside the failed ones, if any), never the whole item's image and
    fact paths. A refusal that named no field (`whole_item`) is about all of them, never more.
    Does not refuse, unlike `_only_per_sku`."""
    if not narrow:
        return {sku: tuple(sorted(paths)) for sku, paths in only.items()}
    # an adopted listing has one item, whatever name the failed paths are kept under
    if prep.adopted:
        every = {p for ps in narrow.values() for p in ps}
        whole = any(whole_item(sku, ps) for sku, ps in narrow.items())
        return {
            sku: tuple(sorted(p for p in ps if whole or p in every)) for sku, ps in only.items()
        }
    out: dict[str, tuple[str, ...]] = {}
    for sku, paths in only.items():
        failed = narrow.get(sku, ())
        whole = whole_item(sku, failed)
        out[sku] = tuple(sorted(p for p in paths if whole or p in failed))
    return out


def _only_per_sku(
    prep: Prepared,
    only: Mapping[str, Sequence[str]],
    narrow: Mapping[str, Sequence[str]] | None,
) -> dict[str, tuple[str, ...]]:
    """v2-5 W2-A, T66: the paths of a listing that may send `only`: these, or (a retry) the failed
    ones among them. Empty -> the job fails before any adapter call (CD5). A removal
    (`adopted_removed`) fails it first: a PATCH cannot remove text (review finding 2)."""
    if prep.adopted_removed:
        raise _fail(
            ErrorCode.VALIDATION_FAILED,
            ADOPTED_REMOVAL_MESSAGE,
            field_path=prep.adopted_removed[0],
        )
    per_sku = {sku: paths for sku, paths in _only_recorded(prep, only, narrow).items() if paths}
    if not per_sku:
        raise _fail(ErrorCode.DUPLICATE_SUBMISSION_BLOCKED, EMPTY_DIFF_MESSAGE)
    return per_sku


RESEND_MESSAGE: Final = (
    "Kuinn can no longer send only the fields that were chosen, so nothing was sent. Edit the "
    "listing, then approve and publish it."
)


def _require_resend(
    prep: Prepared,
    per_sku: Mapping[str, Sequence[str]] | None,
    record: Mapping[str, Any] | None,
) -> None:
    """T66, before the write-ahead: what a send again puts on the marketplace is exactly the
    chosen fields of the chosen items, and no price."""
    if not prep.resend:
        return
    items = (record or {}).get("items") or {}
    carried = {
        sku: {path for feeds in (one.get("paths") or {}).values() for path in feeds}
        for sku, one in items.items()
    }
    wanted = {sku: set(paths) for sku, paths in (per_sku or {}).items()}
    if (
        not wanted
        or carried.keys() != wanted.keys()
        or any(not paths <= carried[sku] for sku, paths in wanted.items())
        or any(paths.intersection(PRICE_PATHS) for paths in carried.values())
    ):
        raise _fail(ErrorCode.INVALID_STATUS_TRANSITION, RESEND_MESSAGE)


def _plan_new(ctx: JobContext, prep: Prepared, payload: PublishJobPayload) -> Attempt:
    attempt = prep.count + 1
    if attempt > MAX_SUBMISSIONS:
        raise _fail(ErrorCode.SUBMISSION_ATTEMPTS_EXHAUSTED, "This version was submitted 3 times.")
    justification: str | None = None
    previous: uuid.UUID | None = None
    if attempt > 1 and prep.trigger == "resolution":
        # SI11 T13 (T41): the adapter changed the payload; nothing else justifies a system resend
        if prep.prev is None or not prep.trail:
            raise _fail(ErrorCode.DUPLICATE_SUBMISSION_BLOCKED, "The resend changes nothing.")
        justification, previous = "changed_input", prep.prev.id
    elif attempt > 1:
        if prep.prev is None or prep.justification is None:
            raise _fail(ErrorCode.DUPLICATE_SUBMISSION_BLOCKED, "The retry is not justified.")
        justification, previous = prep.justification, prep.prev.id
    # a field retry, the next attempt after an unapplied patch, and any attempt (`resume`, or
    # `publish` after `publish_failed`) once this version is partly applied resend only the
    # failed fields (`resends_failed_only`); with nothing failed left it is a full update
    failed_only = resends_failed_only(
        payload.mode,
        None if prep.prev is None else prep.prev.operation,
        None if prep.prev is None else prep.prev.outcome,
        partly_applied=prep.applied_before,
    )
    per_sku = dict(prep.retry_paths) if failed_only and prep.retry_paths else None
    if prep.trigger == "resolution" and payload.mode == "retry_fields" and prep.trail:
        # CP-D12: the failed paths plus the repaired ones, per SKU
        merged: dict[str, set[str]] = {sku: set(paths) for sku, paths in (per_sku or {}).items()}
        for sku, path, _before, _after in prep.trail:
            merged.setdefault(sku, set()).add(path)
        per_sku = {sku: tuple(sorted(paths)) for sku, paths in merged.items()}
    only = prep.only
    if only is not None:
        # v2-5 W2-A (D6, CD14), T66: always a PATCH of `only`, whatever was published or retried
        return Attempt(
            submission_id=uuid.uuid4(),
            attempt=attempt,
            operation="patch",
            key="",
            per_sku=_only_per_sku(prep, only, per_sku),
            justification=justification,
            previous_id=previous,
        )
    previously = (
        prep.listing.published_version_id is not None or prep.applied_before or prep.listing_applied
    )
    operation = choose_operation(
        previously_accepted=previously,
        retry_paths=[p for paths in (per_sku or {}).values() for p in paths],
    )
    return Attempt(
        submission_id=uuid.uuid4(),
        attempt=attempt,
        operation=operation,
        key="",
        per_sku=per_sku,
        justification=justification,
        previous_id=previous,
    )


def _ctx_for(
    ctx: JobContext,
    prep: Prepared,
    submission_id: uuid.UUID,
    item: AdapterListing,
    per_sku: Any,
    *,
    fence_job: bool = True,
) -> AttemptCtx:
    sent = per_sku if per_sku else _fields_for(item)
    return AttemptCtx(
        job_id=ctx.job_run_id,
        tenant_id=ctx.tenant_id,
        listing_id=prep.listing.id,
        version_id=prep.version_id,
        submission_id=submission_id,
        account_id=prep.account_id,
        seller_sku=item.seller_sku,
        sent_paths=tuple(sorted({p for paths in sent.values() for p in paths})),
        fence_job=fence_job,
        listing_sku=_listing_sku(prep),
        stale_repairs=_stale_repairs(prep.listing.marketplace, item),
    )


def _stale_repairs(marketplace: str, item: AdapterListing) -> tuple[uuid.UUID, ...]:
    """SI11 T10: the repairs of `item` no unit can apply (their seller value changed)."""
    module = repairer(marketplace)
    if module is None or not item.repairs:
        return ()
    found: tuple[uuid.UUID, ...] = module.stale_ids(item)
    return found


def _finish(attempt_ctx: AttemptCtx, decision: Decision) -> Outcome:
    async def persist(uow: TenantUnitOfWork) -> None:
        await apply_decision(uow, attempt_ctx, decision)

    result = {
        "submission_id": str(attempt_ctx.submission_id),
        "outcome": decision.outcome,
        "listing_status": decision.listing_to,
    }
    if decision.job_status == "succeeded":
        return Outcome("succeeded", result=result, persist=persist)
    if decision.job_status == "partial":
        return Outcome("partial", result=result, persist=persist, error=decision.report)
    report = decision.report or refusal_report(
        decision.error_code or ErrorCode.PUBLISH_FAILED, "listing", "The publish failed."
    )
    raise JobFailed(report, persist=persist)


async def _resolve_error_now(
    ctx: JobContext, prep: Prepared, attempt_ctx: AttemptCtx, decision: Decision
) -> None:
    """Tx B (CP2): a definitive RATE_LIMITED is written before the job is retried."""
    async with tenant_uow(ctx.tenant_id, user_id=prep.created_by) as uow:
        await apply_decision(uow, attempt_ctx, decision)


_ERROR_KINDS: Final[tuple[tuple[type[AdapterError], ErrorKind], ...]] = (
    (RateLimited, "rate_limited"),
    (AuthExpired, "auth_expired"),
    (PermissionDenied, "permission_denied"),
    (MarketplaceAmbiguous, "ambiguous"),
    (MarketplaceUnavailable, "unavailable"),
)


def _kind_of(exc: AdapterError) -> ErrorKind:
    for cls, kind in _ERROR_KINDS:
        if isinstance(exc, cls):
            return kind
    return "unavailable"


def _paused_audit(ctx: JobContext, prep: Prepared, trigger: str) -> Any:
    async def persist(uow: TenantUnitOfWork) -> None:
        await uow.audit.write(
            tenant_id=ctx.tenant_id,
            actor_type="system",
            actor_user_id=None,
            action="listing.publish_paused",
            entity_type="listing",
            entity_id=prep.listing.id,
            reason=PAUSED_REASON,
            job_id=ctx.job_run_id,
            after=json.dumps({"trigger": trigger}),
        )

    return persist


async def run_listing_publish(ctx: JobContext) -> Outcome:
    payload = PublishJobPayload.model_validate(ctx.payload)
    prep = await _read(ctx, payload)
    if not publish_enabled(prep.listing.marketplace, get_settings()):
        # the publish kill switch: before the pins, the adapter, the write-ahead row and any
        # marketplace call (a read of an open row included), so nothing is sent or counted; the
        # terminal hook moves the listing `publishing -> failed/publish_failed`
        log.warning(
            "publish.paused",
            job_run_id=str(ctx.job_run_id),
            listing_id=str(prep.listing.id),
            marketplace=prep.listing.marketplace,
            trigger=payload.trigger,
        )
        raise JobFailed(
            publishing_paused_report(prep.listing.marketplace),
            persist=_paused_audit(ctx, prep, payload.trigger),
        )
    if payload.trigger != "read":  # which sends nothing
        await _check_pins(ctx, prep)
    sink = BufferedSink()
    try:
        # before the write-ahead row: a switched-off marketplace (S22 T21) writes and sends
        # nothing; the terminal hook moves the listing `publishing -> failed/publish_failed`
        adapter = await _factory(ctx.tenant_id, prep.account_id, sink)
    except MarketplaceDisabled as exc:
        raise JobFailed(exc.report) from None
    try:
        if payload.trigger == "read":
            return await _settle_sent(ctx, prep, adapter)
        return await _publish(ctx, prep, payload, adapter, sink)
    finally:
        await _aclose(adapter)


async def _publish(
    ctx: JobContext,
    prep: Prepared,
    payload: PublishJobPayload,
    adapter: MarketplaceAdapter,
    sink: BufferedSink,
) -> Outcome:
    urls = await _image_urls(ctx, prep)
    open_row = prep.open_row
    if open_row is not None:
        resent = await _resolve_open(ctx, prep, adapter, sink, urls)
        if resent is not None:
            return resent
        prep = await _read(ctx, payload)  # the row is resolved: plan the next attempt afresh
    prep.trigger = payload.trigger
    module = repairer(prep.listing.marketplace)
    if payload.trigger == "resolution" and module is not None and prep.repairs:
        plain = _adapter_listing(prep, image_refs={}, idempotency_key="trail", attempt=1)
        prep.trail = module.trail(plain)
    plan = _plan_new(ctx, prep, payload)
    snapshot_item = _adapter_listing(
        prep, image_refs={}, idempotency_key="pending", attempt=plan.attempt
    )
    # T60: from an item with its photo links, or its photo slots would be missing
    record = _sent_record(
        prep.listing.marketplace,
        _adapter_listing(prep, image_refs=urls, idempotency_key="pending", attempt=plan.attempt),
        plan.operation,
        plan.per_sku,
    )
    _require_resend(prep, plan.per_sku, record)
    not_there: tuple[str, ...] = ()
    refused: AdapterError | None = None
    try:
        not_there = await _require_skus(ctx, prep, adapter, snapshot_item, plan.per_sku)
    except (AuthExpired, PermissionDenied) as exc:
        refused = exc  # the account is refused: the attempt ends as a refused send does
    except AdapterError as exc:
        raise _read_later(ctx, exc) from None
    snapshot = snapshot_bytes(
        snapshot_item,
        operation=plan.operation,
        field_paths=plan.per_sku,
        image_tags=_image_tags(prep),
        sent=record,
        not_there=not_there,
    )
    digest = hashlib.sha256(snapshot).digest()
    key = submission_key(
        ctx.tenant_id,
        prep.listing.id,
        prep.version_id,
        prep.listing.marketplace,
        plan.attempt,
        digest,
    )
    plan = Attempt(
        plan.submission_id,
        plan.attempt,
        plan.operation,
        key,
        plan.per_sku,
        plan.justification,
        plan.previous_id,
    )
    await _write_ahead(ctx, prep, plan, snapshot)
    item = _adapter_listing(prep, image_refs=urls, idempotency_key=key, attempt=plan.attempt)
    if refused is not None:
        attempt_ctx = _ctx_for(ctx, prep, plan.submission_id, item, plan.per_sku)
        return await _on_error(ctx, prep, attempt_ctx, sink, refused, plan.attempt)
    return await _call(
        ctx,
        prep,
        adapter,
        sink,
        item,
        plan.submission_id,
        plan.operation,
        plan.per_sku,
        plan.attempt,
    )


async def _call(
    ctx: JobContext,
    prep: Prepared,
    adapter: MarketplaceAdapter,
    sink: BufferedSink,
    item: AdapterListing,
    submission_id: uuid.UUID,
    operation: str,
    per_sku: dict[str, tuple[str, ...]] | None,
    attempt: int,
    *,
    fence_job: bool = True,
) -> Outcome:
    only = prep.only
    if only is not None and (
        operation != "patch"
        or not per_sku
        or any(not set(paths) <= set(only.get(sku, ())) for sku, paths in per_sku.items())
    ):
        # v2-5 W2-A, T66 backstop: never a whole send, nor a field outside `only`
        raise _fail(ErrorCode.DUPLICATE_SUBMISSION_BLOCKED, EMPTY_DIFF_MESSAGE)
    attempt_ctx = _ctx_for(ctx, prep, submission_id, item, per_sku, fence_job=fence_job)
    attempt_ctx = dataclasses.replace(attempt_ctx, create=operation == "create")
    unsent = None if operation == "create" else await _unsent_barcodes(ctx, prep, item)
    if unsent is not None:
        attempt_ctx = dataclasses.replace(attempt_ctx, unsent=tuple(unsent.values()))
    await _mark_sent(ctx, prep, submission_id)
    try:
        result = await _send(adapter, item, operation, per_sku)
    except AdapterError as exc:
        return await _on_error(ctx, prep, attempt_ctx, sink, exc, attempt)
    except ListingNotFound:
        report = refusal_report(
            ErrorCode.SUBMISSION_NOT_APPLIED,
            "listing",
            "The marketplace does not know this listing; nothing was applied.",
        )
        decision = Decision(
            outcome="error",
            job_status="failed",
            error_code=ErrorCode.SUBMISSION_NOT_APPLIED,
            report=report.model_copy(update={"retryable": True}),
            listing_event="submission_failed",
            listing_to="failed",
            reason="publish_failed",
        )
        return _finish(await _with_raw(ctx, attempt_ctx, sink), decision)
    attempt_ctx = await _with_raw(ctx, attempt_ctx, sink)
    decision = route_result(result, attempt=attempt)
    log.info(
        "publish.sent",
        job_run_id=str(ctx.job_run_id),
        listing_id=str(prep.listing.id),
        attempt=attempt,
        operation=operation,
        status=result.status,
    )
    return _finish(attempt_ctx, decision)


async def _with_raw(ctx: JobContext, attempt_ctx: AttemptCtx, sink: BufferedSink) -> AttemptCtx:
    stored = await write_raw(get_storage(), ctx.tenant_id, attempt_ctx.submission_id, sink)
    sink.entries.clear()
    if stored is None:
        return attempt_ctx
    key, sha = stored
    return dataclasses.replace(attempt_ctx, raw_key=key, raw_sha=sha)


async def _on_error(
    ctx: JobContext,
    prep: Prepared,
    attempt_ctx: AttemptCtx,
    sink: BufferedSink,
    exc: AdapterError,
    attempt: int,
) -> Outcome:
    kind = _kind_of(exc)
    log.info(
        "publish.adapter_error",
        job_run_id=str(ctx.job_run_id),
        listing_id=str(prep.listing.id),
        kind=kind,
        attempt=attempt,
    )
    decision = route_error(kind, exc.report, attempt=attempt)
    if decision.outcome == "pending":
        # ambiguous or nothing sent: the row stays pending, the next run reads first (CP1)
        raise RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE)
    attempt_ctx = await _with_raw(ctx, attempt_ctx, sink)
    code = decision.error_code or ErrorCode.RATE_LIMITED
    row = prep.open_row
    if (
        row is not None
        and row.id == attempt_ctx.submission_id
        and row.operation == "create"
        and row.sent_at is not None
    ):
        # an earlier send of this row had no answer and may still show: the row says so
        # (`unanswered_creates`); the report, the issue and the task keep this answer's reason
        decision = dataclasses.replace(decision, error_code=ErrorCode.SUBMISSION_NOT_APPLIED)
    if decision.job_status == "retry":
        await _resolve_error_now(ctx, prep, attempt_ctx, decision)
        raise RetryableJobError(code)
    return _finish(attempt_ctx, decision)


def _found_applied(ctx: JobContext, attempt_ctx: AttemptCtx) -> Outcome:
    """A `create` with no answer whose every SKU a read found, and found to be Kuinn's."""
    decision = Decision(
        outcome="accepted",
        job_status="succeeded",
        listing_event="submission_accepted",
        listing_to="published",
    )
    log.info("publish.read_found_applied", job_run_id=str(ctx.job_run_id))
    return _finish(dataclasses.replace(attempt_ctx, create=True), decision)


async def _settle_sent(ctx: JobContext, prep: Prepared, adapter: MarketplaceAdapter) -> Outcome:
    """The whole of a `trigger = "read"` job: the first send that had no answer is `accepted` when
    the marketplace has every SKU of it. Anything else ends the job with the row still `pending`,
    for the next look or a person. Nothing is sent from here."""
    row = prep.open_row
    if (
        row is not None
        and row.listing_version_id == prep.version_id
        and row.operation == "create"
        and row.sent_at is not None
    ):
        item = _adapter_listing(
            prep, image_refs={}, idempotency_key=row.idempotency_key, attempt=row.attempt
        )
        found, unsure = await _read_sent_skus(ctx, prep, adapter, item)
        if found and unsure is None:
            own = row.job_id == ctx.job_run_id
            return _found_applied(ctx, _ctx_for(ctx, prep, row.id, item, None, fence_job=own))
    raise _fail(ErrorCode.SUBMISSION_NOT_APPLIED, "The marketplace does not show this send yet.")


async def _resolve_open(
    ctx: JobContext,
    prep: Prepared,
    adapter: MarketplaceAdapter,
    sink: BufferedSink,
    urls: Mapping[uuid.UUID, str],
) -> Outcome | None:
    """CP1 for an open `pending` row. Returns the job's outcome when this run resent or
    resolved it as applied; None when the row became `error SUBMISSION_NOT_APPLIED` and the
    next attempt follows."""
    row = prep.open_row
    if row is None:  # the caller checked: nothing to resolve
        return None
    if row.listing_version_id != prep.version_id:
        await _resolve_foreign(ctx, prep, adapter, urls, row)
        return None
    per_sku: dict[str, tuple[str, ...]] | None = None
    if row.operation == "patch":
        async with tenant_uow(ctx.tenant_id) as uow:
            per_sku = await uow.field_results.retry_payload(prep.listing.id, prep.version_id)
    item = _adapter_listing(
        prep, image_refs=urls, idempotency_key=row.idempotency_key, attempt=row.attempt
    )
    own = row.job_id == ctx.job_run_id
    went_out = row.sent_at is not None and row.operation == "create"
    if went_out:
        found, unsure = await _read_sent_skus(ctx, prep, adapter, item)
        if unsure is not None:
            # the row stays `pending` and uncounted: a later publish reads again
            raise _sku_stop(prep, ErrorCode.SKU_CONFLICT, SKU_UNSURE_MESSAGE, unsure)
        if found:
            attempt_ctx = _ctx_for(ctx, prep, row.id, item, per_sku, fence_job=own)
            return _found_applied(ctx, attempt_ctx)
    if own or row.sent_at is None:
        # the same row and key, uncounted (T19): PUT/PATCH are idempotent (D8). v2-5 W2-A: an
        # adopted resend carries the diff again (inside the failed paths, if any); it is read
        # here only, so a refusal never leaves an ended job's row unresolved
        resend = per_sku if prep.only is None else _only_per_sku(prep, prep.only, per_sku)
        if not went_out:
            try:
                await _require_skus(ctx, prep, adapter, item, resend)
            except (AuthExpired, PermissionDenied) as exc:
                refused = _ctx_for(ctx, prep, row.id, item, resend, fence_job=own)
                return await _on_error(ctx, prep, refused, sink, exc, row.attempt)
            except AdapterError as exc:
                raise _read_later(ctx, exc) from None
        return await _call(
            ctx,
            prep,
            adapter,
            sink,
            item,
            row.id,
            row.operation,
            resend,
            row.attempt,
            fence_job=own,
        )
    # an ended job's row that was not applied: SUBMISSION_NOT_APPLIED, then attempt n+1
    report = refusal_report(
        ErrorCode.SUBMISSION_NOT_APPLIED,
        "listing",
        "The earlier attempt was not applied by the marketplace; it is retried.",
        attempt=row.attempt,
    ).model_copy(update={"retryable": True})
    async with tenant_uow(ctx.tenant_id, user_id=prep.created_by) as uow:
        await uow.submissions.resolve(
            row.id,
            outcome="error",
            error_code=ErrorCode.SUBMISSION_NOT_APPLIED.value,
            report=report.model_dump(mode="json"),
        )
    log.info("publish.read_not_applied", job_run_id=str(ctx.job_run_id), attempt=row.attempt)
    if row.attempt >= MAX_SUBMISSIONS:
        recorded = per_sku if prep.only is None else _only_recorded(prep, prep.only, per_sku)
        attempt_ctx = _ctx_for(ctx, prep, row.id, item, recorded, fence_job=False)
        decision = Decision(
            outcome="error",
            job_status="failed",
            error_code=ErrorCode.SUBMISSION_NOT_APPLIED,
            report=report,
            listing_event="submission_attempts_exhausted",
            listing_to="blocked",
            reason="publish_attempts_exhausted",
        )
        return _exhausted(attempt_ctx, decision)
    return None


async def _resolve_foreign(
    ctx: JobContext,
    prep: Prepared,
    adapter: MarketplaceAdapter,
    urls: Mapping[uuid.UUID, str],
    row: Any,
) -> None:
    """An older version's `pending` row (its job ended) while this job publishes a newer one:
    never resent with this version's content, and never resolved into this version's ledger.
    A sent `create` whose every SKU is found and Kuinn's becomes `accepted` without moving the
    listing (the next attempt 1's write-ahead supersedes it); anything else becomes `error
    SUBMISSION_NOT_APPLIED`. The 3-attempt count is per version, so no exhaustion here."""
    outcome = "error"
    if row.sent_at is not None and row.operation == "create":
        item = _adapter_listing(
            prep, image_refs=urls, idempotency_key=row.idempotency_key, attempt=row.attempt
        )
        found, unsure = await _read_sent_skus(ctx, prep, adapter, item)
        if found and unsure is None:
            outcome = "accepted"
    report = None
    if outcome == "error":
        report = refusal_report(
            ErrorCode.SUBMISSION_NOT_APPLIED,
            "listing",
            "An earlier version's attempt was not applied by the marketplace.",
            attempt=row.attempt,
        ).model_copy(update={"retryable": True})
    async with tenant_uow(ctx.tenant_id, user_id=prep.created_by) as uow:
        await uow.submissions.resolve(
            row.id,
            outcome=outcome,
            error_code=None if report is None else ErrorCode.SUBMISSION_NOT_APPLIED.value,
            report=None if report is None else report.model_dump(mode="json"),
        )
    log.info("publish.foreign_row_resolved", job_run_id=str(ctx.job_run_id), outcome=outcome)


def _exhausted(attempt_ctx: AttemptCtx, decision: Decision) -> Outcome:
    """The row is already resolved: only the listing moves (no resolve, no field rows)."""
    from app.services.publish_outcome import move_only

    async def persist(uow: TenantUnitOfWork) -> None:
        await move_only(uow, attempt_ctx, decision)

    raise JobFailed(decision.report or ErrorReport(status="failed"), persist=persist)
