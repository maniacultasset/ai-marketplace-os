"""The fresh read before a scan of a published Kuinn listing (P0-3; M2-02 done-when; DOC 2.11).

A `manual` or `bulk` scan of a stored snapshot whose row belongs to a Kuinn listing that is
`refreshable` (published, or blocked because the marketplace removed it; not paused, not archived)
reads the live listing again through the adapter
contract's `read_snapshot` before it is evaluated, so the scan speaks for what the marketplace
shows now and not for the last status sync. Everything else keeps today's path: a draft scan, an
imported row (no `listing_id`), any other listing, and a fix's verify scan (its own
forced `fix_verify` row is already fresh). The setting `health_scan_fresh_read_enabled` (on by
default; `app.workers.health_jobs` asks it) turns the read off without a deploy: every scan then
keeps today's path.

1. `plan_refresh(uow, snapshot_id, reason)`: read-only, inside the scan's first short
   transaction; the row's own SKU on the row's own account (a multi-SKU listing never switches
   SKU), or None for "keep today's path".
2. `refresh_snapshot(tenant_id, scan_id, plan)`: outside any transaction, one `read_snapshot`
   through the scan-lane snapshot reader (`app.workers.snapshot_reader`, the scan lane's own
   limiter buckets, so the status sync's quota is untouched; the adapter's client keeps the
   backoff and `Retry-After` rules). Then, in its own short transaction, the read goes through
   `listing_snapshots.record` with origin `scan_refresh`, and the D5 write rule decides:
   - a changed listing (content, statuses, suppression, issue codes or price) gets its own row,
     and the scan evaluates that row;
   - an unchanged listing read within `REFRESH_AFTER` (24 h) of the SKU's newest row inserts
     nothing, and the scan evaluates that newest row;
   - an unchanged listing whose newest row is older than `REFRESH_AFTER` still gets a row (the
     D5 24 h heartbeat), and the scan evaluates that row. The earlier row says the same, but its
     status data is over 24 h old, so the engine would call C01 and C02 stale (`no_data`, no hard
     gate) seconds after a good read, and the Inbox mirror would skip a row that is no longer
     the listing's latest.
   When nothing was inserted the scan's input digest stays the same as the last scan's, so the
   job's 24 h digest reuse (`store.DIGEST_REUSE_S`) copies that scan at no cost when it is
   recent enough. The digest covers the row's id and `fetched_at`, so a heartbeat row is scored
   again: at most one more paid scan per listing per day, as a listing gets at most one such row
   in 24 h.
3. It never fails the scan: a read that is `not_found`, `unsupported` or `unavailable`, an
   account that will not open, an unexpected error inside the read (an unseal, say), or a write
   that fails, leaves the scan on the stored row it was asked for (today's behaviour) and only
   says so in the log line.

**A listing the marketplace no longer has** (G5). The stored row still reads as live, so:
- when the live read finds the listing gone, C01 (live and buyable) fails, observed at that read and
  not at the old row's time, so the engine's 24-hour rule does not turn it into "unknown";
- each new scan reads again, so it stays Critical for as long as the listing is gone. Such a scan has
  a new input digest, so it is scored, never copied;
- a read that failed, or is switched off, never reads as gone: the 24-hour rule stands;
- gone means no size is found, and the listing was live before (a new listing still in process is not
  "no longer" there). The sizes decide and the parent does not, as in the status sync
  (`app.services.status_sync`), so a scan never says gone while the sync says live.
  The other sizes are read only when the row's own SKU is not found, up to the first one that is; one
  failed read among them, or no answer within `FAMILY_READ_BUDGET_S`, leaves it undecided. One missing size is named in C01's evidence and changes
  no verdict; a missing parent changes none either. A row whose own SKU is found is not gone.

**Category and brand approval** (C04). A read that found the listing also carries what the
marketplace says of its approval (`SnapshotResult.approval`), and the scan of the row it recorded
says so. A family's parent has none of its own (nobody can sell it): its first size is read for it,
within `APPROVAL_READ_BUDGET_S`. A failed read or write, or no clear answer, leaves C04 not
measured.

One structured log line per refresh, `health_scan.snapshot_read`, so prod can prove the path:
`scan_id`, `listing_id`, `requested_snapshot_id`, `snapshot_id` (the row the scan evaluates),
`outcome` (`read|not_found|unsupported|unavailable`), `write` (`inserted|skipped|failed|none`),
`content_unchanged` (the read's content digest equals the SKU's newest stored row's; None when
there was no read or no stored row), `missing` (`listing|size`, or None) and `error_code`. Ids only:
no SKU, title or marketplace text.
`content_unchanged` is about the read, not the scan: whether the scan itself was copied from an
earlier one is the job's own `health_scan.reused` line, joined on `scan_id`.

This module never imports a mutating adapter or `open_adapter` (`.importlinter`
`scan-refresh-snapshot-only`).
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Final, Literal

from mkos_schemas.codes import ErrorCode
from sqlalchemy.exc import SQLAlchemyError

from app.adapters.registry import snapshot_price
from app.adapters.snapshots import Approval
from app.core.logging import get_logger
from app.db.guard import CrossTenantQueryError
from app.repositories.uow import tenant_uow
from app.services import listing_snapshots
from app.services.listing_health.findings import BUYABLE, Missing
from app.services.listing_health.scans import refreshable
from app.workers.readers import AccountInactive, ReadFailed
from app.workers.snapshot_reader import (
    SnapshotReaderView,
    SnapshotUnsupported,
    open_snapshot_reader,
)

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "REFRESH_REASONS",
    "SCAN_REFRESH",
    "RefreshPlan",
    "Refreshed",
    "plan_refresh",
    "refresh_snapshot",
]

log = get_logger(__name__)

SCAN_REFRESH: Final = "scan_refresh"
"""The `listing_snapshots.origin` of a row a scan's fresh read wrote."""
REFRESH_REASONS: Final = frozenset({"manual", "bulk"})
PARENT: Final = "parent"
FAMILY_READ_BUDGET_S: Final[float] = 120
"""The most time the other sizes' reads may take: the scan lane reads one SKU a second, and the check
itself still has to fit in the job's 300 s."""
APPROVAL_READ_BUDGET_S: Final[float] = 45
"""The most time the read of a parent's first size may take, for its approval alone."""
LOG_EVENT: Final = "health_scan.snapshot_read"

Outcome = Literal["read", "not_found", "unsupported", "unavailable"]
Write = Literal["inserted", "skipped", "failed", "none"]


@dataclass(frozen=True, slots=True)
class RefreshPlan:
    """What to read: the stored row the scan was asked for, and its SKU on its account.

    The rest is for a SKU that is not found: `was_live` (the listing was live before),
    `size_was_live` (the SKU is one of the listing's sizes and was live before), and the listing's
    other sizes to read (none: the SKU is the whole listing). `is_parent`: the SKU is the family's
    parent, so its approval is read from a size."""

    snapshot_id: uuid.UUID
    listing_id: uuid.UUID
    account_id: uuid.UUID
    marketplace: str
    seller_sku: str
    was_live: bool = False
    size_was_live: bool = False
    other_sizes: tuple[str, ...] = ()
    is_parent: bool = False


@dataclass(frozen=True, slots=True)
class Refreshed:
    """The row the scan evaluates, what the read did (the log line's fields), what it no longer
    found (None: nothing, or not decided) and the approval it found (None: not asked)."""

    snapshot_id: uuid.UUID
    outcome: Outcome
    write: Write
    content_unchanged: bool | None = None
    error_code: ErrorCode | None = None
    missing: Missing | None = None
    approval: Approval | None = None


async def plan_refresh(
    uow: TenantUnitOfWork, snapshot_id: uuid.UUID, *, reason: str
) -> RefreshPlan | None:
    """The read a scan of `snapshot_id` makes first, or None to keep today's path (module
    docstring). Reads only."""
    if reason not in REFRESH_REASONS:
        return None
    row = await uow.listing_snapshots.get(snapshot_id)
    if row is None or row.listing_id is None:
        return None
    listing = await uow.listings.get(row.listing_id)
    if listing is None or not refreshable(listing):
        return None
    items = await uow.listing_items.for_listing(listing.id)
    own = next((i for i in items if i.seller_sku == row.seller_sku), None)
    # the items that decide, as in the status sync: the sizes, or all when there is no size
    sizes = [i for i in items if i.item_role != PARENT] or items
    own_is_parent = own is not None and own not in sizes
    row_live = BUYABLE in (row.statuses or ())
    return RefreshPlan(
        snapshot_id=row.id,
        listing_id=row.listing_id,
        account_id=row.marketplace_account_id,
        marketplace=str(row.marketplace),
        seller_sku=row.seller_sku,
        was_live=(row_live and not own_is_parent)
        or listing.live_confirmed_at is not None
        or any(i.live_confirmed_at is not None for i in sizes),
        size_was_live=own is not None
        and not own_is_parent
        and (row_live or own.live_confirmed_at is not None),
        other_sizes=tuple(i.seller_sku for i in sizes if i is not own),
        is_parent=own_is_parent,
    )


async def refresh_snapshot(
    tenant_id: uuid.UUID, scan_id: uuid.UUID, plan: RefreshPlan
) -> Refreshed:
    """Read, record, and name the row to scan (module docstring). Call it outside any
    transaction: it opens its own. Never raises for a marketplace or write failure."""
    done = await _read_and_record(tenant_id, plan)
    log.info(
        LOG_EVENT,
        scan_id=str(scan_id),
        listing_id=str(plan.listing_id),
        requested_snapshot_id=str(plan.snapshot_id),
        snapshot_id=str(done.snapshot_id),
        outcome=done.outcome,
        write=done.write,
        content_unchanged=done.content_unchanged,
        missing=(
            None
            if done.missing is None
            else "listing" if done.missing.seller_sku is None else "size"
        ),
        error_code=None if done.error_code is None else done.error_code.value,
    )
    return done


async def _find_missing(reader: SnapshotReaderView, plan: RefreshPlan) -> Missing | None:
    """The plan's SKU was not found: is the whole listing gone, or that size alone (module
    docstring)? None when the listing was never live, a read failed, the sizes are too many to read
    in time, or only the parent is missing."""
    if not plan.was_live:
        return None
    try:
        async with asyncio.timeout(FAMILY_READ_BUDGET_S):
            for sku in plan.other_sizes:
                got = await reader.read_snapshot(sku, listing_id=plan.listing_id)
                if got.outcome == "read":  # a size is there, so the listing is
                    return (
                        Missing(datetime.now(UTC), plan.seller_sku) if plan.size_was_live else None
                    )
                if got.outcome != "not_found":
                    return None
    except TimeoutError:
        return None
    return Missing(datetime.now(UTC))


async def _size_approval(reader: SnapshotReaderView, plan: RefreshPlan) -> Approval | None:
    """The approval of the parent's first size (module docstring); None when there is no size."""
    if not plan.is_parent or not plan.other_sizes:
        return None
    try:
        async with asyncio.timeout(APPROVAL_READ_BUDGET_S):
            got = await reader.read_snapshot(plan.other_sizes[0], listing_id=plan.listing_id)
    except CrossTenantQueryError:
        raise
    except Exception as exc:  # the parent's own good read stands
        log.warning("health_scan.approval_read_failed", error=type(exc).__name__)
        return "unknown"
    return got.approval or "unknown"


async def _read_and_record(tenant_id: uuid.UUID, plan: RefreshPlan) -> Refreshed:
    kept = plan.snapshot_id
    try:
        reader = await open_snapshot_reader(tenant_id, plan.account_id)
    except AccountInactive:
        return Refreshed(kept, "unavailable", "none", error_code=ErrorCode.AUTH_EXPIRED)
    except SnapshotUnsupported:
        return Refreshed(kept, "unsupported", "none")
    except ReadFailed:
        return Refreshed(kept, "unavailable", "none", error_code=ErrorCode.MARKETPLACE_UNAVAILABLE)
    try:
        got = await reader.read_snapshot(plan.seller_sku, listing_id=plan.listing_id)
        missing = await _find_missing(reader, plan) if got.outcome == "not_found" else None
        approval = got.approval
        if got.outcome == "read" and approval is None:
            approval = await _size_approval(reader, plan)
    except CrossTenantQueryError:
        raise
    except Exception as exc:  # e.g. a token unseal error: the scan still runs on the stored row
        log.warning("health_scan.snapshot_read_failed", error=type(exc).__name__)
        return Refreshed(kept, "unavailable", "none", error_code=ErrorCode.INTERNAL_ERROR)
    finally:
        await reader.aclose()
    if got.outcome != "read" or got.snapshot is None:
        return Refreshed(kept, got.outcome, "none", error_code=got.error_code, missing=missing)
    snapshot = got.snapshot
    now = datetime.now(UTC)
    try:
        async with tenant_uow(tenant_id) as uow:
            price_of = partial(snapshot_price, plan.marketplace)
            before = await uow.listing_snapshots.latest_for_skus(
                plan.account_id, [snapshot.seller_sku], price_of=price_of
            )
            prior = before.get(snapshot.seller_sku)
            unchanged = (
                None
                if prior is None
                else listing_snapshots.content_digest(snapshot) == prior.content_digest
            )
            counts = await listing_snapshots.record(
                uow,
                account_id=plan.account_id,
                marketplace=plan.marketplace,
                origin=SCAN_REFRESH,
                items=[(snapshot, plan.listing_id)],
                now=now,
            )
            after = await uow.listing_snapshots.latest_for_skus(
                plan.account_id, [snapshot.seller_sku], price_of=price_of
            )
    except CrossTenantQueryError:
        raise
    except (SQLAlchemyError, ValueError) as exc:
        log.warning("snapshot.write_failed", origin=SCAN_REFRESH, error=type(exc).__name__)
        return Refreshed(kept, "read", "failed")
    if counts.failed:
        return Refreshed(kept, "read", "failed", content_unchanged=unchanged)
    newest = after.get(snapshot.seller_sku)
    write: Write = "inserted" if counts.inserted else "skipped"
    # the SKU's newest row: the one just written, or (skipped) the stored row the read matched
    target = kept if newest is None or newest.id is None else newest.id
    return Refreshed(target, "read", write, content_unchanged=unchanged, approval=approval)
