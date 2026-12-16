"""The v2-6 market-data repository (migration 0047; v2-6 CODE-PLAN T18; design V2-W2-0047 2.3),
thin on purpose: only the calls the keywords port needs.

- `ListingKeywordSetRepository`: `add` (one set per scan; the scan store hook is its writer),
  `get`, `latest` (the newest set of a listing), `for_scan`. Keyword sets are append-only (app_rw
  holds no UPDATE or DELETE, and the 0042/07 guard refuses both): `update_one` is refused and
  nothing here issues an UPDATE or DELETE.

Every statement names the tenant (`_select()`), as every tenant repository's does.
"""

from __future__ import annotations

from typing import NoReturn
from uuid import UUID

from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.models.market import ListingKeywordSet
from app.repositories.base import TenantScopedRepository

__all__ = ["ListingKeywordSetRepository"]


def _uuid(name: str, value: object) -> UUID:
    if not isinstance(value, UUID):
        raise ValueError(f"{name} must be a UUID")
    return value


class ListingKeywordSetRepository(TenantScopedRepository[ListingKeywordSet]):
    model = ListingKeywordSet

    async def add(self, obj: ListingKeywordSet) -> ListingKeywordSet:
        """Insert one scan's set (in the scan row's transaction). A set names the listing version
        it was read from (CD7), never another tenant's unit of work."""
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("keyword set write for another tenant's unit of work")
        if obj.listing_version_id is None:
            raise ValueError("a keyword set names the listing version it was read from")
        return await super().add(obj)

    async def get(self, set_id: UUID) -> ListingKeywordSet | None:
        return await self.get_by_id(_uuid("set_id", set_id))

    async def latest(self, listing_id: UUID) -> ListingKeywordSet | None:
        """The newest set of one listing (`ix_listing_keyword_sets_listing`), or None."""
        stmt = (
            self._select()
            .where(ListingKeywordSet.listing_id == _uuid("listing_id", listing_id))
            .order_by(ListingKeywordSet.created_at.desc(), ListingKeywordSet.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def for_scan(self, scan_id: UUID) -> ListingKeywordSet | None:
        stmt = self._select().where(ListingKeywordSet.scan_id == _uuid("scan_id", scan_id))
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def update_one(self, id: UUID, /, **values: object) -> NoReturn:
        raise TypeError("listing_keyword_sets is append-only: a set is never updated")
