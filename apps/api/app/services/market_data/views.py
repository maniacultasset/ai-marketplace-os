"""The keyword read (v2-6, Week 2; CODE-PLAN T30, CD7): a listing's latest keyword set, `stale`
when the version it was read from is no longer the listing's current version. No set at all reads
`keyword_set: null`. Another tenant's or a missing listing is 404 (`NotFoundError`)."""

from __future__ import annotations

import uuid
from typing import Any

from app.core.errors import NotFoundError
from app.repositories.uow import TenantUnitOfWork

__all__ = ["keyword_set_view", "keywords_view"]


def keyword_set_view(row: Any, current_version_id: uuid.UUID | None) -> dict[str, Any]:
    return {
        "id": row.id,
        "scan_id": row.scan_id,
        "engine_version": row.engine_version,
        "created_at": row.created_at,
        "clusters": list(row.clusters or []),
        "coverage": list(row.coverage or []),
        "stale": row.listing_version_id != current_version_id,
    }


async def _listing(uow: TenantUnitOfWork, listing_id: uuid.UUID) -> Any:
    listing = await uow.listings.get(listing_id)
    if listing is None:
        raise NotFoundError("listing_id")
    return listing


async def keywords_view(uow: TenantUnitOfWork, listing_id: uuid.UUID) -> dict[str, Any]:
    listing = await _listing(uow, listing_id)
    found = await uow.keyword_sets.latest(listing.id)
    return {
        "listing_id": listing.id,
        "keyword_set": (
            None if found is None else keyword_set_view(found, listing.current_version_id)
        ),
    }
