"""Batches (v2-2 T22): `GET /batches/{batch_id}`, a batch and its jobs by state, with the bulk
draft driver's counts. Another tenant's batch is 404, never 403; 501 while bulk drafting is off
for the caller's tenant (Week 1: the one V2 switch)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends
from fastapi import Path as PathParam

from app.api.errors import NotImplementedYet
from app.api.v1.deps import get_current_principal
from app.api.v1.schemas.batches import BatchEnvelope
from app.api.v1.surface import OPS, route
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.rbac import Principal
from app.services.bulk_draft import read

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


@route(router, OPS["batches_get"])
async def batches_get(
    batch_id: Annotated[UUID, PathParam()], principal: CurrentPrincipal
) -> BatchEnvelope:
    """A batch and its jobs by state (`waiting` is a generation the brand's backlog holds back),
    with its bulk draft driver's sent, skipped and unsent counts. Poll it at most once per 3 s."""
    if not v2_feature_on("LISTING_HEALTH_ENABLED", principal.tenant_id, get_settings()):
        raise NotImplementedYet("batches_get")
    return BatchEnvelope.model_validate(await read.read_batch(principal, batch_id))
