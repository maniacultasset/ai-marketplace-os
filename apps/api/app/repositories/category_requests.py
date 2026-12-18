"""`CategoryRequestRepository` (v2-7 P4, migration 0048; CODE-PLAN T22; DATABASE.md Appendix E):
the seller's own words for a category Kuinn does not offer, thin on purpose.

- `upsert`: one atomic statement. With a product, `INSERT ... ON CONFLICT (tenant_id, product_id)
  WHERE product_id IS NOT NULL DO UPDATE` replaces the words, the key and `updated_at` in place
  (the only columns app_rw may UPDATE), so two requests for one product never make two rows; the
  first member's `created_by` and `created_at` stay. Without a product it is a plain insert.
- `lock_tenant_day`: the tenant's request-cap lock (`pg_advisory_xact_lock` on
  `category_requests:<tenant>`, held until the transaction ends), taken before the count so
  parallel requests without a product cannot all read 99 and all insert.
- `count_today_without_product`: the requests without a product since UTC midnight, by the
  database clock that stamps `created_at` (the service's 100-a-day cap).
- `seconds_until_utc_midnight`: when that cap ends, by the same clock (the 429's Retry-After).
- `get`, `for_product`: reads by id and by product.

Nothing here deletes (app_rw holds no DELETE). Every statement names the tenant: the writes set
`tenant_id` to the unit of work's tenant after checking the session belongs to it, and the reads
go through `_select()`. The words never leave through a platform read here; the staff aggregate
is its own step (W3C-39).
"""

from __future__ import annotations

from typing import Any, NoReturn
from uuid import UUID

from sqlalchemy import func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.models.catalog import CategoryRequest
from app.repositories.base import TenantScopedRepository

__all__ = ["CategoryRequestRepository"]

# the columns a replace may change (0048/01 grants app_rw UPDATE on exactly these)
REPLACED: tuple[str, ...] = ("words", "words_key", "updated_at")
LOCK_PREFIX = "category_requests:"
# the next UTC midnight minus now, by the database clock (the same day as the count), at least 1
_SECONDS_LEFT = text(
    "SELECT GREATEST(1, ceil(extract(epoch FROM "
    "(date_trunc('day', timezone('UTC', now())) + interval '1 day') "
    "- timezone('UTC', now())))::int)"
)


def _uuid(name: str, value: object) -> UUID:
    if not isinstance(value, UUID):
        raise ValueError(f"{name} must be a UUID")
    return value


class CategoryRequestRepository(TenantScopedRepository[CategoryRequest]):
    model = CategoryRequest

    def _own_unit_of_work(self) -> None:
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("category request write for another tenant's unit of work")

    def upsert_statement(
        self, *, product_id: UUID | None, words: str, words_key: str, created_by: UUID
    ) -> Any:
        """The one INSERT (or upsert, with a product) `upsert` runs, returning the row."""
        self._own_unit_of_work()
        values: dict[str, Any] = {
            "tenant_id": self.tenant_id,
            "product_id": None if product_id is None else _uuid("product_id", product_id),
            "words": words,
            "words_key": words_key,
            "created_by": _uuid("created_by", created_by),
        }
        stmt = pg_insert(CategoryRequest).values(**values)
        if product_id is not None:
            table = CategoryRequest.__table__
            stmt = stmt.on_conflict_do_update(
                index_elements=[table.c.tenant_id, table.c.product_id],
                index_where=table.c.product_id.is_not(None),
                set_={
                    "words": stmt.excluded.words,
                    "words_key": stmt.excluded.words_key,
                    "updated_at": func.now(),
                },
            )
        return stmt.returning(CategoryRequest).execution_options(populate_existing=True)

    async def upsert(
        self, *, product_id: UUID | None, words: str, words_key: str, created_by: UUID
    ) -> CategoryRequest:
        """Save the words: a new row, or the product's row with its words replaced. `words` and
        `words_key` come normalised from the service; the DB CHECKs are the backstop."""
        stmt = self.upsert_statement(
            product_id=product_id, words=words, words_key=words_key, created_by=created_by
        )
        row: CategoryRequest = (await self.db.execute(stmt)).scalars().one()
        return row

    async def lock_tenant_day(self) -> None:
        """The tenant's request-cap lock, held until the transaction ends (module docstring)."""
        self._own_unit_of_work()
        key = f"{LOCK_PREFIX}{self.tenant_id}"
        await self.db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))

    async def seconds_until_utc_midnight(self) -> int:
        """Seconds until the next UTC midnight by the database clock (at least 1)."""
        seconds: int = (await self.db.execute(_SECONDS_LEFT)).scalar_one()
        return seconds

    def count_today_statement(self) -> Any:
        # UTC midnight by the database clock: `created_at` defaults to the same now()
        midnight = func.timezone("UTC", func.date_trunc("day", func.timezone("UTC", func.now())))
        return (
            self._select()
            .where(CategoryRequest.product_id.is_(None), CategoryRequest.created_at >= midnight)
            .with_only_columns(func.count())
        )

    async def count_today_without_product(self) -> int:
        """Requests without a product saved since UTC midnight (`ix_category_requests_created`)."""
        count: int = (await self.db.execute(self.count_today_statement())).scalar_one()
        return count

    async def get(self, request_id: UUID) -> CategoryRequest | None:
        return await self.get_by_id(_uuid("request_id", request_id))

    async def for_product(self, product_id: UUID) -> CategoryRequest | None:
        """The product's one request (`uq_category_requests_product`), or None."""
        stmt = self._select().where(CategoryRequest.product_id == _uuid("product_id", product_id))
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def update_one(self, id: UUID, /, **values: object) -> NoReturn:
        raise TypeError("category requests change only through upsert (words, key, updated_at)")
