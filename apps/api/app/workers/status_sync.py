"""The `listing_status_sync` job body (S21 T21; DATABASE.md :764, :770, :890; PLAN D7; CP14;
DW7; invariant 1).

1. One short read transaction (`created_by` NULL for a scheduled sync, so no user GUC): the
   listing, its account and its items. A listing that is publishing, paused, archived or not
   submitted is skipped (the outcome says so; nothing is written), and so is a listing whose
   marketplace is switched off here (Flipkart with `FLIPKART_ENABLED=false`, S22 T21), or whose
   account is not `active` (revoked or `needs_reconnect`): no read, and the only write puts back
   the sync slot the enqueue cleared (`next_sync_at` NULL -> now), so the scheduler, which skips
   both, picks the listing up again once the flag is on (S22b F5) or the listing is on an active
   account (a reconnect, or a new account adopting it after a revoke).
2. Outside any transaction: one `ReaderView.get_listing` per SKU. The sync only ever holds a
   reader (`open_reader`), never a mutating adapter; a failed read raises `RetryableJobError`,
   and an account that refuses to open (it turned non-active after step 1) fails the job with
   AUTH_EXPIRED. When Amazon refuses the account (403) before it answered anything in this job,
   and the account's token is in order, the job fails with ACCOUNT_PERMISSION_DENIED and no retry, so the refusal is stored under its
   own name for `note_refused_account`; the listing keeps its state and gets its next slot, as
   after any failed read.
3. The writes happen in the wrapper's fenced terminal transaction (`persist`,
   `status_sync_outcome.apply_sync`), which re-reads the listing under its lock.

Listing snapshots (v2-1 T19; AC7; B7, D5): `with_snapshot` = `v2_feature_on(
"LISTING_HEALTH_ENABLED", <the job's tenant>)`, read once per job. Off (or a tenant outside the
pilot): the read and the writes are exactly today's. On: each read asks for the snapshot too
(the GET adds offers), and once `apply_sync` has decided (the listing is still there and
syncable), its writes are flushed and `listing_snapshots.record` runs in its own SAVEPOINT. A
database or value error there is logged `snapshot.write_failed` (job id and counts only) and
swallowed, so a snapshot never fails or changes the sync; a broken tenant guard
(`CrossTenantQueryError`) and any other error propagate.

An update of a listing that was live before is not confirmed by a buyable item alone: with the
snapshots on, the first transaction names the open accepted send, its record is read from the
object store after the reads and outside any transaction, and `apply_sync` gets the answer
(`services.update_shown`). No marketplace call is added. A first send, another marketplace and a
tenant outside the pilot read no record and settle as they always did.

A watched listing (V2 week 2, T40; `status_sync.watched`: live once, now edited, refused or
blocked) is read the same way when snapshots are on, but only to look: `apply_watch` writes the
next daily slot and the time of the read, and the snapshots are recorded with origin `monitor`.
No sync decision, no fix verify, no new issue row. Its result carries `watch: true` on every path, so
the job's end starts no resolution step (`job_hooks`), and the monitoring pass opens and closes
its own alerts from the row but starts no paid scan for it. A new marketplace error on it that
stops nothing is only a timeline event: no row is opened. With the snapshots off (the rollback of
that switch), a slot left behind is skipped with the same mark: no read, no step.

A SKU once read live that is not found, or answered with no product, is read a second time in the
same job (T41). Two equal answers are believed, and a good second read counts as the read; when the
second fails or says something else, the job is tried again and nothing is written.
That is still one look: a live listing not found stays published until a look some hours later does
not find it either (`status_sync`, "The second look").
A SKU that is not found stores no snapshot; the first read that finds it again always stores one
(`_missed_at`), also when it shows nothing new. With monitoring on, `raise_gone` opens its alert
here, on a normal and on a watched read. So does `raise_not_shown` for a size of a family that the
marketplace accepted more than a day ago and no read ever found.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection, Mapping
from datetime import UTC, datetime
from typing import Any, Final, Literal

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.publish import ListingResult
from sqlalchemy.exc import SQLAlchemyError

from app.adapters.registry import adds_sizes
from app.core.config import get_settings
from app.core.flags import marketplace_enabled, v2_feature_on
from app.core.logging import get_logger
from app.db.guard import CrossTenantQueryError
from app.repositories.listings import DbNow
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services import listing_snapshots
from app.services.listing_health import verify as verify_fix
from app.services.monitoring.gate import monitoring_on
from app.services.monitoring.inbox import ListingRef, raise_gone, raise_not_shown
from app.services.status_sync import ItemRead, watched
from app.services.status_sync_outcome import WatchMark, apply_sync, apply_watch
from app.services.update_shown import look, open_update
from app.workers.account_refused import note_refused_account, token_in_doubt
from app.workers.errors import JobFailed, RetryableJobError
from app.workers.payloads import StatusSyncPayload
from app.workers.readers import (
    AccountInactive,
    AccountRefused,
    ListingRead,
    ReaderView,
    ReadFailed,
    open_reader,
)
from app.workers.registry import JobContext, Outcome, Persist

log = get_logger(__name__)
SYNCABLE: Final = frozenset({"published", "failed"})
ACCOUNT_REFUSED: Final = "Amazon did not let Kuinn read this account."


async def run_listing_status_sync(ctx: JobContext) -> Outcome:
    payload = StatusSyncPayload.model_validate(ctx.payload)
    settings = get_settings()
    # v2-1 T19: the one switch, scoped to the job's tenant (never read directly)
    with_snapshot = v2_feature_on("LISTING_HEALTH_ENABLED", ctx.tenant_id, settings)
    async with tenant_uow(ctx.tenant_id) as uow:
        listing = await uow.listings.get(payload.listing_id)
        lived = listing is not None and watched(listing)
        watch = with_snapshot and lived
        # `watch` with the snapshots off too: the job's end must start no resolution step
        skipped: dict[str, Any] = {"skipped": True, **({"watch": True} if lived else {})}
        if (
            listing is None
            or (lived and not with_snapshot)
            or (listing.status not in SYNCABLE and not watch)
            or listing.paused_at is not None
            or listing.archived_at is not None
            or listing.marketplace_account_id is None
        ):
            return Outcome("succeeded", result=skipped)
        if not marketplace_enabled(listing.marketplace, settings):
            log.info("sync.marketplace_disabled", listing_id=str(listing.id))
            return Outcome("succeeded", result=skipped, persist=_keep_due(listing.id))
        account = listing.marketplace_account_id
        marketplace = listing.marketplace
        state = await uow.marketplace_accounts.active_by_id(account)
        if state is None or state.status != "active":
            # revoked or needs_reconnect: no read; the slot stays due for when the listing is
            # on an active account again (a reconnect, or a new account adopting it)
            log.info("sync.account_not_active", listing_id=str(listing.id))
            return Outcome("succeeded", result=skipped, persist=_keep_due(listing.id))
        mark = WatchMark.of(listing) if watch else None
        rows = await uow.listing_items.for_listing(listing.id)
        items = [
            (row.seller_sku, row.item_role == "parent", row.live_confirmed_at is not None)
            for row in rows
        ]
        missed_at = {
            row.seller_sku: at
            for row in rows
            if (at := _missed_at(row, listing.last_published_at)) is not None
        }
        compares = with_snapshot and marketplace == "amazon" and not watch
        update = await open_update(uow, listing) if compares else None
    if not items:
        return Outcome(
            "succeeded", result=skipped, persist=_next_look(payload.listing_id) if watch else None
        )
    try:
        reader = await open_reader(ctx.tenant_id, account)
    except AccountInactive:
        raise JobFailed(auth_expired_report()) from None
    except ReadFailed:
        raise RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE) from None
    reads: list[ItemRead] = []
    answered = ctx.attempt > 1  # an earlier attempt may have had an answer
    try:
        for sku, parent, once_live in items:
            try:
                got = await _read(reader, sku, payload.listing_id, with_snapshot)
                answered = True
                absent = _absent(got) if once_live else None
                if absent is not None:  # T41: one such answer can be a slip of the marketplace
                    got = await _read(reader, sku, payload.listing_id, with_snapshot)
                    if _absent(got) not in (None, absent):
                        raise ReadFailed("two different answers")
            except AccountRefused:
                if answered or marketplace != "amazon" or await token_in_doubt(ctx, account):
                    raise RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE) from None
                await note_refused_account(ctx, account, marketplace, listing_id=payload.listing_id)
                raise JobFailed(account_refused_report(), alert=True) from None
            except ReadFailed:
                raise RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE) from None
            reads.append(
                ItemRead(
                    seller_sku=sku,
                    state=None if got is None else _state(got.marketplace_state),
                    external_id=None if got is None else got.external_id,
                    parent=parent,
                    errors=() if got is None else tuple(_read_errors(got)),
                    fields=() if got is None else tuple(f.field for f in got.fields),
                    not_buyable=bool(getattr(got, "not_buyable", False)),
                    product_type=getattr(got, "product_type", None),
                    snapshot=getattr(got, "snapshot", None) if with_snapshot else None,
                )
            )
    finally:
        await reader.aclose()
    fetched_at = datetime.now(UTC)
    seen = await look(marketplace, update, reads) if compares else None

    async def persist(uow: TenantUnitOfWork) -> None:
        if mark is not None:
            save = await apply_watch(uow, payload.listing_id, mark, reads, job_id=ctx.job_run_id)
        else:
            done = await apply_sync(uow, ctx.job_run_id, payload.listing_id, reads, look=seen)
            save = done is not None
        if with_snapshot and save:
            await _record_snapshots(
                uow,
                ctx.job_run_id,
                account_id=account,
                marketplace=marketplace,
                listing_id=payload.listing_id,
                reads=reads,
                fetched_at=fetched_at,
                missed_at=missed_at,
                watch=watch,
            )
        missing = frozenset(r.seller_sku for r in reads if r.state is None and not r.parent)
        if save and missing and marketplace == "amazon" and monitoring_on(ctx.tenant_id, settings):
            await _tell_gone(
                uow,
                ctx.job_run_id,
                listing=ListingRef(payload.listing_id, marketplace),
                account_id=account,
                missing=missing,
            )

    log.info(
        "sync.read",
        job_run_id=str(ctx.job_run_id),
        skus=len(reads),
        reason=payload.reason,
        watch=watch,
    )
    result = {"skus": len(reads), **({"watch": True} if watch else {})}
    return Outcome("succeeded", result=result, persist=persist)


async def _read(
    reader: ReaderView, sku: str, listing_id: uuid.UUID, with_snapshot: bool
) -> ListingResult | None:
    if with_snapshot:
        return await reader.get_listing(sku, listing_id=listing_id, with_snapshot=True)
    return await reader.get_listing(sku, listing_id=listing_id)


def _absent(got: ListingResult | None) -> Literal["not_found", "empty"] | None:
    """Does this read say that the marketplace no longer has the item? `not_found`, or `empty`: an
    answer that names no product (Amazon's empty `summaries`). None for any other read."""
    if got is None:
        return "not_found"
    if got.external_id is None and _state(got.marketplace_state) != "live":
        return "empty"
    return None


def _missed_at(item: Any, sent_at: datetime | None) -> datetime | None:
    """When the marketplace stopped showing an item that was live, from its stored state: `removed`,
    or `processing` since a read (a size missed twice beside a live one). An item that only waits
    since the last send was not missed. None for any other."""
    if item.live_confirmed_at is None or item.state_changed_at is None:
        return None
    at: datetime = item.state_changed_at
    if item.marketplace_state == "removed":
        return at
    if item.marketplace_state == "processing" and (sent_at is None or at > sent_at):
        return at
    return None


async def _record_snapshots(
    uow: TenantUnitOfWork,
    job_run_id: uuid.UUID,
    *,
    account_id: uuid.UUID,
    marketplace: str,
    listing_id: uuid.UUID,
    reads: list[ItemRead],
    fetched_at: datetime,
    missed_at: Mapping[str, datetime],
    watch: bool = False,
) -> None:
    """v2-1 T19 (B7): the reads' snapshots, after the sync's own writes. Those are flushed
    first, so their failure stays the sync's; the snapshot write then runs in a SAVEPOINT, and a
    database or value error inside it is logged and swallowed (module docstring). A watched
    read (T40) has no fix to verify: a verify can start a paid scan."""
    items = [(r.snapshot, listing_id) for r in reads if r.snapshot is not None]
    if not items:
        return
    await uow.session.flush()
    try:
        async with uow.session.begin_nested():
            # v2-5 T30: a published fix's SKU is recorded by the verify hook instead (forced,
            # origin `fix_verify`), so each SKU has one row per sync
            mine: Collection[str] = ()
            if not watch:
                mine = await verify_fix.on_sync(
                    uow,
                    listing_id=listing_id,
                    account_id=account_id,
                    marketplace=marketplace,
                    items=items,
                    now=fetched_at,
                )
            rest = [item for item in items if item[0].seller_sku not in mine]
            counts = await listing_snapshots.record(
                uow,
                account_id=account_id,
                marketplace=marketplace,
                origin="monitor" if watch else "status_sync",
                items=rest,
                now=fetched_at,
                missed_at=missed_at,
            )
    except CrossTenantQueryError:
        raise
    except (SQLAlchemyError, ValueError) as exc:
        log.warning(
            "snapshot.write_failed",
            job_run_id=str(job_run_id),
            skus=len(items),
            error=type(exc).__name__,
        )
        return
    log.info(
        "sync.snapshots",
        job_run_id=str(job_run_id),
        inserted=counts.inserted,
        skipped=counts.skipped,
        failed=counts.failed,
    )


async def _tell_gone(
    uow: TenantUnitOfWork,
    job_run_id: uuid.UUID,
    *,
    listing: ListingRef,
    account_id: uuid.UUID,
    missing: frozenset[str],
) -> None:
    """V2 week 2 T41: the alerts of the SKUs this read did not find, in their own savepoint after
    the sync's writes: a database or value error inside it is logged and never costs the read."""
    await uow.session.flush()
    try:
        async with uow.session.begin_nested():
            told = await raise_gone(
                uow, listing=listing, account_id=account_id, missing=missing, job_id=job_run_id
            )
            if adds_sizes(listing.marketplace):
                told += await raise_not_shown(
                    uow, listing=listing, account_id=account_id, missing=missing, job_id=job_run_id
                )
    except CrossTenantQueryError:
        raise
    except (SQLAlchemyError, ValueError) as exc:
        log.warning("sync.gone_alert_failed", job_run_id=str(job_run_id), error=type(exc).__name__)
        return
    log.info("sync.not_found", job_run_id=str(job_run_id), skus=len(missing), alerts=told)


def _read_errors(got: Any) -> list[ErrorItem]:
    """SI4 A16: the issues a read carried (an adapter maps them through its error map). A real
    reader returns every issue (`ListingRead.errors`, round 3 F2), so a second ERROR on one
    path is its own item; a plain `ListingResult` gives its per-path field errors. A WARNING
    item opens a warning row, which never blocks (the shared blocking rule)."""
    if isinstance(got, ListingRead):
        return list(got.errors)
    return [f.error for f in got.fields if f.error is not None]


def auth_expired_report() -> ErrorReport:
    return _account_report(ErrorCode.AUTH_EXPIRED, "The marketplace account must reconnect.")


def account_refused_report() -> ErrorReport:
    return _account_report(ErrorCode.ACCOUNT_PERMISSION_DENIED, ACCOUNT_REFUSED)


def _account_report(code: ErrorCode, message: str) -> ErrorReport:
    return ErrorReport(
        status="failed",
        error_code=code,
        retryable=False,
        errors=[
            ErrorItem(
                field="listing",
                error_code=code,
                message=message,
                source=ErrorSource.SYSTEM,
                retryable=False,
            )
        ],
    )


def _keep_due(listing_id: uuid.UUID) -> Persist:
    """The skip's write: a refresh-status or a scheduler enqueue cleared `next_sync_at`; put the
    slot back (due now) under the listing lock, unless something rescheduled it meanwhile."""

    async def persist(uow: TenantUnitOfWork) -> None:
        listing = await uow.listings.get_for_update(listing_id)
        if (
            listing is None
            or listing.next_sync_at is not None
            or not (listing.status in SYNCABLE or watched(listing))
            or listing.paused_at is not None
            or listing.archived_at is not None
        ):
            return
        await uow.listings.set_columns(listing_id, next_sync_at=DbNow())

    return persist


def _next_look(listing_id: uuid.UUID) -> Persist:
    """T40: a watched listing with nothing to read gets its next daily slot, and nothing else."""

    async def persist(uow: TenantUnitOfWork) -> None:
        await apply_watch(uow, listing_id, None)

    return persist


def _state(value: object) -> str:
    """A listing-level read state as an item state: an item with failing attributes
    (`partially_live`) is not confirmed live and stays `processing`. V2 T44: when the reader
    also says `not_buyable`, `sync_decision` reads that pair as a field error (`field_error`)."""
    text = str(getattr(value, "value", value) or "processing")
    return "processing" if text == "partially_live" else text
