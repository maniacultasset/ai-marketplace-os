"""The `/api/v1` router. Every business route is mounted under it (CANON.md:33).

Include order is fixed (it is the registry's group order), so openapi.json is stable.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1.routers import (
    admin,
    analytics,
    auth,
    batches,
    brand,
    catalog,
    category_suggestion,
    column_maps,
    google,
    home,
    image_candidates,
    images,
    imports,
    inbox_groups,
    invites,
    issues,
    jobs,
    keywords,
    listing_health,
    listings,
    marketplaces,
    members,
    monitoring,
    photo_links,
    product_delete,
    products,
    rules,
    signup,
    size_chart_read,
    size_run,
    skus,
    tasks,
    tenants,
)

router = APIRouter()
for module in (
    auth,
    google,
    members,
    invites,
    tenants,
    brand,
    products,
    imports,
    listings,
    marketplaces,
    images,
    image_candidates,
    rules,
    jobs,
    issues,
    tasks,
    analytics,
    signup,
    admin,
    size_chart_read,
    catalog,
    category_suggestion,
    column_maps,
    product_delete,
    size_run,
    home,
    skus,
    inbox_groups,
    photo_links,
    listing_health,
    monitoring,
    batches,
    keywords,
):
    router.include_router(module.router)
