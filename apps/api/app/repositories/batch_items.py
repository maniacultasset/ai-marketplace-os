"""`BatchItemRepository`: the bulk-draft items of migration 0046 (`batch_items`).

`add_many` inserts a batch's items idempotently (`ON CONFLICT DO NOTHING` on any unique key:
the item or its position, so a resumed driver never writes a row twice), `INSERT_CHUNK` rows per
statement (20,000 rows of 5 binds would pass the driver's 65,535-parameter limit); `for_batch`
reads them in `position` order, optionally in one state. app_rw may update only the progress
columns and never deletes.

Week 1 item 5 (bulk reliability) adds the row moves, each a fenced UPDATE that names the state it
leaves, so a move that lost a race changes nothing and returns False:

- `claim`: `queued` -> `drafting` (one more try, the job and the listing), in the transaction that
  writes the job;
- `skip`: `queued` -> `skipped` with the reason;
- `finish`: `drafting` -> its end (or back to `queued` for a retry), fenced on the row's job, with
  the job's `agent_runs` cost added; `drafted` is never left;
- `requeue_failed`: every `failed` row back to `queued` ("retry failed only").

`due_batches(session, now)` is the reaper's cross-tenant read (`platform_scope()` only): the
batches holding a row whose retry time has come. It selects columns, never the entity, as the
read roles have no SELECT on `message`.
"""

from __future__ import annotations

import builtins
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.models.catalog import Product
from app.db.models.catalog_assets import BatchItem
from app.db.models.runs import AgentRun
from app.repositories.base import TenantScopedRepository

__all__ = ["INSERT_CHUNK", "BatchItemRepository", "ItemCounts", "due_batches"]

INSERT_CHUNK: Final = 1000


@dataclass(frozen=True, slots=True)
class ItemCounts:
    """A batch's rows by state (every state a key), their summed cost, and whether a queued row
    waits for a retry (`next_attempt_at` set)."""

    by_state: dict[str, int]
    cost_usd: Decimal
    retry_pending: bool

    @property
    def total(self) -> int:
        return sum(self.by_state.values())


class BatchItemRepository(TenantScopedRepository[BatchItem]):
    model = BatchItem

    def _own_session(self) -> None:
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("batch_items write for another tenant's unit of work")

    async def add_many(self, batch_id: UUID, items: Sequence[tuple[int, UUID, str]]) -> int:
        """`(position, product_id, marketplace)` per item, `queued`; returns the rows inserted
        (an item already stored is skipped)."""
        if not items:
            return 0
        self._own_session()
        inserted = 0
        for start in range(0, len(items), INSERT_CHUNK):
            rows: list[dict[str, Any]] = [
                {
                    "tenant_id": self.tenant_id,
                    "batch_id": batch_id,
                    "position": position,
                    "product_id": product_id,
                    "marketplace": marketplace,
                }
                for position, product_id, marketplace in items[start : start + INSERT_CHUNK]
            ]
            stmt = (
                pg_insert(BatchItem)
                .values(rows)
                # any unique conflict (the item or its position): a concurrent first run of the
                # same batch already wrote the rows
                .on_conflict_do_nothing()
                .returning(BatchItem.id)
            )
            inserted += len((await self.db.execute(stmt)).all())
        return inserted

    async def for_batch(
        self, batch_id: UUID, *, state: str | None = None
    ) -> builtins.list[BatchItem]:
        stmt = self._select().where(BatchItem.batch_id == batch_id)
        if state is not None:
            stmt = stmt.where(BatchItem.state == state)
        stmt = stmt.order_by(BatchItem.position)
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def has_items(self, batch_id: UUID) -> bool:
        stmt = self._select().where(BatchItem.batch_id == batch_id).limit(1)
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def due(self, batch_id: UUID, now: datetime) -> builtins.list[BatchItem]:
        """The rows a driver sends now, in `position` order: `queued`, with no retry time or one
        that has come (`ix_batch_items_state`)."""
        stmt = (
            self._select()
            .where(
                BatchItem.batch_id == batch_id,
                BatchItem.state == "queued",
                or_(BatchItem.next_attempt_at.is_(None), BatchItem.next_attempt_at <= now),
            )
            .order_by(BatchItem.position)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def lock_queued(self, ids: Sequence[UUID]) -> dict[UUID, BatchItem]:
        """The rows of `ids` still `queued`, locked `FOR UPDATE` in id order."""
        if not ids:
            return {}
        stmt = (
            self._select()
            .where(BatchItem.id.in_(sorted(set(ids))), BatchItem.state == "queued")
            .order_by(BatchItem.id)
            .with_for_update()
        )
        rows = (
            await self.db.execute(stmt, execution_options={"populate_existing": True})
        ).scalars()
        return {row.id: row for row in rows}

    async def _move(self, item_id: UUID, where: list[Any], values: dict[str, Any]) -> bool:
        self._own_session()
        stmt = self._scoped_write(
            update(BatchItem)
            .where(BatchItem.id == item_id, self._tenant_criterion(include_platform=False), *where)
            .values(**values)
        ).returning(BatchItem.id)
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def claim(self, item_id: UUID, job_id: UUID, listing_id: UUID) -> bool:
        """`queued` -> `drafting`: one more try, sent as `job_id` for `listing_id`. The last
        error is cleared (`error_code`, `retryable` and `message` go together)."""
        return await self._move(
            item_id,
            [BatchItem.state == "queued"],
            {
                "state": "drafting",
                "attempts": BatchItem.attempts + 1,
                "job_run_id": job_id,
                "listing_id": listing_id,
                "next_attempt_at": None,
                "error_code": None,
                "retryable": None,
                "message": None,
            },
        )

    async def skip(
        self, item_id: UUID, reason: str, now: datetime, listing_id: UUID | None = None
    ) -> bool:
        values: dict[str, Any] = {
            "state": "skipped",
            "skip_reason": reason,
            "next_attempt_at": None,
            "finished_at": now,
        }
        if listing_id is not None:
            values["listing_id"] = listing_id
        return await self._move(item_id, [BatchItem.state == "queued"], values)

    async def for_job(self, job_id: UUID) -> BatchItem | None:
        """The `drafting` row a job was sent for, locked (`ix_batch_items_job`)."""
        stmt = (
            self._select()
            .where(BatchItem.job_run_id == job_id, BatchItem.state == "drafting")
            .with_for_update()
        )
        return (
            await self.db.execute(stmt, execution_options={"populate_existing": True})
        ).scalar_one_or_none()

    async def finish(
        self,
        item_id: UUID,
        job_id: UUID,
        *,
        state: str,
        now: datetime,
        cost_usd: Decimal,
        error_code: str | None = None,
        retryable: bool | None = None,
        message: str | None = None,
        skip_reason: str | None = None,
        next_attempt_at: datetime | None = None,
    ) -> bool:
        """`drafting` -> `state`, fenced on the row's job; `cost_usd` is added to the row's."""
        if state not in ("queued", "drafted", "failed", "skipped"):
            raise ValueError(f"a drafting row cannot end {state!r}")
        values: dict[str, Any] = {
            "state": state,
            "error_code": error_code,
            "retryable": retryable,
            "message": message,
            "skip_reason": skip_reason,
            "next_attempt_at": next_attempt_at,
            "finished_at": None if state == "queued" else now,
            "cost_usd": BatchItem.cost_usd + cost_usd,
        }
        return await self._move(
            item_id,
            [BatchItem.state == "drafting", BatchItem.job_run_id == job_id],
            values,
        )

    async def park(self, batch_id: UUID, ids: Sequence[UUID] | None = None) -> int:
        """Clear the retry time of `queued` rows (`ids`, or every one of the batch): a run that
        stopped (the budget, the AI pause, no requester) leaves them unsent instead of due, so
        the reaper's sweep does not restart it every minute. "Retry" sends them later."""
        self._own_session()
        where = [
            BatchItem.batch_id == batch_id,
            self._tenant_criterion(include_platform=False),
            BatchItem.state == "queued",
            BatchItem.next_attempt_at.is_not(None),
        ]
        if ids is not None:
            if not ids:
                return 0
            where.append(BatchItem.id.in_(list(ids)))
        stmt = self._scoped_write(
            update(BatchItem).where(*where).values(next_attempt_at=None)
        ).returning(BatchItem.id)
        return len((await self.db.execute(stmt)).all())

    async def drafting(self, batch_id: UUID) -> builtins.list[BatchItem]:
        return await self.for_batch(batch_id, state="drafting")

    async def requeue_failed(self, batch_id: UUID) -> int:
        """Every `failed` row back to `queued` with no retry time ("retry failed only"); the last
        error stays on the row until its next try clears it."""
        self._own_session()
        stmt = self._scoped_write(
            update(BatchItem)
            .where(
                BatchItem.batch_id == batch_id,
                self._tenant_criterion(include_platform=False),
                BatchItem.state == "failed",
            )
            .values(state="queued", finished_at=None, next_attempt_at=None)
        ).returning(BatchItem.id)
        return len((await self.db.execute(stmt)).all())

    async def counts(self, batch_id: UUID) -> ItemCounts:
        stmt = (
            self._select()
            .where(BatchItem.batch_id == batch_id)
            .with_only_columns(
                BatchItem.state,
                func.count(),
                func.coalesce(func.sum(BatchItem.cost_usd), 0),
                func.count(BatchItem.next_attempt_at),
            )
            .group_by(BatchItem.state)
        )
        by_state = {"queued": 0, "drafting": 0, "drafted": 0, "failed": 0, "skipped": 0}
        cost = Decimal(0)
        pending = False
        for state, n, summed, retries in (await self.db.execute(stmt)).all():
            by_state[str(state)] = int(n)
            cost += Decimal(summed)
            pending = pending or (state == "queued" and int(retries) > 0)
        return ItemCounts(by_state=by_state, cost_usd=cost, retry_pending=pending)

    async def position_of(self, batch_id: UUID, item_id: UUID) -> int | None:
        """The position of one row of the batch (a failed-rows page's cursor), or None."""
        stmt = (
            self._select()
            .where(BatchItem.batch_id == batch_id, BatchItem.id == item_id)
            .with_only_columns(BatchItem.position)
        )
        found: int | None = (await self.db.execute(stmt)).scalar_one_or_none()
        return found

    async def job_cost(self, job_id: UUID) -> Decimal:
        """The summed `agent_runs.cost_usd` of one job (DOC:305; `agent_runs.job_id`)."""
        stmt = self._scoped_read(
            select(func.coalesce(func.sum(AgentRun.cost_usd), 0)).where(
                self._criterion_for(AgentRun), AgentRun.job_id == job_id
            )
        )
        return Decimal((await self.db.execute(stmt)).scalar_one())

    async def failed_rows(
        self, batch_id: UUID, *, after: int = -1, limit: int = 200
    ) -> builtins.list[tuple[BatchItem, str | None]]:
        """The `failed` rows past `position` `after`, in order, each with its product's SKU."""
        stmt = self._scoped_read(
            select(BatchItem, Product.sku)
            .outerjoin(
                Product,
                (Product.id == BatchItem.product_id) & (Product.tenant_id == BatchItem.tenant_id),
            )
            .where(
                self._criterion_for(BatchItem),
                self._criterion_for(Product),
                BatchItem.batch_id == batch_id,
                BatchItem.state == "failed",
                BatchItem.position > after,
            )
            .order_by(BatchItem.position)
            .limit(limit)
        )
        return [(row[0], row[1]) for row in (await self.db.execute(stmt)).all()]


async def due_batches(session: Any, now: datetime, *, limit: int = 200) -> list[tuple[UUID, UUID]]:
    """`(tenant_id, batch_id)` of every batch with a `queued` row whose retry time has come
    (`ix_batch_items_retry`). Cross-tenant: only in `platform_scope()` (the reaper)."""
    stmt = (
        select(BatchItem.tenant_id, BatchItem.batch_id)
        .where(
            BatchItem.state == "queued",
            BatchItem.next_attempt_at.is_not(None),
            BatchItem.next_attempt_at <= now,
        )
        .distinct()
        .limit(limit)
    )
    return [(row.tenant_id, row.batch_id) for row in (await session.execute(stmt)).all()]
