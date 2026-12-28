"""The plain answer of each live listing (V2 week 2, T48): the reads around the pure rule
`listing_answer.listing_answer`.

`answers` reads for a whole page of listings in a fixed number of queries (accounts, items,
snapshots, open alerts, newest monitor rows, running reads; one more when an alert was put away),
never one per listing. Every read is of the caller's own brand (`tenant_uow`). Nothing here calls a
marketplace.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from mkos_schemas.enums import JobKind

from app.adapters.registry import snapshot_enforced, snapshot_stock
from app.core.config import get_settings
from app.core.errors import NotFoundError
from app.core.rbac import Principal
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.listing_answer import PUT_AWAY_CODES, ListingAnswer, listing_answer
from app.services.monitoring.events import BUYABLE
from app.services.monitoring.gate import monitoring_on
from app.services.monitoring.inbox import MONITOR_SOURCE, sku_from_key

if TYPE_CHECKING:
    from app.db.models.issues import ListingIssue
    from app.db.models.listings import Listing, ListingItem

__all__ = ["answers", "list_answers", "status_with_answer"]

Keyset = tuple[datetime, uuid.UUID]


async def answers(
    uow: TenantUnitOfWork, listings: Sequence[Listing], *, now: datetime | None = None
) -> dict[uuid.UUID, ListingAnswer | None]:
    """The answer of each of `listings` by its id."""
    ids = [listing.id for listing in listings]
    accounts = [i.marketplace_account_id for i in listings if i.marketplace_account_id is not None]
    items: dict[uuid.UUID, list[ListingItem]] = defaultdict(list)
    for item in await uow.listing_items.for_listings(ids):
        items[item.listing_id].append(item)
    active = await uow.marketplace_accounts.active_among(accounts)
    sides = await uow.listing_snapshots.latest_sides_of(
        accounts,
        [item.seller_sku for rows in items.values() for item in rows],
        stock_of=snapshot_stock,
        enforced_of=snapshot_enforced,
    )
    open_rows: dict[uuid.UUID, list[ListingIssue]] = defaultdict(list)
    for row in await uow.listing_issues.open_alerts_of(ids):
        open_rows[row.listing_id].append(row)
    newest: dict[uuid.UUID, list[ListingIssue]] = defaultdict(list)
    for row in await uow.listing_issues.newest_of_codes(
        ids, MONITOR_SOURCE, [code.value for code in PUT_AWAY_CODES]
    ):
        newest[row.listing_id].append(row)
    away = [row for rows in newest.values() for row in rows if row.status == "dismissed"]
    sold_at: dict[tuple[uuid.UUID, str], datetime] = {}
    if away:
        sold_at = await uow.listing_snapshots.last_on_sale(
            accounts,
            [sku for row in away if (sku := sku_from_key(row.dedupe_key)) is not None],
            sold_status=BUYABLE,
            after=min(row.last_seen_at for row in away),
        )
    reading = await uow.job_runs.live_listings(JobKind.LISTING_STATUS_SYNC, ids)
    at = now or datetime.now(UTC)
    out: dict[uuid.UUID, ListingAnswer | None] = {}
    for listing in listings:
        account = listing.marketplace_account_id
        own = items[listing.id]
        out[listing.id] = listing_answer(
            listing,
            items=own,
            sides={
                i.seller_sku: sides[(account, i.seller_sku)]
                for i in own
                if account is not None and (account, i.seller_sku) in sides
            },
            account_active=account in active,
            open_rows=open_rows[listing.id],
            newest=newest[listing.id],
            sold_at={
                i.seller_sku: sold_at[(account, i.seller_sku)]
                for i in own
                if account is not None and (account, i.seller_sku) in sold_at
            },
            reading=listing.id in reading,
            now=at,
        )
    return out


async def status_with_answer(
    principal: Principal, listing_id: uuid.UUID
) -> tuple[Any, ListingAnswer | None]:
    """The listing of `GET /listings/{id}/status` and its answer; None while monitoring is off for
    the brand (nothing then keeps the answer true)."""
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        listing = await uow.listings.get(listing_id)
        if listing is None:
            raise NotFoundError("listing_id")
        if listing.live_confirmed_at is None or not monitoring_on(
            principal.tenant_id, get_settings()
        ):
            return listing, None
        return listing, (await answers(uow, [listing]))[listing.id]


async def list_answers(
    principal: Principal, *, after: Keyset | None, limit: int
) -> tuple[list[dict[str, Any]], Keyset | None]:
    """One page of the listings the marketplace has shown, newest first, each with its answer, and
    the next page's cursor (None at the end)."""
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        rows, more = await uow.listings.shown_page(after=after, limit=limit)
        titles = await uow.products.titles([row.product_id for row in rows])
        said = await answers(uow, rows)
    data = [
        {
            "listing_id": row.id,
            "product_id": row.product_id,
            "product_title": titles.get(row.product_id),
            "marketplace": row.marketplace,
            "answer": said[row.id],
        }
        for row in rows
    ]
    return data, (rows[-1].created_at, rows[-1].id) if more and rows else None
