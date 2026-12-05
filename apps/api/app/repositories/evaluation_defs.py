"""`EvaluationDefsRepository`: the current listing-health definitions of one marketplace and
category (migration 0042; written by the `checks load` CLI, Ashish's M1-04).

`evaluation_dimensions` and `evaluation_checks` are platform-global (no `tenant_id`, no RLS,
SELECT-only for the app roles), so this is a platform reader, not a `TenantScopedRepository`
(as `CategoryTemplateRepository`), and it reads on whatever session the caller holds, a tenant
unit of work included. `current` returns the one `checks_version` that is current for the pair,
as the contract's `DimensionDef` and `CheckDef` rows an `EvaluateRequest` carries, or None when
nothing is loaded (or a half-promoted pair names two versions, which the loader never leaves).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from mkos_schemas.health import CheckDef, DimensionDef
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.listing_health import EvaluationCheck, EvaluationDimension

__all__ = ["CurrentDefinitions", "EvaluationDefsRepository"]


@dataclass(frozen=True, slots=True)
class CurrentDefinitions:
    checks_version: int
    dimensions: tuple[DimensionDef, ...]
    checks: tuple[CheckDef, ...]


class EvaluationDefsRepository:
    model: ClassVar[type[EvaluationCheck]] = EvaluationCheck

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def current(self, marketplace: str, category: str) -> CurrentDefinitions | None:
        dims = (
            (
                await self.db.execute(
                    select(EvaluationDimension)
                    .where(
                        EvaluationDimension.marketplace == marketplace,
                        EvaluationDimension.category == category,
                        EvaluationDimension.is_current.is_(True),
                    )
                    .order_by(EvaluationDimension.dimension)
                )
            )
            .scalars()
            .all()
        )
        checks = (
            (
                await self.db.execute(
                    select(EvaluationCheck)
                    .where(
                        EvaluationCheck.marketplace == marketplace,
                        EvaluationCheck.category == category,
                        EvaluationCheck.is_current.is_(True),
                    )
                    .order_by(EvaluationCheck.check_id)
                )
            )
            .scalars()
            .all()
        )
        versions = {row.checks_version for row in dims} | {row.checks_version for row in checks}
        if not dims or not checks or len(versions) != 1:
            return None
        return CurrentDefinitions(
            checks_version=versions.pop(),
            dimensions=tuple(
                DimensionDef(
                    dimension=row.dimension,
                    name=row.name,
                    weight=row.weight,
                    effective_from=row.effective_from,
                )
                for row in dims
            ),
            checks=tuple(
                CheckDef(
                    check_id=row.check_id,
                    dimension=row.dimension,
                    name=row.name,
                    weight=row.weight,
                    check_type=row.check_type,
                    required_inputs=list(row.required_inputs),
                    severity_rule=row.severity_rule,
                    hard_gate=row.hard_gate,
                    owner_check=row.owner_check_id,
                    evidence_required=row.evidence_required,
                    remediation_route=row.remediation_route,
                    applicability=row.applicability,
                    effective_from=row.effective_from,
                )
                for row in checks
            ),
        )
