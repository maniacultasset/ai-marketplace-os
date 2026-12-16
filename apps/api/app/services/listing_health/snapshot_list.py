"""`GET /listing-health/snapshots`: the latest read of each live or imported marketplace listing
(v2-1 T28; AC10; D18).

`page(principal, ...)` reads `ListingSnapshotRepository.list_latest` under the caller's tenant:
the newest row of each (account, SKU) first, then the filters (`marketplace_account_id`,
`in_kuinn`, `suppressed`), keyset on (account, SKU). Each item carries the row's identity,
statuses, title, price and content digest, never its raw `attributes`, `issues`, `offers` or
`changes`. The price is the marketplace's B2C offer (`app.adapters.registry.snapshot_price`), so
no marketplace field is named here (invariant 4). The Listing Health switch is checked by the
router, through `v2_feature_on`, for the caller's tenant.
"""

from __future__ import annotations

import uuid
from typing import Any, Final

from app.adapters.registry import snapshot_currency, snapshot_price
from app.core.rbac import Principal
from app.repositories.listing_health import SnapshotListRow
from app.repositories.uow import tenant_uow

__all__ = ["page"]

LISTED_STATUSES: Final = frozenset({"BUYABLE", "DISCOVERABLE"})


def item(row: SnapshotListRow) -> dict[str, Any]:
    """One `ListingSnapshotOut` body."""
    currency = snapshot_currency(row.marketplace)
    price = (
        {"amount": format(row.price, "f"), "currency": currency}
        if row.price is not None and currency is not None
        else None
    )
    return {
        "id": row.id,
        "marketplace_account_id": row.marketplace_account_id,
        "marketplace": row.marketplace,
        "seller_sku": row.seller_sku,
        "asin": row.asin,
        "listing_id": row.listing_id,
        "in_kuinn": row.listing_id is not None,
        "origin": row.origin,
        "product_type": row.product_type,
        "statuses": [s for s in row.statuses if s in LISTED_STATUSES],
        "suppressed": row.suppressed,
        "suppressed_signal": row.suppressed_signal,
        "title": row.title,
        "price": price,
        "content_digest": row.content_digest.hex(),
        "fetched_at": row.fetched_at,
    }


async def page(
    principal: Principal,
    *,
    account_id: uuid.UUID | None,
    in_kuinn: bool | None,
    suppressed: bool | None,
    after: tuple[uuid.UUID, str] | None,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    """One page of items and whether more follow (module docstring)."""
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        rows, more = await uow.listing_snapshots.list_latest(
            account_id=account_id,
            in_kuinn=in_kuinn,
            suppressed=suppressed,
            after=after,
            limit=limit,
            price_of=snapshot_price,
        )
    return [item(r) for r in rows], more
