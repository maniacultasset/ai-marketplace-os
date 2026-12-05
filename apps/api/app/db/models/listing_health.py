"""The V2 listing-health tables of revision 0042_v2_listing_health (Week 1 plan TL:449-463).

Platform: `evaluation_dimensions`, `evaluation_checks` (no tenant, versioned by
`checks_version`). Tenant: `listing_snapshots` (append-only by grant). Columns, defaults, keys and indexes mirror the revision under the same names;
the CHECK constraints, guards, grants and RLS policies live only in `alembic/sql/0042/`."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.elements import conv

from app.db.base import Base
from app.db.models._tenant import TenantScoped
from app.db.models.tenancy import anchor, created_at_column, id_column, tenant_fk, to_row

EMPTY_TEXT_ARRAY = text("'{}'::text[]")
EMPTY_OBJECT = text("'{}'::jsonb")
EMPTY_LIST = text("'[]'::jsonb")


class EvaluationDimension(Base):
    """A listing-health dimension weight for one marketplace, category and `checks_version`."""

    __tablename__ = "evaluation_dimensions"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_evaluation_dimensions")),
        UniqueConstraint(
            "marketplace",
            "category",
            "checks_version",
            "dimension",
            name=conv("uq_evaluation_dimensions_key"),
        ),
        Index(
            conv("uq_evaluation_dimensions_current"),
            "marketplace",
            "category",
            "dimension",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    marketplace: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(Text)
    checks_version: Mapped[int] = mapped_column(Integer)
    dimension: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    weight: Mapped[Decimal] = mapped_column(Numeric(6, 3))
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    is_current: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[datetime] = created_at_column()


class EvaluationCheck(Base):
    """One listing-health check (TL:453 fields) for one marketplace, category and version."""

    __tablename__ = "evaluation_checks"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_evaluation_checks")),
        UniqueConstraint(
            "marketplace",
            "category",
            "checks_version",
            "check_id",
            name=conv("uq_evaluation_checks_key"),
        ),
        ForeignKeyConstraint(
            ["marketplace", "category", "checks_version", "dimension"],
            [
                "evaluation_dimensions.marketplace",
                "evaluation_dimensions.category",
                "evaluation_dimensions.checks_version",
                "evaluation_dimensions.dimension",
            ],
            name=conv("fk_evaluation_checks_dimension"),
        ),
        Index(
            conv("uq_evaluation_checks_current"),
            "marketplace",
            "category",
            "check_id",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    marketplace: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(Text)
    checks_version: Mapped[int] = mapped_column(Integer)
    check_id: Mapped[str] = mapped_column(Text)
    dimension: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(Text)
    weight: Mapped[Decimal] = mapped_column(Numeric(6, 3))
    check_type: Mapped[str] = mapped_column(Text)
    required_inputs: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=EMPTY_TEXT_ARRAY)
    severity_rule: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    hard_gate: Mapped[bool] = mapped_column(Boolean)
    owner_check_id: Mapped[str | None] = mapped_column(Text)
    evidence_required: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    remediation_route: Mapped[str | None] = mapped_column(Text)
    applicability: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    is_current: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[datetime] = created_at_column()


class ListingSnapshot(TenantScoped, Base):
    """What a marketplace showed for one seller SKU at `fetched_at` (TL:455). Append-only by grant;
    the five jsonb columns are never granted to the read roles."""

    __tablename__ = "listing_snapshots"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_listing_snapshots")),
        anchor("listing_snapshots"),
        tenant_fk("listing_snapshots"),
        to_row("listing_snapshots", "marketplace_account_id", "marketplace_accounts"),
        ForeignKeyConstraint(
            ["marketplace_account_id", "marketplace"],
            ["marketplace_accounts.id", "marketplace_accounts.marketplace"],
            name=conv("fk_listing_snapshots_marketplace_account_id_marketplace"),
        ),
        to_row("listing_snapshots", "listing_id", "listings", ondelete="SET NULL (listing_id)"),
        Index(
            conv("ix_listing_snapshots_sku"),
            "tenant_id",
            "marketplace_account_id",
            "seller_sku",
            text("fetched_at DESC"),
        ),
        Index(
            conv("ix_listing_snapshots_listing"), "tenant_id", "listing_id", text("fetched_at DESC")
        ),
        Index(conv("ix_listing_snapshots_digest"), "tenant_id", "content_digest"),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    marketplace_account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    marketplace: Mapped[str] = mapped_column(Text)
    seller_sku: Mapped[str] = mapped_column(Text)
    asin: Mapped[str | None] = mapped_column(Text)
    # NULL: the SKU is not a Kuinn listing (cleared when the listing is deleted)
    listing_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    origin: Mapped[str] = mapped_column(Text)
    product_type: Mapped[str | None] = mapped_column(Text)
    statuses: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=EMPTY_TEXT_ARRAY)
    suppressed: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    suppressed_signal: Mapped[str | None] = mapped_column(Text)
    attributes: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=EMPTY_OBJECT)
    issues: Mapped[list[Any]] = mapped_column(JSONB, server_default=EMPTY_LIST)
    offers: Mapped[list[Any]] = mapped_column(JSONB, server_default=EMPTY_LIST)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=EMPTY_OBJECT)
    content_digest: Mapped[bytes] = mapped_column(LargeBinary)
    changes: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_at_column()
