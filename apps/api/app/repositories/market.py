"""The v2-6 market-data repositories (migrations 0047, 0050 and 0054; v2-6 CODE-PLAN T18; design
V2-W2-0047 2.3), thin on purpose: only the calls the keywords and competitor steps need.

- `ListingKeywordSetRepository`: `add` (one set per scan; the scan store hook is its writer),
  `get`, `latest` (the newest set of a listing), `for_scan`. Keyword sets are append-only (app_rw
  holds no UPDATE or DELETE, and the 0042/07 guard refuses both): `update_one` is refused and
  nothing here issues an UPDATE or DELETE.

- `ComparableRepository` (W3CA-13; T10): a set has one owner, a listing or a product. `add` (one
  stored refresh, then that owner's older sets past `KEEP_COMPARABLE_SETS` (10) deleted in the
  same transaction), `get`, `latest` (the newest set of a listing by `fetched_at`) and
  `latest_for_product`, `for_job` (the set one refresh job stored, W3CA-26), `prune` (a listing's
  sets: keep the newest `keep`, at least 1) and `prune_product`. app_rw holds INSERT and DELETE, never UPDATE
  (0050/01): `update_one` is refused.

- `FeeTableRepository` (PROFIT-07, 0051): `get`, `for_pair` (one marketplace and category),
  `list_for_tenant` (every stored table of the tenant; a pair with no row is `not_set`, which the
  service fills in), and `upsert(expected_version=...)`: one statement either way. Expected 0 is
  an INSERT at version 1 that does nothing on a conflict; expected n is an UPDATE of the rules to
  version n + 1 only where the stored version is still n. Both return the row, or None when the
  version moved (the service's 409 STALE_VERSION). Nothing deletes (app_rw holds no DELETE) and
  `update_one` is refused. The rules are stored as given: no fee value is made up here.

Every statement names the tenant (`_select()`, `_scoped_write()`), as every tenant repository's
does.
"""

from __future__ import annotations

from typing import Any, Final, NoReturn
from uuid import UUID

from mkos_schemas.enums import Marketplace
from sqlalchemy import ColumnElement, delete, func, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.models.market import Comparable, FeeTable, ListingKeywordSet
from app.repositories.base import TenantScopedRepository

__all__ = [
    "KEEP_COMPARABLE_SETS",
    "ComparableRepository",
    "FeeTableRepository",
    "ListingKeywordSetRepository",
]

KEEP_COMPARABLE_SETS: Final = 10  # v2-6 PLAN D9: the last 10 sets per listing or product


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
        """Insert one stored refresh of a listing or of a product (exactly one of them, as
        `ck_comparables_owner`), then prune that owner to the newest `KEEP_COMPARABLE_SETS`, both
        in the caller's transaction."""
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("comparable set write for another tenant's unit of work")
        if (obj.listing_id is None) == (obj.product_id is None):
            raise ValueError("a comparable set has one owner: a listing or a product")
        added = await super().add(obj)
        if added.listing_id is not None:
            await self.prune(added.listing_id)
        elif added.product_id is not None:
            await self.prune_product(added.product_id)
        return added

    async def get(self, set_id: UUID) -> Comparable | None:
        return await self.get_by_id(_uuid("set_id", set_id))

    async def latest(self, listing_id: UUID) -> Comparable | None:
        """The newest set of one listing (`ix_comparables_listing`), or None."""
        return await self._newest(Comparable.listing_id == _uuid("listing_id", listing_id))

    async def latest_for_product(self, product_id: UUID) -> Comparable | None:
        """The newest set stored for the product itself (`ix_comparables_product`), or None. The
        sets of its listings are not among them."""
        return await self._newest(Comparable.product_id == _uuid("product_id", product_id))

    async def _newest(self, owner: ColumnElement[bool]) -> Comparable | None:
        stmt = (
            self._select()
            .where(owner)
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
        return await self._prune(Comparable.listing_id == _uuid("listing_id", listing_id), keep)

    async def prune_product(self, product_id: UUID, *, keep: int = KEEP_COMPARABLE_SETS) -> int:
        """As `prune`, for the sets stored for the product itself."""
        return await self._prune(Comparable.product_id == _uuid("product_id", product_id), keep)

    async def _prune(self, owner: ColumnElement[bool], keep: int) -> int:
        if isinstance(keep, bool) or not isinstance(keep, int) or keep < 1:
            raise ValueError("keep must be an int of at least 1")
        newest = (
            self._select()
            .with_only_columns(Comparable.id)
            .where(owner)
            .order_by(Comparable.fetched_at.desc(), Comparable.id.desc())
            .limit(keep)
        )
        stmt = delete(Comparable).where(
            self._tenant_criterion(include_platform=False),
            owner,
            Comparable.id.not_in(newest),
        )
        result = await self.db.execute(self._scoped_write(stmt))
        return int(getattr(result, "rowcount", 0) or 0)

    async def update_one(self, id: UUID, /, **values: object) -> NoReturn:
        raise TypeError("comparables are never updated: a refresh writes a new set")


_MARKETPLACES: Final = frozenset(m.value for m in Marketplace)


def _version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("expected_version must be an int of at least 0")
    return value


class FeeTableRepository(TenantScopedRepository[FeeTable]):
    model = FeeTable

    def _own_unit_of_work(self) -> None:
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("fee table write for another tenant's unit of work")

    async def get(self, fee_table_id: UUID) -> FeeTable | None:
        return await self.get_by_id(_uuid("fee_table_id", fee_table_id))

    async def for_pair(self, marketplace: str, category: str) -> FeeTable | None:
        """The tenant's table for one marketplace and category (`uq_fee_tables_pair`), or None
        (the pair reads `not_set`)."""
        stmt = self._select().where(
            FeeTable.marketplace == str(marketplace), FeeTable.category == category
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def list_for_tenant(self) -> list[FeeTable]:
        """Every stored table of the tenant, by marketplace then category. At most one row per
        (marketplace, category) pair, so the list is as long as the pairs the brand has set."""
        stmt = self._select().order_by(FeeTable.marketplace, FeeTable.category)
        return list((await self.db.execute(stmt)).scalars())

    def upsert_statement(
        self,
        *,
        fee_table_id: UUID,
        marketplace: str,
        category: str,
        rules: dict[str, Any],
        expected_version: int,
        updated_by: UUID,
    ) -> Any:
        """The one statement `upsert` runs (module docstring), returning the row."""
        self._own_unit_of_work()
        table_id = _uuid("fee_table_id", fee_table_id)
        member = _uuid("updated_by", updated_by)
        expected = _version(expected_version)
        if str(marketplace) not in _MARKETPLACES:
            raise ValueError("marketplace must be a Marketplace value")
        if not isinstance(category, str) or not category:
            raise ValueError("category must be a non-empty str")
        if not isinstance(rules, dict):
            raise ValueError("rules must be a dict")
        if expected == 0:
            insert = pg_insert(FeeTable).values(
                id=table_id,
                tenant_id=self.tenant_id,
                marketplace=str(marketplace),
                category=category,
                rules=rules,
                version=1,
                updated_by=member,
            )
            stmt: Any = insert.on_conflict_do_nothing()
        else:
            stmt = self._scoped_write(
                update(FeeTable)
                .where(
                    self._tenant_criterion(include_platform=False),
                    FeeTable.id == table_id,
                    FeeTable.marketplace == str(marketplace),
                    FeeTable.category == category,
                    FeeTable.version == expected,
                )
                .values(rules=rules, version=expected + 1, updated_by=member, updated_at=func.now())
            )
        return stmt.returning(FeeTable).execution_options(populate_existing=True)

    async def upsert(
        self,
        *,
        fee_table_id: UUID,
        marketplace: str,
        category: str,
        rules: dict[str, Any],
        expected_version: int,
        updated_by: UUID,
    ) -> FeeTable | None:
        """Save the brand's rules for one pair if its stored version is still `expected_version`
        (0: no row yet). Returns the saved row, or None when the version moved."""
        stmt = self.upsert_statement(
            fee_table_id=fee_table_id,
            marketplace=marketplace,
            category=category,
            rules=rules,
            expected_version=expected_version,
            updated_by=updated_by,
        )
        row: FeeTable | None = (await self.db.execute(stmt)).scalars().one_or_none()
        return row

    async def update_one(self, id: UUID, /, **values: object) -> NoReturn:
        raise TypeError("fee tables change only through upsert (rules, version, who and when)")
