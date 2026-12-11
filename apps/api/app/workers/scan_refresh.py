"""The fresh read before a scan of a published Kuinn listing (P0-3; M2-02 done-when; DOC 2.11).

A `manual` or `bulk` scan of a stored snapshot whose row belongs to a Kuinn listing that is
`published` (not paused, not archived) reads the live listing again through the adapter
contract's `read_snapshot` before it is evaluated, so the scan speaks for what the marketplace
shows now and not for the last status sync. Everything else keeps today's path: a draft scan, an
imported row (no `listing_id`), a listing that is not published, and a fix's verify scan (its own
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
     D5 24 h heartbeat), but the scan keeps evaluating the earlier row, whose observation is
     identical. The scan's input digest covers the row's id and `fetched_at`, so scanning the
     heartbeat row would change the digest and pay for a scan of unchanged content.
   In both unchanged cases the scan's input digest stays the same as the last scan's, so the
   job's 24 h digest reuse (`store.DIGEST_REUSE_S`) copies that scan at no cost when it is
   recent enough.
3. It never fails the scan: a read that is `not_found`, `unsupported` or `unavailable`, an
   account that will not open, an unexpected error inside the read (an unseal, say), or a write
   that fails, leaves the scan on the stored row it was asked for (today's behaviour) and only
   says so in the log line.

One structured log line per refresh, `health_scan.snapshot_read`, so prod can prove the path:
`scan_id`, `listing_id`, `requested_snapshot_id`, `snapshot_id` (the row the scan evaluates),
`outcome` (`read|not_found|unsupported|unavailable`), `write` (`inserted|skipped|failed|none`),
`content_unchanged` (the read's content digest equals the SKU's newest stored row's; None when
there was no read or no stored row) and `error_code`. Ids only: no SKU, title or marketplace text.
`content_unchanged` is about the read, not the scan: whether the scan itself was copied from an
earlier one is the job's own `health_scan.reused` line, joined on `scan_id`.

This module never imports a mutating adapter or `open_adapter` (`.importlinter`
`scan-refresh-snapshot-only`).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import TYPE_CHECKING, Final, Literal

from mkos_schemas.codes import ErrorCode
from sqlalchemy.exc import SQLAlchemyError

from app.adapters.registry import snapshot_price
from app.core.logging import get_logger
from app.db.guard import CrossTenantQueryError
from app.repositories.uow import tenant_uow
from app.services import listing_snapshots
from app.workers.readers import AccountInactive, ReadFailed
from app.workers.snapshot_reader import SnapshotUnsupported, open_snapshot_reader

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
PUBLISHED: Final = "published"
LOG_EVENT: Final = "health_scan.snapshot_read"

Outcome = Literal["read", "not_found", "unsupported", "unavailable"]
Write = Literal["inserted", "skipped", "failed", "none"]


@dataclass(frozen=True, slots=True)
class RefreshPlan:
    """What to read: the stored row the scan was asked for, and its SKU on its account."""

    snapshot_id: uuid.UUID
    listing_id: uuid.UUID
    account_id: uuid.UUID
    marketplace: str
    seller_sku: str


@dataclass(frozen=True, slots=True)
class Refreshed:
    """The row the scan evaluates, and what the read did (the log line's fields)."""

    snapshot_id: uuid.UUID
    outcome: Outcome
    write: Write
    content_unchanged: bool | None = None
    error_code: ErrorCode | None = None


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
    if (
        listing is None
        or listing.status != PUBLISHED
        or listing.paused_at is not None
        or listing.archived_at is not None
    ):
        return None
    return RefreshPlan(
        snapshot_id=row.id,
        listing_id=row.listing_id,
        account_id=row.marketplace_account_id,
        marketplace=str(row.marketplace),
        seller_sku=row.seller_sku,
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
        error_code=None if done.error_code is None else done.error_code.value,
    )
    return done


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
    except CrossTenantQueryError:
        raise
    except Exception as exc:  # e.g. a token unseal error: the scan still runs on the stored row
        log.warning("health_scan.snapshot_read_failed", error=type(exc).__name__)
        return Refreshed(kept, "unavailable", "none", error_code=ErrorCode.INTERNAL_ERROR)
    finally:
        await reader.aclose()
    if got.outcome != "read" or got.snapshot is None:
        return Refreshed(kept, got.outcome, "none", error_code=got.error_code)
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
            # only the D5 age rule would insert: the observation equals the prior row's
            heartbeat = prior is not None and not listing_snapshots.should_insert(
                snapshot, prior, prior.fetched_at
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
    if heartbeat and prior is not None and prior.id is not None:
        # a heartbeat row (or a skip): scan the earlier, identical row so digest reuse holds
        target = prior.id
    else:
        # the SKU's newest row: the one just written, or (skipped) the stored row the read matched
        target = kept if newest is None or newest.id is None else newest.id
    return Refreshed(target, "read", write, content_unchanged=unchanged)
