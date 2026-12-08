"""`FixEventRepository`: the append-only fix history of migration 0046 (`fix_events`).

The `state` events are written by the database's log triggers, never here. `add` writes the
app's own kinds (`request`, `validation`, `seller_edit`, `feedback`); `for_fix` replays one fix's
events in `seq` order, `request_of` reads its `request` row and `for_listing` reads a listing's
whole history (newest fix first, each fix's events in `seq` order). app_rw has no UPDATE or DELETE
on the table, so there is nothing else to write.
"""

from __future__ import annotations

import builtins
from typing import Any, Final
from uuid import UUID

from app.db.models.listing_health import FixEvent
from app.repositories.base import TenantScopedRepository

__all__ = ["APP_KINDS", "MAX_LISTING_EVENTS", "FixEventRepository"]

APP_KINDS: Final = frozenset({"request", "validation", "seller_edit", "feedback"})
MAX_LISTING_EVENTS: Final = 500


class FixEventRepository(TenantScopedRepository[FixEvent]):
    model = FixEvent

    async def add_event(
        self, fix_id: UUID, listing_id: UUID, kind: str, **columns: Any
    ) -> FixEvent:
        """One event the app writes; `state` events are the log triggers' only."""
        if kind not in APP_KINDS:
            raise ValueError("unknown or trigger-only fix event kind")
        return await self.add(FixEvent(fix_id=fix_id, listing_id=listing_id, kind=kind, **columns))

    async def for_fix(self, fix_id: UUID) -> builtins.list[FixEvent]:
        """The fix's events, oldest first (`seq`)."""
        stmt = self._select().where(FixEvent.fix_id == fix_id).order_by(FixEvent.seq)
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def request_of(self, fix_id: UUID) -> FixEvent | None:
        """The fix's `request` row (one per fix the new code requested; None for a legacy fix)."""
        stmt = (
            self._select()
            .where(FixEvent.fix_id == fix_id, FixEvent.kind == "request")
            .order_by(FixEvent.seq)
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalars().first()

    async def for_listing(
        self, listing_id: UUID, *, limit: int = MAX_LISTING_EVENTS
    ) -> builtins.list[FixEvent]:
        """The listing's newest `limit` events, oldest first (`seq`)."""
        stmt = (
            self._select()
            .where(FixEvent.listing_id == listing_id)
            .order_by(FixEvent.seq.desc())
            .limit(limit)
        )
        rows = builtins.list((await self.db.execute(stmt)).scalars())
        rows.reverse()
        return rows
