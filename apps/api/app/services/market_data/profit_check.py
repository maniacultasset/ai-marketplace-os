"""The profit check for one price (v2-6 T34; W4-P3 PROFIT-11, tier A). It stores nothing.

- `listing_id`: the tenant's listing (another tenant's or a missing one is 404); its marketplace
  and category name the fee table.
- `marketplace` with `category`: the pair must be one the fee-table list shows (a current
  template, Q49), else 422 at `category`.

Tier A: `resolve_fees` gives no source, so the answer is `fee_source` `none` with the warning
`fees_not_set` (Q47) and every fee and every fee-dependent amount null, never 0. The only other
warning is `price_above_mrp`, which needs no fee. The formula (PROFIT-B3) and the fee-table
branch (PROFIT-B6) come with the approved fee rules.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from mkos_schemas.codes import ErrorCode

from app.core.errors import InputError, NotFoundError
from app.core.rbac import Principal
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.market_data.fee_tables import NO_FEES, known_pairs, resolve_fees

__all__ = ["profit_calculate", "profit_view"]


def _unknown(price_paise: int, mrp_paise: int | None) -> dict[str, Any]:
    warnings = ["fees_not_set"]
    if mrp_paise is not None and price_paise > mrp_paise:
        warnings.append("price_above_mrp")
    return {
        "fee_source": "none",
        "fee_table_version": None,
        "fees": None,
        "payout_paise": None,
        "profit_paise": None,
        "margin_bps": None,
        "break_even_paise": None,
        "target_price_paise": None,
        "reasons": [],
        "warnings": warnings,
    }


async def profit_view(
    uow: TenantUnitOfWork, inputs: Mapping[str, Any], now: datetime
) -> dict[str, Any]:
    """The answer for `inputs` (a validated `ProfitIn` as a dict). Reads only."""
    listing: Any | None = None
    if inputs.get("listing_id") is not None:
        listing = await uow.listings.get(uuid.UUID(str(inputs["listing_id"])))
        if listing is None:
            raise NotFoundError("listing_id")
        marketplace, category = str(listing.marketplace), str(listing.category)
    else:
        marketplace, category = str(inputs["marketplace"]), str(inputs["category"])
        if (marketplace, category) not in await known_pairs(uow):
            raise InputError(ErrorCode.VALIDATION_FAILED, "category")
    price = int(inputs["price_paise"])
    fees = await resolve_fees(
        uow,
        listing=listing,
        marketplace=marketplace,
        category=category,
        price_paise=price,
        now=now,
    )
    if fees != NO_FEES:  # PROFIT-B6 wires the formula together with the fee-table branch
        raise RuntimeError("tier A has no fee formula")
    mrp = inputs.get("mrp_paise")
    return _unknown(price, None if mrp is None else int(mrp))


async def profit_calculate(principal: Principal, inputs: Mapping[str, Any]) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        return await profit_view(uow, inputs, datetime.now(UTC))
