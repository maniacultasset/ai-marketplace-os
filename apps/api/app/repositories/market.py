"""The v2-6 market-data repositories (migrations 0047 and 0050; v2-6 CODE-PLAN T18; design
V2-W2-0047 2.3), thin on purpose: only the calls the keywords and competitor steps need.

- `ListingKeywordSetRepository`: `add` (one set per scan; the scan store hook is its writer),
  `get`, `latest` (the newest set of a listing), `for_scan`. Keyword sets are append-only (app_rw
  holds no UPDATE or DELETE, and the 0042/07 guard refuses both): `update_one` is refused and
  nothing here issues an UPDATE or DELETE.

- `ComparableRepository` (W3CA-13): `add` (one stored refresh, then the listing's older sets past
  `KEEP_COMPARABLE_SETS` (10) deleted in the same transaction), `get`, `latest` (the newest set of
  a listing by `fetched_at`), `for_job` (the set one refresh job stored, W3CA-26), `prune` (keep
  the newest `keep`, never the newest one). app_rw holds INSERT and DELETE, never UPDATE
  (0050/01): `update_one` is refused.

Every statement names the tenant (`_select()`, `_scoped_write()`), as every tenant repository's
does.
"""

from __future__ import annotations

from typing import Final, NoReturn
from uuid import UUID

from sqlalchemy import delete

from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.models.market import Comparable, ListingKeywordSet
from app.repositories.base import TenantScopedRepository

__all__ = ["KEEP_COMPARABLE_SETS", "ComparableRepository", "ListingKeywordSetRepository"]

KEEP_COMPARABLE_SETS: Final = 10  # v2-6 PLAN D9: the last 10 sets per listing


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


class ComparableRepository(TenantScopedRepository[Comparable]):
    model = Comparable

    async def add(self, obj: Comparable) -> Comparable:
        """Insert one stored refresh, then prune the listing to the newest
        `KEEP_COMPARABLE_SETS`, both in the caller's transaction."""
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("comparable set write for another tenant's unit of work")
        added = await super().add(obj)
        await self.prune(added.listing_id)
        return added

    async def get(self, set_id: UUID) -> Comparable | None:
        return await self.get_by_id(_uuid("set_id", set_id))

    async def latest(self, listing_id: UUID) -> Comparable | None:
        """The newest set of one listing (`ix_comparables_listing`), or None."""
        stmt = (
            self._select()
            .where(Comparable.listing_id == _uuid("listing_id", listing_id))
            .order_by(Comparable.fetched_at.desc(), Comparable.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def for_job(self, job_run_id: UUID) -> Comparable | None:
        """The set one refresh job stored (`uq_comparables_job_run_id`), or None: a retried
        attempt finds its earlier attempt's row instead of writing a second one (W3CA-26)."""
        stmt = self._select().where(Comparable.job_run_id == _uuid("job_run_id", job_run_id))
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def prune(self, listing_id: UUID, *, keep: int = KEEP_COMPARABLE_SETS) -> int:
        """Delete the listing's sets older than its newest `keep` (at least 1, so the newest set
        always stays); returns how many went."""
        listing = _uuid("listing_id", listing_id)
        if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
            raise ValueError("keep must be an int of at least 1")
        newest = (
            self._select()
            .with_only_columns(Comparable.id)
            .where(Comparable.listing_id == listing)
            .order_by(Comparable.fetched_at.desc(), Comparable.id.desc())
            .limit(keep)
        )
        stmt = delete(Comparable).where(
            self._tenant_criterion(include_platform=False),
            Comparable.listing_id == listing,
            Comparable.id.not_in(newest),
        )
        result = await self.db.execute(self._scoped_write(stmt))
        return int(getattr(result, "rowcount", 0) or 0)

    async def update_one(self, id: UUID, /, **values: object) -> NoReturn:
        raise TypeError("comparables are never updated: a refresh writes a new set")
