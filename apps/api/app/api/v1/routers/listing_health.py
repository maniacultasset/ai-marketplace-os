"""Listing Health routes (V2, v2-0 M1-02): the seven `/listing-health/*` ops with their final
shapes. Each answers 501 `NOT_IMPLEMENTED` until its owner step builds it (v2-1 the snapshot list,
v2-3 the scans, v2-5 the fixes and the adopt); the role check runs first."""

from __future__ import annotations

from typing import Annotated, NoReturn
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Query

from app.api.errors import NotImplementedYet
from app.api.pagination import PageParams
from app.api.v1.deps import IdempotencyKey
from app.api.v1.schemas.listing_health import HealthFixIn, HealthScanCreateIn
from app.api.v1.surface import OPS, route, stub

router = APIRouter()


@route(router, OPS["listing_health_scans_create"])
@stub
async def listing_health_scans_create(
    body: HealthScanCreateIn, idempotency_key: IdempotencyKey
) -> NoReturn:
    """Scan one listing or a selection (v2-3)."""
    raise NotImplementedYet("listing_health_scans_create")


@route(router, OPS["listing_health_scans_list"])
@stub
async def listing_health_scans_list(
    page: Annotated[PageParams, Depends()],
    listing_id: Annotated[UUID | None, Query()] = None,
    snapshot_id: Annotated[UUID | None, Query()] = None,
) -> NoReturn:
    """Scan history, newest first (v2-3)."""
    raise NotImplementedYet("listing_health_scans_list")


@route(router, OPS["listing_health_scans_get"])
@stub
async def listing_health_scans_get(scan_id: UUID) -> NoReturn:
    """One scan and its report (v2-3)."""
    raise NotImplementedYet("listing_health_scans_get")


@route(router, OPS["listing_health_scans_fix"])
@stub
async def listing_health_scans_fix(
    scan_id: UUID,
    idempotency_key: IdempotencyKey,
    body: Annotated[HealthFixIn | None, Body()] = None,
) -> NoReturn:
    """Fix a scan's issues; a human approves every change (v2-5)."""
    raise NotImplementedYet("listing_health_scans_fix")


@route(router, OPS["listing_health_snapshots_list"])
@stub
async def listing_health_snapshots_list(page: Annotated[PageParams, Depends()]) -> NoReturn:
    """The latest read of each live or imported marketplace listing (v2-1)."""
    raise NotImplementedYet("listing_health_snapshots_list")


@route(router, OPS["listing_health_snapshots_adopt"])
@stub
async def listing_health_snapshots_adopt(
    snapshot_id: UUID, idempotency_key: IdempotencyKey
) -> NoReturn:
    """Bring a marketplace listing into Kuinn (v2-5)."""
    raise NotImplementedYet("listing_health_snapshots_adopt")


@route(router, OPS["listing_health_fixes_get"])
@stub
async def listing_health_fixes_get(fix_id: UUID) -> NoReturn:
    """One fix and its before, after and verify scores (v2-5)."""
    raise NotImplementedYet("listing_health_fixes_get")
