"""`ProductTypeDefinitionRepository`: the current Amazon Product Type Definition (DW2 T8; C6).

`product_type_definitions` is platform-global (no `tenant_id`, SELECT-only for the app roles), so
this is not a `TenantScopedRepository` (`PLATFORM_READERS`). `current` reads the one `is_current`
row of a key (`ptd_one_current`) as a light `ProductTypeSchema`: it never selects `schema_json`
(1-3 MB per definition). `schema_json` reads the schema by id, and is called only on a validator
cache miss (the `load` passed to `schema_check.prepare`). `by_version` finds stored versions,
current or not, for `templates align` (W3C-30); it changes nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar
from uuid import UUID

from sqlalchemy import Row, Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.base import ProductTypeSchema
from app.db.models.platform import ProductTypeDefinition


def _light(marketplace_id: str, product_type: str, requirements: str, locale: str) -> Select[Any]:
    d = ProductTypeDefinition
    return select(
        d.id,
        d.product_type,
        d.product_type_version,
        d.requirements,
        d.requirements_enforced,
        d.schema_digest,
    ).where(
        d.marketplace_id == marketplace_id,
        d.product_type == product_type,
        d.requirements == requirements,
        d.locale == locale,
    )


def _schema(row: Row[Any]) -> ProductTypeSchema:
    return ProductTypeSchema(
        definition_id=row.id,
        product_type=row.product_type,
        product_type_version=row.product_type_version,
        requirements=row.requirements,
        enforced=row.requirements_enforced == "ENFORCED",
        digest=bytes(row.schema_digest),
    )


class ProductTypeDefinitionRepository:
    model: ClassVar[type[ProductTypeDefinition]] = ProductTypeDefinition

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def current(
        self, *, marketplace_id: str, product_type: str, requirements: str, locale: str
    ) -> ProductTypeSchema | None:
        d = ProductTypeDefinition
        stmt = _light(marketplace_id, product_type, requirements, locale)
        row = (await self.db.execute(stmt.where(d.is_current.is_(True)))).one_or_none()
        return None if row is None else _schema(row)

    async def by_version(
        self,
        *,
        marketplace_id: str,
        product_type: str,
        requirements: str,
        locale: str,
        version: str,
        digest_prefix: str | None = None,
    ) -> list[ProductTypeSchema]:
        """Every stored row of the version whose digest starts with `digest_prefix` (hex): one
        version can be stored with more than one digest, so the caller refuses two."""
        d = ProductTypeDefinition
        stmt = _light(marketplace_id, product_type, requirements, locale)
        rows = (await self.db.execute(stmt.where(d.product_type_version == version))).all()
        prefix = (digest_prefix or "").lower()
        return [_schema(r) for r in rows if bytes(r.schema_digest).hex().startswith(prefix)]

    async def schema_json(self, definition_id: UUID) -> Mapping[str, Any]:
        stmt = select(ProductTypeDefinition.schema_json).where(
            ProductTypeDefinition.id == definition_id
        )
        found = (await self.db.execute(stmt)).scalar_one_or_none()
        if found is None:
            raise LookupError("no such product type definition")
        return dict(found)
