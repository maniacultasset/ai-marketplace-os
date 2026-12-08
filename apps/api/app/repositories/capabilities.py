"""`CapabilityRepository`: the current API capability matrix of one marketplace (migration 0046,
`marketplace_capabilities`; loaded by the `capabilities load` CLI).

A platform table (no tenant, no RLS, SELECT-only for the app roles), so this is a platform reader
like `EvaluationDefsRepository` and reads on whatever session the caller holds. `current` returns
the contract's `CapabilityRow` per capability that has a current row; a capability with none
reads as `unsupported` (fail closed, DOC:335), which `support` applies. No caller yet: the
adapter-contract step uses it.
"""

from __future__ import annotations

from typing import ClassVar

from mkos_schemas.marketplace_config import Capability, CapabilityRow, SupportLevel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.listing_health import MarketplaceCapability

__all__ = ["CapabilityRepository"]


class CapabilityRepository:
    model: ClassVar[type[MarketplaceCapability]] = MarketplaceCapability

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def current(self, marketplace: str) -> dict[str, CapabilityRow]:
        rows = (
            await self.db.execute(
                select(MarketplaceCapability)
                .where(
                    MarketplaceCapability.marketplace == marketplace,
                    MarketplaceCapability.is_current.is_(True),
                )
                .order_by(MarketplaceCapability.capability)
            )
        ).scalars()
        return {
            row.capability: CapabilityRow.model_validate(
                {
                    "capability": row.capability,
                    "access": row.access,
                    "status": row.status,
                    "fields": list(row.fields),
                    "restrictions": row.restrictions,
                    "rate_limit": row.rate_limit,
                }
            )
            for row in rows
        }

    async def support(self, marketplace: str, capability: Capability) -> SupportLevel:
        """The cell's support level; `unsupported` when no current row exists."""
        row = (await self.current(marketplace)).get(capability)
        return "unsupported" if row is None else row.status
