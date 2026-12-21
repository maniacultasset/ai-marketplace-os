"""A brand's own fee tables (v2-6 T21; W4-P3 PROFIT-08 and PROFIT-10). Kuinn seeds no fee, rate or
GST value: a pair the brand has not entered reads `not_set`, and no fee is ever read as 0.

- `fee_table_id(tenant, marketplace, category)`: the table's id, a uuid5 over `FEE_TABLE_NS` and
  `"<tenant>:<marketplace>:<category>"`. The same before and after the first save, so an unset
  pair already has the id its first save will store. Fixed: changing the namespace or the key
  text would orphan every stored table.
- `fee_table_etag(id, version)`: `uuid5(id, str(version))`, the `If-Match` of the update (B10).
  Version 0 is the unset pair. A uuid5 cannot be inverted, so the update recomputes it from the
  stored version (PROFIT-B5).
- `list_tables(uow, tenant_id)`: one entry per pair. The pairs are every current
  `category_templates` row (Q49: the category key is the template category, the v2-7 registry
  later) whose marketplace is a `Marketplace` value and whose category is a slug, plus any stored
  table whose template is no longer current, so a saved table never drops out of the list.
- `resolve_fees(...)`: where a price's fees come from. Tier A: always `none` (no source), whatever
  is stored. The fee-table branch comes with the approved fee rules (PROFIT-B6), the Amazon
  estimate after Q42.
- `known_pairs(uow)`: the pairs the list shows before any save; the calculate refuses a pair
  outside it (422), so the list and the calculate agree.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from mkos_schemas.enums import Marketplace

from app.core.rbac import Principal
from app.repositories.uow import TenantUnitOfWork, tenant_uow

__all__ = [
    "FEE_TABLE_NS",
    "NO_FEES",
    "FeeResolution",
    "fee_table_etag",
    "fee_table_id",
    "fee_tables_list",
    "known_pairs",
    "list_tables",
    "resolve_fees",
]

FEE_TABLE_NS: Final = uuid.UUID("3e9b6f0a-5c1d-4f7e-8a24-6b0d9c2e1f57")
"""The namespace of `fee_table_id`. Never change it: stored tables carry ids made from it."""

_MARKETPLACES: Final = frozenset(m.value for m in Marketplace)
_SLUG: Final = re.compile(r"^[a-z0-9_]{2,64}$")  # mkos_schemas.base.Slug, the 0051 CHECK

Pair = tuple[str, str]


def fee_table_id(tenant_id: uuid.UUID, marketplace: str, category: str) -> uuid.UUID:
    return uuid.uuid5(FEE_TABLE_NS, f"{tenant_id}:{Marketplace(marketplace).value}:{category}")


def fee_table_etag(table_id: uuid.UUID, version: int) -> uuid.UUID:
    return uuid.uuid5(table_id, str(version))


async def known_pairs(uow: TenantUnitOfWork) -> set[Pair]:
    """Every (marketplace, category) of a current template a fee table can hold."""
    return {
        (m.marketplace, m.category)
        for m in await uow.templates.current_mappings()
        if m.marketplace in _MARKETPLACES and _SLUG.fullmatch(m.category)
    }


def _entry(tenant_id: uuid.UUID, pair: Pair, row: Any | None) -> dict[str, Any]:
    marketplace, category = pair
    table_id = fee_table_id(tenant_id, marketplace, category)
    version = 0 if row is None else int(row.version)
    return {
        "id": table_id,
        "marketplace": marketplace,
        "category": category,
        "source": "not_set" if row is None else "seller",
        "version": version,
        "etag": fee_table_etag(table_id, version),
        "rules": None if row is None else row.rules,
    }


async def list_tables(uow: TenantUnitOfWork, tenant_id: uuid.UUID) -> list[dict[str, Any]]:
    """The brand's fee tables by marketplace then category (module docstring). Reads only."""
    stored: Mapping[Pair, Any] = {
        (str(r.marketplace), str(r.category)): r for r in await uow.fee_tables.list_for_tenant()
    }
    pairs = sorted(await known_pairs(uow) | set(stored))
    return [_entry(tenant_id, pair, stored.get(pair)) for pair in pairs]


async def fee_tables_list(principal: Principal) -> list[dict[str, Any]]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        return await list_tables(uow, principal.tenant_id)


@dataclass(frozen=True, slots=True)
class FeeResolution:
    """Where a price's fees come from. `none`: no source, so every fee is unknown."""

    source: Literal["amazon_estimate", "fee_table", "none"]
    rules: Mapping[str, Any] | None = None
    version: int | None = None


NO_FEES: Final = FeeResolution(source="none")


async def resolve_fees(
    uow: TenantUnitOfWork,
    *,
    listing: Any | None,
    marketplace: str,
    category: str,
    price_paise: int,
    now: datetime,
) -> FeeResolution:
    """Tier A (PROFIT-10): no fee source yet, whatever is stored. Reads nothing. PROFIT-B6 adds
    the fee-table branch behind this one signature; until then a fee is unknown, never 0."""
    return NO_FEES
