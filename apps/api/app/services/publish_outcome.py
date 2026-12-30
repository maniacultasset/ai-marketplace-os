"""The ledger writes of one publish attempt, and the `listing_publish` terminal hook (S21 T14, T15;
DATABASE.md :871, :880, :887, :1330-1334, :1388, :1504-1532; CP2, CP8, CP10).

`apply_decision(uow, ctx, decision)` runs in the wrapper's one fenced terminal transaction (the
job's `persist`), so the submission, its field verdicts, the items, the issues, the listing event
and the tasks commit together with the job's final row, or not at all:

1. the `pending` row → the decision's outcome, fenced on this job and `pending` (0 rows: a newer
   job owns it, nothing else is written);
2. one `publish_field_results` row per (item, field) the result answered;
3. each item's state (`live` is never written here: only the status sync confirms it); an accept
   found by reading back answers no item, so an earlier refusal of one is cleared (`_items`);
4. the adapter issues of the listing, closing only open ones on the fields this attempt sent
   (`sync_issues(..., scope_fields=sent)`, DATABASE.md:1330-1333);
   A barcode changed since the marketplace accepted the item, which no update carries, is one
   open warning at `facts.identifier` (`ctx.unsent`) until a later update finds it settled;
5. the listing event with its columns in one UPDATE (`ck_published`): an accept sets
   `published_version_id`, the publish times, `marketplace_state = processing` ("Submitted"),
   `next_sync_at = now() + 2 min` and `sync_poll_count = 0`; a partial also schedules the sync
   (D7);
6. the account task (CP8): one `marketplace_error_review` per (account, kind), a
   `permission_decision`, or the issue linked to S15's `reconnect_account` task, so a later
   `resume_publish` can show `human_resolution` (none on a revoked account: the next connect
   links the issue to its own applied task, `marketplaces.confirm`).

`revalidate(uow, ctx)` (CP10): facts or image bytes changed since the approval → the listing
leaves `publishing` for `needs_review` or `blocked/validation_errors` (event `revalidate`, the
approval voided) after the Rules Engine re-check; nothing was sent.

`on_publish_terminal(session, job, outcome)` (S13 `Hook`): it branches on the final
`job.status`, never on `outcome` (None on every path but success). A job that ended `failed`,
`dead_letter` or `cancelled` while its listing is still `publishing` and it is the listing's
newest publish job moves the listing to `failed/publish_failed` (a pending submission stays
`pending`: the next publish reads before it retries, CP1 (c)). After a first send with no answer
it plans two looks at the marketplace, 5 and 15 minutes later (`READ_AGAIN`), on the columns and
the job of the status sync. A look that finds every SKU it asks for (`all_there`) enqueues a
publish job that only reads (`trigger = "read"`), as only a publish job can settle the send; with
none found twice the listing stays as it is, for a person. A size a family was given beside changes
of the others is looked for too. A change is not: its item was there before.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorClass, ErrorSource, JobKind
from mkos_schemas.errors import ErrorItem, ErrorReport

from app.adapters.registry import adds_sizes
from app.core.config import get_settings
from app.core.errors import DomainError
from app.core.flags import publish_enabled
from app.core.logging import get_logger
from app.db.models.ops import JobRun
from app.repositories.jobs import EnqueueSpec
from app.repositories.listings import DbNow, JobActor, ListingRepository
from app.repositories.submissions import NewFieldResult
from app.repositories.uow import TenantUnitOfWork, repositories_on
from app.services.auto_fix.text import has_own_step, marketplace_step
from app.services.issues import adapter_source, issue_items, resolution_for, sync_issues
from app.services.listing_health.fixes import on_published as on_fix_published
from app.services.publish_ledger import Decision, FieldRow, item_class
from app.services.status_sync import DAILY, spread, watched
from app.workers.payloads import PublishJobPayload, dump
from app.workers.registry import Outcome

log = get_logger(__name__)

FIRST_POLL: Final = timedelta(minutes=2)
READ_AGAIN: Final = (timedelta(minutes=5), timedelta(minutes=10))
"""The gaps to the two looks after a first send with no answer: 5 and 15 minutes after it."""
ENDED: Final = frozenset({"failed", "dead_letter", "cancelled"})
BARCODE_PATH: Final = "facts.identifier"
UNSENT_KEYS_LIKE: Final = f"%{BARCODE_PATH}|{ErrorCode.SUBMISSION_NOT_APPLIED.value}|%"
AGGREGATE_ORDER: Final = ("processing", "pending_review", "rejected", "inactive")
_TASKS: Final[Mapping[str, tuple[str, str, str]]] = {
    "marketplace_error_review": (
        "account.error_review",
        "Review a marketplace error the system does not know yet.",
        "The marketplace refused a publish with an error that has no mapping; publishing waits "
        "for a person to look at it.",
    ),
    "permission_decision": (
        "account.category_approvals",
        "Grant the marketplace permission this listing needs.",
        "The marketplace refused a publish for an account or category permission.",
    ),
}


@dataclass(frozen=True, slots=True)
class AttemptCtx:
    """What the terminal write needs to know about the attempt."""

    job_id: uuid.UUID
    tenant_id: uuid.UUID
    listing_id: uuid.UUID
    version_id: uuid.UUID
    submission_id: uuid.UUID
    account_id: uuid.UUID
    seller_sku: str
    sent_paths: tuple[str, ...]
    raw_key: str | None = None
    raw_sha: bytes | None = None
    fence_job: bool = True
    """False for an ended job's `pending` row this job resolves (CP1 (c)): the write is fenced
    on the row still being `pending` only."""
    listing_sku: bool = True
    """False for a family with no parent row on its marketplace (Flipkart, S22 C9): the listing
    keeps `marketplace_sku` NULL; its children carry their own SKUs (DATABASE.md:754-755)."""
    stale_repairs: tuple[uuid.UUID, ...] = ()
    """SI11 (T10): repairs whose seller value changed since; retired `source_changed` here."""
    unsent: tuple[ErrorItem, ...] | None = None
    """The barcode changes an accepted update did not carry, as warnings; None: not looked at."""
    create: bool = False
    """The whole item goes out new, so its acceptance is an answer about the barcode too."""
    family: bool = False
    """A family sent one item at a time: some of its answers are stored already."""
    adding: bool = False
    """Some items of the family go out new beside the changes of the others."""


def _aggregate(states: Sequence[str]) -> str:
    """DATABASE.md:756 over the non-parent items (live is never written here)."""
    if not states:
        return "processing"
    if all(s == "removed" for s in states):
        return "removed"
    for state in AGGREGATE_ORDER:
        if state in states:
            return state
    return "processing"


async def _items(
    uow: TenantUnitOfWork, ctx: AttemptCtx, decision: Decision
) -> tuple[dict[str, uuid.UUID], list[str]]:
    rows = {row.seller_sku: row for row in await uow.listing_items.for_listing(ctx.listing_id)}
    for item in decision.items:
        row = rows.get(item.seller_sku)
        if row is None:
            continue
        values: dict[str, Any] = {}
        if item.state.value != row.marketplace_state:
            values["marketplace_state"] = item.state.value
        if item.external_id and row.external_id is None:
            values["external_id"] = item.external_id[:128]
        if values:
            await uow.listing_items.write_state(row.id, **values)
            if "marketplace_state" in values:
                row.marketplace_state = values["marketplace_state"]
    if decision.outcome == "accepted" and not decision.items:
        # the answer was lost and a read found every SKU: the marketplace took this version, so a
        # refusal of an older one no longer stands (`ck_published` refuses it on a published listing)
        for row in rows.values():
            if row.marketplace_state == "rejected":
                await uow.listing_items.write_state(row.id, marketplace_state="processing")
                row.marketplace_state = "processing"
    states = [r.marketplace_state for r in rows.values() if r.item_role != "parent"]
    return {sku: r.id for sku, r in rows.items()}, states


def result_rows(
    submission_id: uuid.UUID,
    listing_id: uuid.UUID,
    version_id: uuid.UUID,
    rows: Iterable[FieldRow],
    item_ids: Mapping[str, uuid.UUID],
) -> list[NewFieldResult]:
    return [
        NewFieldResult(
            submission_id=submission_id,
            listing_id=listing_id,
            listing_version_id=version_id,
            listing_item_id=item_ids[r.seller_sku],
            field=r.field,
            status=r.status,
            # a field taken with a warning has an error in the answer and none in its row
            # (`ck_publish_field_results_error_json`): the next status read tells the warning
            error_json=(
                r.error.model_dump(mode="json")
                if r.status == "failed" and r.error is not None
                else None
            ),
            marketplace_code=None if r.error is None else r.error.raw_code,
        )
        for r in rows
        if r.seller_sku in item_ids and (r.status != "failed" or r.error is not None)
    ]


async def _field_rows(
    uow: TenantUnitOfWork, ctx: AttemptCtx, decision: Decision, item_ids: Mapping[str, uuid.UUID]
) -> None:
    rows = result_rows(
        ctx.submission_id, ctx.listing_id, ctx.version_id, decision.field_rows, item_ids
    )
    if ctx.family:
        await uow.field_results.add_answers(rows)
    else:
        await uow.field_results.insert_many(rows)


def _own_step_code(decision: Decision) -> str | None:
    """The code whose own step the permission task shows (a refused barcode, the weekly limit, an
    item approval); None when any permission refusal of the attempt needs the approval step."""
    errors = decision.report.blocking if decision.report else []
    codes = [e.raw_code for e in errors if item_class(e) is ErrorClass.ACCOUNT_PERMISSION]
    return codes[0] if codes and all(has_own_step(c) for c in codes) else None


async def _open_task(
    uow: TenantUnitOfWork, ctx: AttemptCtx, listing: Any, decision: Decision
) -> None:
    kind = decision.open_task
    if kind is None:
        return
    if kind == "link_reconnect":
        # a revoked row is never reconnected (confirm makes a new account, which adopts the
        # listing and resolves its AUTH_EXPIRED issue): no task on it. FOR SHARE orders this
        # against a concurrent revoke, which then cancels the task opened here.
        if await uow.marketplace_accounts.status_for_share(ctx.account_id) in (None, "revoked"):
            log.info("publish.reconnect_task_skipped_revoked", job_run_id=str(ctx.job_id))
            return
        await uow.human_tasks.open_reconnect(ctx.account_id)
        task_id = await uow.human_tasks.live_account_task(
            ctx.account_id, "reconnect_account", "account.oauth"
        )
    else:
        target, question, reason = _TASKS[kind]
        if kind == "permission_decision":
            target = f"{target}.{listing.category}"[:120]
            code = _own_step_code(decision)
            if code is not None:
                target, question, reason = marketplace_step(code, listing.category)
        task_id = await uow.human_tasks.open_account_task(
            kind, ctx.account_id, target, question, reason, {"kind": "acknowledge"}
        )
    if task_id is not None:
        await uow.listing_issues.link_task(ctx.listing_id, ctx.job_id, task_id)


async def _barcodes_taken(uow: TenantUnitOfWork, ctx: AttemptCtx, listing: Any) -> bool:
    """Every item of the family whose barcode was refused was taken as a new item since. Asked
    while the family gets its missing items, up to the first send that is accepted: later a read
    may have shown another refusal, which no send answers."""
    if not ctx.adding and not (ctx.family and listing.published_version_id is None):
        return False
    newest = await uow.field_results.newest_on(ctx.listing_id, BARCODE_PATH)
    return set(newest.values()) == {"succeeded"}


async def _close_barcodes(
    uow: TenantUnitOfWork, listing: Any, decision: Decision, item_ids: Mapping[str, uuid.UUID]
) -> None:
    """The refusals of a barcode that ended with the send that made the family's last missing item.
    One a read found on an item this send only changed stays: a change carries no barcode."""
    made = {
        item_ids.get(row.seller_sku)
        for row in decision.field_rows
        if row.field == BARCODE_PATH and row.status == "succeeded"
    }
    source = adapter_source(listing.marketplace)
    for row in await uow.listing_issues.open_errors(listing.id, [source], channel="live"):
        about = row.listing_item_id
        if row.field_path == BARCODE_PATH and (about is None or about in made):
            await uow.listing_issues.close_open(row.id, resolution_for("publish"))


def _scope(ctx: AttemptCtx, decision: Decision) -> list[str]:
    """The fields this attempt answered for: the sent paths, the listing-level answer, and any
    field the report names (a whole-call failure is reported on `listing`). An update never
    carries a barcode, so only an accepted create ends an earlier refusal of it, or a send after
    which every item it was about was made (`_barcodes_taken`, `_close_barcodes`)."""
    named = {e.field for e in (decision.report.errors if decision.report else [])}
    if ctx.create and decision.outcome == "accepted":
        named.add(BARCODE_PATH)
    return sorted({*ctx.sent_paths, "listing", *named})


def _issue_report(decision: Decision) -> ErrorReport:
    if decision.report is not None:
        return decision.report
    return ErrorReport(status="passed")


async def apply_decision(uow: TenantUnitOfWork, ctx: AttemptCtx, decision: Decision) -> bool:
    """The terminal ledger write (module docstring). False when the row was no longer this
    job's `pending` row (a stale job): nothing is written."""
    report = decision.report
    resolved = await uow.submissions.resolve(
        ctx.submission_id,
        outcome=decision.outcome,
        job_id=ctx.job_id if ctx.fence_job else None,
        error_code=None if decision.error_code is None else decision.error_code.value,
        report=None if report is None else report.model_dump(mode="json"),
        submission_ref=decision.submission_ref,
        raw_key=ctx.raw_key,
        raw_sha=ctx.raw_sha,
    )
    if not resolved:
        log.warning("publish.stale_resolve_dropped", job_run_id=str(ctx.job_id))
        return False
    listing = await uow.listings.get_for_update(ctx.listing_id)
    if listing is None:
        return False
    if ctx.stale_repairs:  # SI11 T10: the seller changed what these stood on
        await uow.listing_repairs.retire(ctx.stale_repairs, "source_changed")
    item_ids, states = await _items(uow, ctx, decision)
    await _field_rows(uow, ctx, decision, item_ids)
    # SI4 A15 (C:118): the marketplace's own adapter source, never `amazon_adapter` for all
    source = adapter_source(listing.marketplace)
    issues = _issue_report(decision)
    scope = _scope(ctx, decision)
    barcodes_taken = decision.outcome == "accepted" and await _barcodes_taken(uow, ctx, listing)
    # refused again after a person closed the task: a new row, so a new task (never a dead end)
    await uow.listing_issues.close_answered(
        ctx.listing_id, list(issue_items(issues, source, scope_fields=scope)), tuple(_TASKS)
    )
    await sync_issues(
        uow,
        listing,
        source,
        issues,
        run_id=None,
        cause="publish",
        scope_fields=scope,
        version_id=ctx.version_id,
        job_id=ctx.job_id,
        critical_keys=await uow.product_facts.critical_keys(),
    )
    if barcodes_taken and not ctx.create:
        await _close_barcodes(uow, listing, decision, item_ids)
    if ctx.unsent is not None and decision.outcome in ("accepted", "partially_accepted"):
        # apart from the marketplace's own answer: only an earlier one of these closes
        await sync_issues(
            uow,
            listing,
            source,
            ErrorReport(status="passed", errors=list(ctx.unsent)),
            run_id=None,
            cause="publish",
            version_id=ctx.version_id,
            job_id=ctx.job_id,
            critical_keys=await uow.product_facts.critical_keys(),
            close_like=UNSENT_KEYS_LIKE,
        )
    await _move(uow, ctx, listing, decision, states)
    if decision.outcome == "accepted":  # v2-5 T27 (CD6): a fix is published only when accepted
        await on_fix_published(uow, ctx.listing_id, ctx.version_id)
    await _open_task(uow, ctx, listing, decision)
    log.info(
        "publish.resolved",
        job_run_id=str(ctx.job_id),
        listing_id=str(ctx.listing_id),
        outcome=decision.outcome,
        job_status=decision.job_status,
        code=None if decision.error_code is None else decision.error_code.value,
    )
    return True


async def _move(
    uow: TenantUnitOfWork,
    ctx: AttemptCtx,
    listing: Any,
    decision: Decision,
    states: Sequence[str],
) -> None:
    if decision.listing_event is None or decision.listing_to is None:
        return
    if listing.status != "publishing":
        return
    columns: dict[str, Any] = {}
    aggregate = _aggregate(states)
    if decision.outcome == "accepted":
        columns = {
            "published_version_id": ctx.version_id,
            "last_published_at": DbNow(),
            "marketplace_state": aggregate,
            "next_sync_at": DbNow(FIRST_POLL),
            "sync_poll_count": 0,
        }
        if listing.first_published_at is None:
            columns["first_published_at"] = DbNow()
        if listing.marketplace_sku is None and ctx.listing_sku:
            columns["marketplace_sku"] = ctx.seller_sku
        if decision.external_id and listing.external_id is None:
            columns["external_id"] = decision.external_id[:128]
    elif decision.outcome == "partially_accepted":
        # D7: the accepted items are synced too; the listing keeps its failed status
        columns = {
            "marketplace_state": aggregate,
            "next_sync_at": DbNow(FIRST_POLL),
            "sync_poll_count": 0,
        }
    if columns.get("marketplace_state") not in (None, listing.marketplace_state):
        columns["marketplace_state_changed_at"] = DbNow()
    await uow.listings.move(
        listing,
        to=decision.listing_to,
        event=decision.listing_event,
        reason=decision.reason,
        actor=JobActor(ctx.job_id),
        columns=columns,
    )


async def move_only(uow: TenantUnitOfWork, ctx: AttemptCtx, decision: Decision) -> None:
    """Only the listing event (the attempt's row was resolved earlier, e.g. a 3rd attempt the
    marketplace never applied)."""
    listing = await uow.listings.get_for_update(ctx.listing_id)
    if listing is None:
        return
    await _move(uow, ctx, listing, decision, [])


async def revalidate(uow: TenantUnitOfWork, job_id: uuid.UUID, listing_id: uuid.UUID) -> str | None:
    """CP10: the Rules Engine re-check; the listing moves out of `publishing` with the approval
    voided (`needs_review`, or `blocked/validation_errors` on a blocking finding). v2-5 W2-A: on
    an adopted listing only a finding its PATCH would carry blocks (`edit_move`, as its approve
    judges it); a seller fact it never sends (MRP, price, colour) leaves it in `needs_review`."""
    from app.services.adapter_input import canonical_listing
    from app.services.adopted_checks import adopted_scope, edit_move
    from app.services.listings import rules_check

    listing = await uow.listings.get_for_update(listing_id)
    if listing is None or listing.status != "publishing":
        return None
    source = await uow.listings.preview_source(listing_id)
    to, reason = "needs_review", None
    if source is not None and source.version is not None:
        canonical = canonical_listing(source)
        check = await rules_check(uow, listing, canonical)
        scope = await adopted_scope(uow, listing, canonical)
        to, reason = edit_move(check.report, None, scope)
        if to == "validated":  # publishing has no edge to validated: a person looks again
            to, reason = "needs_review", None
    await uow.listings.move(
        listing,
        to=to,
        event="revalidate",
        reason=reason,
        actor=JobActor(job_id),
        clear_approval=True,
    )
    log.info("publish.revalidated", job_run_id=str(job_id), listing_id=str(listing_id), to=to)
    return to


def refusal_report(code: ErrorCode, field: str, message: str, attempt: int = 1) -> ErrorReport:
    """A one-item report of a publish the job refused before sending anything."""
    return ErrorReport(
        status="failed",
        error_code=code,
        retryable=False,
        attempts_used=min(max(attempt, 0), 3),
        errors=[
            ErrorItem(
                field=field,
                error_code=code,
                message=message,
                source=ErrorSource.SYSTEM,
                retryable=False,
            )
        ],
    )


# ---- the terminal hook (T15) ----


async def on_publish_terminal(session: Any, job: JobRun, outcome: Outcome | None) -> None:
    """The publish terminal hook: the S21 move of a job that ended without a verdict, then SI11's
    resolution entry (T13) for a listing the attempt left `failed` (in its own savepoint), and
    the questions whose last issue the attempt closed."""
    await _publish_terminal(session, job, outcome)
    if job.listing_id is None:
        return
    from app.services.issue_questions import close_settled_questions
    from app.services.resolution.run import resolve

    uow = repositories_on(session, job.tenant_id)
    listing = await uow.listings.get(job.listing_id)
    if listing is not None and listing.status == "failed":
        await resolve(uow, listing, entry="submission", job=job)
    await close_settled_questions(uow, job.listing_id)


async def _publish_terminal(session: Any, job: JobRun, outcome: Outcome | None) -> None:
    del outcome  # S13 `Hook`: branch on the final status only
    if job.status not in ENDED or job.listing_id is None:
        return
    listings = ListingRepository(session, job.tenant_id)
    listing = await listings.get_for_update(job.listing_id)
    if listing is None or listing.status != "publishing":
        return
    if await listings.latest_job_id(listing.id, JobKind.LISTING_PUBLISH) != job.id:
        return  # a newer publish job owns the listing
    await listings.move(
        listing,
        to="failed",
        event="submission_failed",
        reason="publish_failed",
        actor=JobActor(job.id),
    )
    uow = repositories_on(session, job.tenant_id)
    if await unanswered(uow, listing) is not None:
        only_read = (job.payload_json or {}).get("trigger") == "read"
        await plan_look(uow, listing, listing.sync_poll_count if only_read else 0)
    log.info("publish.listing_failed", job_run_id=str(job.id), job_status=job.status)


async def unanswered(uow: TenantUnitOfWork, listing: Any) -> Any | None:
    """The open row of a send of the approved version that went out and had no answer, or None: a
    first send (`create`), or one that adds a size to its family (`_added_with_no_answer`)."""
    row = await uow.submissions.open_for_listing(listing.id)
    if (
        row is None
        or row.outcome != "pending"
        or row.sent_at is None
        or row.listing_version_id != listing.approved_version_id
        or listing.approved_version_id != listing.current_version_id
    ):
        return None
    if row.operation != "create" and not await _added_with_no_answer(uow, listing, row):
        return None
    return row


async def _added_with_no_answer(uow: TenantUnitOfWork, listing: Any, row: Any) -> bool:
    """`row` changes a family and adds an item to it, and that item has no answer."""
    if row.operation != "patch" or not adds_sizes(listing.marketplace):
        return False
    waiting = [
        one.seller_sku
        for one in await uow.submissions.unanswered_items(listing.id)
        if one.payload_key == row.payload_storage_key
    ]
    return bool(set(waiting) - await uow.submissions.accepted_skus(listing.id))


async def all_there(uow: TenantUnitOfWork, listing: Any, shown: Collection[str]) -> bool:
    """Whether a look that saw the SKUs `shown` can end the send with no answer: they are every
    item that has none. A refused one has its answer. A changed one was there before, so its change
    is for the job to judge. An item of the family that was not tried yet is for a person."""
    row = await unanswered(uow, listing)
    if row is None:
        return False
    answers = await uow.field_results.item_answers(row.id)
    items = await uow.listing_items.for_listing(listing.id)
    if answers and any(i.id not in answers for i in items):
        return False
    asked = {i.seller_sku for i in items if i.id not in answers or not answers[i.id].rows}
    if row.operation != "create":
        asked -= await uow.submissions.accepted_skus(listing.id)
    return asked <= set(shown)


async def plan_look(uow: TenantUnitOfWork, listing: Any, made: int) -> None:
    """The next look after `made` of them (`READ_AGAIN`); none after the last, but the daily read of
    a listing that was live once (`status_sync.watched`), which looks for the send too."""
    gap = READ_AGAIN[made] if made < len(READ_AGAIN) else None
    if gap is None and watched(listing):
        gap = spread(DAILY)
    await uow.listings.set_columns(
        listing.id, sync_poll_count=made, next_sync_at=None if gap is None else DbNow(gap)
    )


async def after_look(
    uow: TenantUnitOfWork, job_id: uuid.UUID, listing: Any, *, found: bool
) -> uuid.UUID | None:
    """One look at a send with no answer is over (the caller holds the listing's lock and checked
    `unanswered`): the next one is planned and, when all of it was `found`, the job that settles
    the send by reading is enqueued for the member who asked for it. Returns that job's id."""
    row = await unanswered(uow, listing)
    made = min(listing.sync_poll_count + 1, len(READ_AGAIN))
    await plan_look(uow, listing, made)
    if row is None or not found or not publish_enabled(listing.marketplace, get_settings()):
        return None
    owner = await uow.job_runs.get_by_id(row.job_id)
    if owner is None or owner.created_by is None:
        return None
    payload = PublishJobPayload(
        listing_id=listing.id, listing_version_id=row.listing_version_id, trigger="read"
    )
    spec = EnqueueSpec(
        kind=JobKind.LISTING_PUBLISH,
        entity_type="listing",
        entity_id=listing.id,
        listing_id=listing.id,
        created_by=owner.created_by,
        payload=dump(payload),
    )
    try:
        async with uow.session.begin_nested():
            enqueued = await uow.job_runs.enqueue(spec)
            await uow.listings.move(
                listing, to="publishing", event="auto_resubmit", actor=JobActor(job_id)
            )
    except DomainError as exc:  # another job has the listing, or a refusal stands: a person's step
        log.info(
            "publish.look_not_settled", listing_id=str(listing.id), error_class=type(exc).__name__
        )
        return None
    log.info(
        "publish.look_found", listing_id=str(listing.id), job_run_id=str(enqueued.job.id), look=made
    )
    return enqueued.job.id


async def on_publish_requeue(session: Any, old: JobRun, new: JobRun) -> None:
    """A dead-lettered publish is never requeued by staff: the user publishes again, and the
    new job reads the marketplace before it retries (CP1 (c), CP3)."""
    from app.repositories.jobs import NotEligibleError

    del session, new
    log.info("publish.requeue_refused", job_run_id=str(old.id))
    raise NotEligibleError("publish again through the API")


def uow_on(session: Any, tenant_id: uuid.UUID) -> TenantUnitOfWork:
    return repositories_on(session, tenant_id)
