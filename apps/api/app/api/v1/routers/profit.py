"""Profit routes (v2-6; W4-P3 tier A): the profit check for a price and the brand's own fee
tables. The calculate and the list answer 501 `NOT_IMPLEMENTED` unless `PROFIT_ENABLED` is on for
the caller's tenant (its own switch, alone, Q46), asked through `v2_feature_on` only. The fee-table
update stays a 501 stub whatever the switch says, after the role and body checks, until the fee
rules are approved (PROFIT-B5).

- `POST /profit/calculate`: fees, payout and profit for one price (stores nothing). Tier A: no
  fee source yet, so `fee_source` `none`, warning `fees_not_set`, every fee amount null.
- `GET /profit/fee-tables`: the brand's fee tables, one per marketplace and category; tier A reads
  every pair `not_set`, version 0, with its `etag`.
- `PATCH /profit/fee-tables/{fee_table_id}` (If-Match): replace one table's rules (the edge
  allows no PUT, so the body is the whole rules).
Routes import no `sqlalchemy` or `app.db`; domain errors render through the shared handlers.
"""

from __future__ import annotations

from typing import Annotated, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends

from app.api.errors import NotImplementedYet
from app.api.v1.deps import IfMatch, get_current_principal
from app.api.v1.schemas.profit import FeeTableIn, FeeTableListOut, ProfitIn, ProfitOut
from app.api.v1.surface import OPS, route, stub
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.rbac import Principal
from app.services.market_data import fee_tables, profit_check

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


@route(router, OPS["profit_calculate"])
async def profit_calculate(body: ProfitIn, principal: CurrentPrincipal) -> ProfitOut:
    """Fees, payout, profit and margin for a price, for a listing or a marketplace and category
    (v2-6). Nothing is stored. Until a fee table is entered every fee reads unknown: `fee_source`
    `none`, warning `fees_not_set`, and every fee and amount that needs a fee is null."""
    if not v2_feature_on("PROFIT_ENABLED", principal.tenant_id, get_settings()):
        raise NotImplementedYet("profit_calculate")
    out = await profit_check.profit_calculate(principal, body.model_dump())
    return ProfitOut.model_validate(out)


@route(router, OPS["profit_fee_tables_list"])
async def profit_fee_tables_list(principal: CurrentPrincipal) -> FeeTableListOut:
    """The brand's fee tables (v2-6): one per marketplace and category, `not_set` (version 0, no
    rules) until the brand enters its own. Kuinn seeds no fee or rate."""
    if not v2_feature_on("PROFIT_ENABLED", principal.tenant_id, get_settings()):
        raise NotImplementedYet("profit_fee_tables_list")
    return FeeTableListOut.model_validate({"data": await fee_tables.fee_tables_list(principal)})


@route(router, OPS["profit_fee_tables_update"])
@stub
async def profit_fee_tables_update(
    fee_table_id: UUID, body: FeeTableIn, if_match: IfMatch
) -> NoReturn:
    """Replace the brand's own rules for one fee table (v2-6). `If-Match` is the table's `etag`."""
    raise NotImplementedYet("profit_fee_tables_update")
