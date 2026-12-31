"""The writes of one status sync (S21 T21; DATABASE.md :756, :764, :770; PLAN D7; CP5).

`apply_sync(uow, job_id, listing_id, reads)` runs in the wrapper's fenced terminal transaction
(the job's `persist`), under the listing lock. It writes nothing while the listing is publishing or
no longer submitted (a later publish owns it), else applies `sync_decision`: the items' states
(`live` with the job GUC, `li_guard`), the listing's `marketplace_state`, `live_*` and schedule
columns, the close of a health scan's row about the marketplace's errors (once this read's own rows
say it, or the error is gone: `mirror.close_marketplace_row`), and either an event (`sync` only
when a state changed, so the daily reconciliation stays off the last-activity index) or a status
move, and the open submission's settlement, all in one transaction. A held decision (the first
"not found" of a live listing, `status_sync`) writes the items and the next look, no state, event or
settlement of the listing. While the marketplace does not show what an update of a listing on sale
carried (`look`, `update_shown`), the listing, its items and the send keep the proof they have; the
read that shows it stamps them all with the new version. `count_failed_poll` is the terminal hook's
part: a dead-lettered sync job still counts its poll and reschedules (daily after the 9th; a listing
on sale with such an update is read again on the same gaps, never more than a day apart).

`apply_watch(uow, listing_id, seen)` is the one write of a watched read (V2 week 2, T40;
`status_sync.watched`): the next daily slot and the time of the read. It never moves a status and
never writes an item, a submission or an event, and it opens no issue row. It closes only the old
errors of the marketplace, its own rows and a health scan's row about them (C02), when the read
proves them gone (`_close_old_errors`).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, JobKind, Severity
from mkos_schemas.errors import MAX_ERROR_ITEMS, ErrorItem, ErrorReport

from app.adapters.registry import adds_sizes, live_url
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.logging import get_logger
from app.db.models.ops import JobRun
from app.repositories.listings import DbNow, JobActor
from app.repositories.uow import TenantUnitOfWork, repositories_on
from app.services.auto_fix.policy import fact_key
from app.services.issues import adapter_source, dedupe_key, resolution_for, sync_issues
from app.services.listing_health.mirror import close_marketplace_row
from app.services.publish_outcome import after_look, all_there, unanswered
from app.services.resolution import reassign
from app.services.resolution.plan import PRICE_FACTS
from app.services.resolution.reassign import CATEGORY_PATH
from app.services.status_sync import (
    DAILY,
    GONE_AFTER,
    GONE_RECHECK,
    MAX_POLLS,
    NEVER_MADE,
    ON_SALE,
    ItemRead,
    SyncDecision,
    next_slot,
    refused_parent,
    soon,
    spread,
    sync_decision,
    waits_for_second_look,
    watched,
)
from app.services.update_shown import UpdateLook, is_open_update, waits
from app.workers.registry import Outcome

log = get_logger(__name__)

SYNCABLE: Final = frozenset({"published", "failed"})
ENDED: Final = frozenset({"failed", "dead_letter"})


def _unconfirmed() -> ErrorReport:
    item = ErrorItem(
        field="listing",
        error_code=ErrorCode.MARKETPLACE_UNCONFIRMED,
        message="The marketplace did not confirm the listing in time; publish again to retry.",
        source=ErrorSource.SYSTEM,
        retryable=True,
    )
    return ErrorReport(
        status="failed",
        error_code=ErrorCode.MARKETPLACE_UNCONFIRMED,
        retryable=True,
        errors=[item],
    )


async def _settle(
    uow: TenantUnitOfWork,
    listing: Any,
    decision: SyncDecision,
    errors: Sequence[ErrorItem] = (),
) -> None:
    if decision.submission_to is None:
        return
    open_row = await uow.submissions.open_for_listing(listing.id)
    if open_row is None or open_row.outcome != "accepted":
        return
    if decision.submission_to == "error":
        report = _unconfirmed()
        await uow.submissions.settle_accepted(
            open_row.id,
            outcome="error",
            error_code=ErrorCode.MARKETPLACE_UNCONFIRMED.value,
            report=report.model_dump(mode="json"),
        )
    elif decision.submission_to == "rejected":
        # SI4 A17: the read's items ride on the rejection's report (one ErrorReport shape)
        blocking = [e for e in errors if e.severity is Severity.ERROR]
        code = blocking[0].error_code if blocking else ErrorCode.PUBLISH_FAILED
        report = ErrorReport(status="failed", error_code=code, errors=list(errors))
        await uow.submissions.settle_accepted(
            open_row.id,
            outcome="rejected",
            error_code=code.value,
            report=report.model_dump(mode="json"),
        )
    else:
        await uow.submissions.settle_accepted(open_row.id, outcome="live")


def _merged_reads(
    listing: Any, reads: Sequence[ItemRead], rows: Mapping[str, Any]
) -> tuple[list[ErrorItem], dict[str, uuid.UUID], list[str]]:
    """SI4 A17 (CP-D16): every read of the family as one report. Items dedupe by key (the first
    read naming one wins, and its SKU's item id rides on a new row); the scope is every path any
    read read or named, plus `listing`."""
    source = adapter_source(listing.marketplace)
    merged: dict[str, ErrorItem] = {}
    item_ids: dict[str, uuid.UUID] = {}
    for read in reads:
        row = rows.get(read.seller_sku)
        for error in read.errors:
            key = dedupe_key(source, error)
            if key in merged:
                continue
            merged[key] = error
            if row is not None:
                item_ids[key] = row.id
    scope = {"listing"}
    for read in reads:
        scope |= set(read.fields) | {e.field for e in read.errors}
    # a read now carries every issue (round 3 F2): the one report holds at most MAX_ERROR_ITEMS
    return list(merged.values())[:MAX_ERROR_ITEMS], item_ids, sorted(scope)


async def _sync_read_issues(
    uow: TenantUnitOfWork,
    job_id: uuid.UUID,
    listing: Any,
    errors: Sequence[ErrorItem],
    item_ids: Mapping[str, uuid.UUID],
    scope: Sequence[str],
    *,
    close: bool,
) -> None:
    """One `sync_issues` per sync (CP-D16): a clean read clears a published listing's open
    adapter rows on the scoped fields (`marketplace_cleared`, CP-D13); a `failed` listing's sync
    opens and repeats but never closes (its read may show an older live version or nothing)."""
    failed = any(e.severity is Severity.ERROR for e in errors)
    await sync_issues(
        uow,
        listing,
        adapter_source(listing.marketplace),
        ErrorReport(status="failed" if failed else "passed", errors=list(errors)),
        run_id=None,
        cause="status_sync",
        scope_fields=scope,
        job_id=job_id,
        critical_keys=await uow.product_facts.critical_keys(),
        listing_item_ids=item_ids,
        close=close,
    )


async def _close_barcode(uow: TenantUnitOfWork, listing: Any, merged: Sequence[ErrorItem]) -> None:
    """A read names no barcode field, so the scope of its fields never closes a refusal of the
    barcode: it is over once the item is read without it. The warning about a barcode Kuinn did
    not send is no such refusal and stays (`publish_outcome`)."""
    source = adapter_source(listing.marketplace)
    still = {dedupe_key(source, e) for e in merged}
    for row in await uow.listing_issues.open_errors(listing.id, [source], channel="live"):
        if fact_key(row.field_path) == "identifier" and row.dedupe_key not in still:
            await uow.listing_issues.close_open(row.id, resolution_for("status_sync"))


def _shows_no_error(reads: Sequence[ItemRead]) -> bool:
    """Every SKU was found and none carries an ERROR issue (an unknown SKU, or no read at all,
    proves nothing)."""
    return bool(reads) and all(
        r.state is not None and not any(e.severity is Severity.ERROR for e in r.errors)
        for r in reads
    )


def _missing_attribute(error_code: str, path: str) -> bool:
    """A missing attribute that can point at another category. A missing price or MRP cannot:
    every category needs one, and one Amazon issue can name both."""
    return error_code == ErrorCode.MISSING_ATTRIBUTE.value and fact_key(path) not in PRICE_FACTS


async def _category_signal(
    uow: TenantUnitOfWork, listing: Any, reads: Sequence[ItemRead], merged: Sequence[ErrorItem]
) -> ErrorItem | None:
    """SI13 T6 (`resolution.reassign`): Amazon filing the item under another product type, or a
    burst of missing attributes that belong to another type, is one `CATEGORY_MISMATCH` item at
    `facts.category` on the read's own items (CP-D10)."""
    if listing.marketplace != "amazon":
        return None
    read_type = next((r.product_type for r in reads if not r.parent and r.product_type), None)
    read_type = read_type or next((r.product_type for r in reads if r.product_type), None)
    version_id = listing.published_version_id or listing.current_version_id
    version = None if version_id is None else await uow.listing_versions.get(listing.id, version_id)
    sent_type = None
    if version is not None and version.category_template_id is not None:
        pinned = await uow.templates.pinned(version.category_template_id)
        sent_type = None if pinned is None else pinned.product_type
    missing_now = sum(
        1
        for e in merged
        if e.severity is Severity.ERROR and _missing_attribute(e.error_code.value, e.field)
    )
    held = await uow.listing_issues.open_errors(
        listing.id, [adapter_source(listing.marketplace)], channel="live"
    )
    missing_before = sum(1 for r in held if _missing_attribute(r.error_code, r.field_path))
    item_open = any(
        r.error_code == ErrorCode.CATEGORY_MISMATCH.value and r.field_path == CATEGORY_PATH
        for r in held
    )
    found = reassign.signal(
        read_type,
        sent_type,
        missing_now,
        accepted_before=any(r.state is not None for r in reads),
        item_open=item_open,
        missing_before=missing_before,
    )
    if found is None:
        return None
    suggested = None
    if found == "type_change" and read_type is not None:
        options = await uow.templates.categories_for_product_type(listing.marketplace, read_type)
        if len(options) == 1 and options[0] != listing.category:
            suggested = options[0]
    log.info("sync.category_signal", listing_id=str(listing.id), signal=found)
    return reassign.category_item(found, read_type, suggested)


async def _missing_for(
    uow: TenantUnitOfWork, reads: Sequence[ItemRead], rows: Mapping[str, Any]
) -> dict[str, timedelta]:
    """How long each item this read did not find has been `removed`, both times on the database's
    clock."""
    since = {
        r.seller_sku: rows[r.seller_sku].state_changed_at
        for r in reads
        if r.state is None
        and r.seller_sku in rows
        and rows[r.seller_sku].marketplace_state == "removed"
    }
    if not since:
        return {}
    now = await uow.job_runs.db_now()
    return {sku: GONE_AFTER if at is None else now - at for sku, at in since.items()}


async def _never_made(
    uow: TenantUnitOfWork, listing: Any, rows: Mapping[str, Any]
) -> frozenset[str]:
    """The sizes of a family that the marketplace never took from Kuinn. An item a read found to be
    Kuinn's keeps the state its send wrote, so the sends say it, not the state."""
    if len(rows) < 2 or not adds_sizes(listing.marketplace):
        return frozenset()
    if not any(row.marketplace_state in NEVER_MADE for row in rows.values()):
        return frozenset()
    return frozenset(rows) - await uow.submissions.accepted_skus(listing.id)


def _sold_since(open_row: Any, rows: Mapping[str, Any]) -> frozenset[str]:
    """The items a read confirmed live after the open send. An item that was live before an update
    keeps its older proof while the update waits, so it is not named here."""
    if open_row is None:
        return frozenset()
    return frozenset(
        sku
        for sku, row in rows.items()
        if row.live_confirmed_at is not None and row.live_confirmed_at > open_row.created_at
    )


async def _waits_for_answer(uow: TenantUnitOfWork, listing: Any) -> bool:
    if (listing.status, listing.status_reason) != ("failed", "publish_failed"):
        return False
    return await unanswered(uow, listing) is not None


async def _added_waits(uow: TenantUnitOfWork, listing: Any) -> bool:
    """`_waits_for_answer`, for a send that adds a size to a family the marketplace has."""
    if (listing.status, listing.status_reason) != ("failed", "publish_failed"):
        return False
    row = await unanswered(uow, listing)
    return row is not None and row.operation != "create"


async def _look(
    uow: TenantUnitOfWork, job_id: uuid.UUID, listing: Any, reads: Sequence[ItemRead]
) -> None:
    shown = {r.seller_sku for r in reads if r.state is not None}
    await after_look(uow, job_id, listing, found=await all_there(uow, listing, shown))


async def apply_sync(
    uow: TenantUnitOfWork,
    job_id: uuid.UUID,
    listing_id: uuid.UUID,
    reads: Sequence[ItemRead],
    *,
    look: UpdateLook | None = None,
) -> SyncDecision | None:
    """`look`: what the read says of the open update (`update_shown`); None: it compares nothing."""
    listing = await uow.listings.get_for_update(listing_id)
    if (
        listing is None
        or listing.status not in SYNCABLE
        or listing.paused_at
        or listing.archived_at
    ):
        return None
    if await _waits_for_answer(uow, listing):
        # a send with no answer: this read only asks whether the marketplace has it
        await _look(uow, job_id, listing, reads)
        return None
    published = listing.status == "published"  # read before any move (CP-D16)
    rows = {r.seller_sku: r for r in await uow.listing_items.for_listing(listing.id)}
    open_row = await uow.submissions.open_for_listing(listing.id)
    held = waits(listing, open_row, look)
    decision = sync_decision(
        status=listing.status,
        reason=listing.status_reason,
        current_state=listing.marketplace_state,
        poll_count=listing.sync_poll_count,
        reads=reads,
        previous={sku: r.marketplace_state for sku, r in rows.items()},
        submission_open=open_row is not None and open_row.outcome == "accepted",
        missing_for=await _missing_for(uow, reads, rows),
        never_made=await _never_made(uow, listing, rows),
        sold_before=listing.marketplace == "amazon" and listing.live_confirmed_at is not None,
        sold_since=_sold_since(open_row, rows),
        update_waits=held,
    )
    if decision.marketplace_state is None:
        return decision
    version = listing.published_version_id or listing.approved_version_id
    # the read that shows the update confirms the items an earlier read found live before it
    confirms = look is not None and decision.stamp_live and is_open_update(listing, open_row)
    root_url: str | None = None
    root_external: str | None = None
    for read in reads:
        row = rows.get(read.seller_sku)
        if row is None:
            continue
        state = decision.items.get(read.seller_sku, row.marketplace_state)
        values: dict[str, Any] = {"last_synced_at": DbNow()}
        if state != row.marketplace_state:
            values["marketplace_state"] = state
        external = row.external_id or (read.external_id[:128] if read.external_id else None)
        if read.external_id and row.external_id is None:
            values["external_id"] = external
        turned = row.marketplace_state != "live" or (confirms and row.live_version_id != version)
        # an item that was live before keeps its proof while the update waits
        if state == "live" and turned and not (held and row.live_version_id is not None):
            values["live_version_id"] = version
            values["live_confirmed_at"] = DbNow()
        url = row.live_url
        # SI9 B3: a not-buyable read has a product page too, so it gets its url and id (V2 T44: a
        # field error may come before the page; no id, no url)
        on_marketplace = state == "live" or (read.not_buyable and state == "inactive")
        if on_marketplace and url is None:  # the adapter builds it (DATABASE.md:757)
            url = live_url(listing.marketplace, external)
            if url is not None:
                values["live_url"] = url
        if row.item_role in ("standalone", "parent") and on_marketplace:
            root_url, root_external = url, external
        await uow.listing_items.write_state(row.id, job_id=job_id, **values)
    merged, item_ids, scope = _merged_reads(listing, reads, rows)
    category = await _category_signal(uow, listing, reads, merged)
    if category is not None:
        merged = [*merged, category][:MAX_ERROR_ITEMS]
    if listing.marketplace == "amazon":
        scope = sorted({*scope, CATEGORY_PATH})  # so a read without the signal closes the item
    await _settle(uow, listing, decision, merged)
    # T41: a SKU that was not found says nothing about its old errors, so nothing is closed
    found = all(r.state is not None for r in reads)
    # so are those of an item it refuses while the others of its family still wait (`adds_sizes`):
    # the send ends only with the last of them, and an open issue keeps the job it was first told by
    a_size = (
        len(rows) > 1
        and adds_sizes(listing.marketplace)
        and (
            refused_parent(reads)
            or "rejected"
            in {decision.items.get(r.seller_sku) for r in reads if r.state is not None}
        )
    )
    refuses = decision.submission_to == "rejected" or a_size
    refused_send = open_row if refuses else None
    await _sync_read_issues(
        uow,
        # the errors that refuse a send are that send's, as if its own answer had carried them: a
        # task behind one of them, closed by a person, then lets the same version go out again
        job_id if refused_send is None else refused_send.job_id,
        listing,
        merged,
        item_ids,
        scope,
        close=published and found,
    )
    if published and found:
        await _close_barcode(uow, listing, merged)
    # a scan reads the marketplace live, so its C02 row can be older than this sync's rows
    await close_marketplace_row(
        uow,
        listing.id,
        sources=(adapter_source(listing.marketplace),),
        cleared=published and _shows_no_error(reads),
    )
    columns: dict[str, Any] = {
        "last_synced_at": DbNow(),
        "sync_poll_count": decision.poll_count,
        "next_sync_at": None if decision.next_in is None else DbNow(spread(decision.next_in)),
    }
    changed = decision.marketplace_state != listing.marketplace_state
    if changed:
        columns["marketplace_state"] = decision.marketplace_state
        columns["marketplace_state_changed_at"] = DbNow()
    if decision.stamp_live:
        columns["live_version_id"] = version
        if root_url is not None and listing.live_url is None:
            columns["live_url"] = root_url
        if root_external is not None and listing.external_id is None:
            columns["external_id"] = root_external
        if listing.live_confirmed_at is None or listing.live_version_id != version:
            columns["live_confirmed_at"] = DbNow()
    elif decision.not_buyable:
        # CP-D7: the url and the ASIN only; live_version_id / live_confirmed_at wait for live
        if root_url is not None and listing.live_url is None:
            columns["live_url"] = root_url
        if root_external is not None and listing.external_id is None:
            columns["external_id"] = root_external
    if decision.listing_to is not None and decision.event is not None:
        columns["next_sync_at"] = None
        await uow.listings.move(
            listing,
            to=decision.listing_to,
            event=decision.event,
            reason=decision.reason,
            actor=JobActor(job_id),
            columns=columns,
        )
    else:
        event = "sync" if (changed and listing.status == "published") else None
        await uow.listings.set_columns(listing.id, event=event, job_id=job_id, **columns)
    log.info(
        "sync.applied",
        job_run_id=str(job_id),
        listing_id=str(listing.id),
        marketplace_state=decision.marketplace_state,
        listing_event=decision.event,
        polls=decision.poll_count,
        second_look=decision.held,
    )
    return decision


@dataclass(frozen=True, slots=True)
class WatchMark:
    """What a watched read was made against: any other value at the write means the read may
    describe an older state of the listing."""

    status: str
    current_version_id: uuid.UUID | None
    last_published_at: datetime | None

    @classmethod
    def of(cls, listing: Any) -> WatchMark:
        return cls(listing.status, listing.current_version_id, listing.last_published_at)


async def _close_old_errors(uow: TenantUnitOfWork, listing: Any, reads: Sequence[ItemRead]) -> None:
    """T40: a refused or blocked listing the marketplace sells again keeps no row that says it is
    refused. Only when the listing still holds the version Kuinn sent and once read live (an edited
    one is not what was read; for one refused after it was sent, the read shows the older copy),
    and every item to be sold is live with no ERROR. A WARNING the read still names stays open.
    Nothing is opened or repeated here, and no status moves."""
    version = listing.current_version_id
    if version is None or not (version == listing.published_version_id == listing.live_version_id):
        return
    if not _shows_no_error(reads):
        return
    if any(r.state != "live" for r in reads if not r.parent):
        return
    source = adapter_source(listing.marketplace)
    still, _item_ids, scope = _merged_reads(listing, reads, {})
    await uow.listing_issues.close_missing(
        listing.id,
        source,
        [dedupe_key(source, e) for e in still],
        resolution_for("status_sync"),
        field_paths=scope,
    )
    # and the health scan's row about the marketplace's errors, as after a normal sync
    await close_marketplace_row(uow, listing.id, sources=(source,), cleared=_shows_no_error(reads))


async def apply_watch(
    uow: TenantUnitOfWork,
    listing_id: uuid.UUID,
    seen: WatchMark | None,
    reads: Sequence[ItemRead] = (),
    *,
    job_id: uuid.UUID | None = None,
) -> bool:
    """The write of a watched read, under the listing lock (module docstring). True when the read
    still describes the listing, so its snapshots may be saved. A listing changed meanwhile (or a
    skipped read, `seen` None) only gets its next daily slot; one that is published, publishing,
    paused or archived by now is not written at all: its own schedule goes on. When its last send
    added a size and had no answer, the read is a look for that send too (`after_look`)."""
    listing = await uow.listings.get_for_update(listing_id)
    if listing is None or not watched(listing):
        return False
    slot = DbNow(spread(DAILY))
    if seen is not None and WatchMark.of(listing) == seen:
        await uow.listings.set_columns(listing_id, last_synced_at=DbNow(), next_sync_at=slot)
        await _close_old_errors(uow, listing, reads)
        if job_id is not None and len(reads) > 1 and await _added_waits(uow, listing):
            await _look(uow, job_id, listing, reads)
        return True
    if listing.next_sync_at is None:
        await uow.listings.set_columns(listing_id, next_sync_at=slot)
    return False


def _update_open(listing: Any) -> bool:
    """On sale, and the version sent last is not the one confirmed last: an update that waits."""
    return (
        listing.marketplace_state in ON_SALE
        and listing.live_version_id is not None
        and listing.live_version_id != listing.published_version_id
    )


async def count_failed_poll(session: Any, job: JobRun, outcome: Outcome | None) -> None:
    """The `listing_status_sync` terminal hook: a failed or dead-lettered sync counts its poll
    (DATABASE.md:770) and reschedules; `outcome` is never read."""
    del outcome
    if job.status not in ENDED or job.listing_id is None:
        return
    uow = repositories_on(session, job.tenant_id)
    listing = await uow.listings.get_for_update(job.listing_id)
    if listing is None or listing.next_sync_at is not None:
        return
    if watched(listing):  # T40: a look that failed is tried again the next day, never counted
        if await _added_waits(uow, listing):  # but a look for a send with no answer is counted
            await after_look(uow, job.id, listing, found=False)
        elif v2_feature_on("LISTING_HEALTH_ENABLED", job.tenant_id, get_settings()):
            await uow.listings.set_columns(listing.id, next_sync_at=DbNow(spread(DAILY)))
        return
    if await _waits_for_answer(uow, listing):  # the look failed: it counts, the next one is due
        await after_look(uow, job.id, listing, found=False)
        return
    if listing.status != "published":
        return
    if waits_for_second_look(listing, await uow.listing_items.for_listing(listing.id)):
        # no answer yet to "is it really gone?": the look is due again soon, and nothing is counted
        await uow.listings.set_columns(listing.id, next_sync_at=DbNow(GONE_RECHECK))
        return
    if listing.marketplace_state in ON_SALE and not _update_open(listing):
        await uow.listings.set_columns(listing.id, next_sync_at=DbNow(spread(DAILY)))
        return
    # not for sale (SI9 B3, CP-D9) or not confirmed yet: count up to the 9th poll, then daily
    count = min(listing.sync_poll_count + 1, MAX_POLLS)
    gap = soon(count) if _update_open(listing) else next_slot(count) or DAILY
    await uow.listings.set_columns(
        listing.id, sync_poll_count=count, next_sync_at=DbNow(spread(gap))
    )


async def refuse_requeue(session: Any, old: JobRun, new: JobRun) -> None:
    from app.repositories.jobs import NotEligibleError

    del session, new
    log.info("sync.requeue_refused", job_run_id=str(old.id), kind=JobKind.LISTING_STATUS_SYNC.value)
    raise NotEligibleError("the scheduler enqueues the next sync")
