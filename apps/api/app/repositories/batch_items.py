"""`BatchItemRepository`: the bulk-draft items of migration 0046 (`batch_items`).

`add_many` inserts a batch's items idempotently (`ON CONFLICT DO NOTHING` on
`uq_batch_items_item`, so a resumed driver never writes a row twice); `for_batch` reads them in
`position` order, optionally in one state. app_rw may update only the progress columns and never
deletes. No caller yet: the bulk-reliability step uses it.
"""

from __future__ import annotations

import builtins
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.models.catalog_assets import BatchItem
from app.repositories.base import TenantScopedRepository

__all__ = ["BatchItemRepository"]


class BatchItemRepository(TenantScopedRepository[BatchItem]):
    model = BatchItem

    async def add_many(self, batch_id: UUID, items: Sequence[tuple[int, UUID, str]]) -> int:
        """`(position, product_id, marketplace)` per item, `queued`; returns the rows inserted
        (an item already stored is skipped)."""
        if not items:
            return 0
        rows: list[dict[str, Any]] = [
            {
                "tenant_id": self.tenant_id,
                "batch_id": batch_id,
                "position": position,
                "product_id": product_id,
                "marketplace": marketplace,
            }
            for position, product_id, marketplace in items
        ]
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("batch_items write for another tenant's unit of work")
        stmt = (
            pg_insert(BatchItem)
            .values(rows)
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "batch_id", "product_id", "marketplace"]
            )
            .returning(BatchItem.id)
        )
        return len((await self.db.execute(stmt)).all())

    async def for_batch(
        self, batch_id: UUID, *, state: str | None = None
    ) -> builtins.list[BatchItem]:
        stmt = self._select().where(BatchItem.batch_id == batch_id)
        if state is not None:
            stmt = stmt.where(BatchItem.state == state)
        stmt = stmt.order_by(BatchItem.position)
        return builtins.list((await self.db.execute(stmt)).scalars())
