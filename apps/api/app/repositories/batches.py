"""`batches` (DATABASE.md §5.3; S19 T3): one row per batch request (approve, reject, ...).

`item_count` is the request's size, so the review bulk backstop (0004 `review_bulk_backstop`) sees
whether an approve came in a batch of more than one.
"""

from __future__ import annotations

import uuid

from app.core.errors import NotFoundError
from app.db.models.catalog_assets import Batch
from app.db.models.ops import Import
from app.repositories.base import TenantScopedRepository


class _Imports(TenantScopedRepository[Import]):
    model = Import


class BatchRepository(TenantScopedRepository[Batch]):
    model = Batch

    async def insert(
        self,
        kind: str,
        item_count: int,
        created_by: uuid.UUID,
        *,
        request_id: str | None = None,
        import_id: uuid.UUID | None = None,
    ) -> Batch:
        """A conflict (the kind or count CHECK) comes back as `ConflictError`. v2-2: with
        `import_id` (a bulk draft of an import), the import is read first through this tenant's
        scope and a missing or foreign one is `NotFoundError`: `batches.import_id` is a soft
        reference with no foreign key, so this read is its guard."""
        if (
            import_id is not None
            and await _Imports(self.db, self.tenant_id).get_by_id(import_id) is None
        ):
            raise NotFoundError("import_id")
        return await self.add(
            Batch(
                kind=kind,
                item_count=item_count,
                created_by_user_id=created_by,
                request_id=request_id,
                import_id=import_id,
            )
        )
