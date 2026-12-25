"""The keyword read (v2-6, Week 2; CODE-PLAN T30, CD7): a listing's latest keyword set, `stale`
when the version it was read from is no longer the listing's current version. Another tenant's or
a missing listing is 404 (`NotFoundError`).

- `scanned_without_keywords` tells two empty (or stale) reads apart: true when a scan looked for
  keywords for the current version and the engine gave none, so the same scan again gives none
  either; false when no scan has looked for it (never scanned, only scanned before keywords were
  on, or edited since), and while the set is current.
- `search_terms_space`: how many bytes the current version's search and hidden terms use and the
  most the marketplace takes (`adapter_check.keyword_space`: the rule and count that refuse an
  apply), or null when nothing limits them.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.core.errors import NotFoundError
from app.repositories.uow import TenantUnitOfWork
from app.services.adapter_check import keyword_space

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


async def _found_none(uow: TenantUnitOfWork, listing: Any, found: Any) -> bool:
    version = listing.current_version_id
    if version is None or (found is not None and found.listing_version_id == version):
        return False
    return await uow.health_scans.found_no_keywords(listing.id, version)


async def _space(uow: TenantUnitOfWork, listing_id: uuid.UUID) -> dict[str, int] | None:
    space = await keyword_space(uow, listing_id)
    return None if space is None else {"used_bytes": space[0], "limit_bytes": space[1]}


async def keywords_view(uow: TenantUnitOfWork, listing_id: uuid.UUID) -> dict[str, Any]:
    listing = await _listing(uow, listing_id)
    found = await uow.keyword_sets.latest(listing.id)
    return {
        "listing_id": listing.id,
        "keyword_set": (
            None if found is None else keyword_set_view(found, listing.current_version_id)
        ),
        "scanned_without_keywords": await _found_none(uow, listing, found),
        "search_terms_space": await _space(uow, listing.id),
    }
