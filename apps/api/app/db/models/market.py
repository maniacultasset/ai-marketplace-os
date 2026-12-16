"""The v2-6 market-data table of revision 0047_v2_market_data (v2-6 PLAN D9; CODE-PLAN T15;
DATABASE.md Appendix D).

Tenant: `listing_keyword_sets` (the trusted keyword clusters of one scan; SELECT and INSERT only,
append-only by the 0042/07 guard). Columns, defaults, keys and indexes mirror the revision under
the same names; the CHECK constraints, grants, triggers and RLS policies live only in
`alembic/sql/0047/`."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    ForeignKeyConstraint,
    Index,
    PrimaryKeyConstraint,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.elements import conv

from app.db.base import Base
from app.db.models._tenant import TenantScoped
from app.db.models.tenancy import anchor, created_at_column, id_column, tenant_fk, to_row

EMPTY_LIST = text("'[]'::jsonb")


class ListingKeywordSet(TenantScoped, Base):
    """The trusted keyword clusters of one scan of a Kuinn listing, with the listing version
    captured when the scan inputs were built (`stale` once the listing's current version moves)
    and, for a snapshot target, the snapshot. Insert-only: app_rw holds no UPDATE or DELETE."""

    __tablename__ = "listing_keyword_sets"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_listing_keyword_sets")),
        anchor("listing_keyword_sets"),
        UniqueConstraint("tenant_id", "scan_id", name=conv("uq_listing_keyword_sets_scan_id")),
        tenant_fk("listing_keyword_sets"),
        to_row("listing_keyword_sets", "listing_id", "listings"),
        to_row("listing_keyword_sets", "listing_version_id", "listing_versions"),
        ForeignKeyConstraint(
            ["listing_id", "listing_version_id"],
            ["listing_versions.listing_id", "listing_versions.id"],
            name=conv("fk_listing_keyword_sets_listing_id_listing_version_id"),
        ),
        to_row("listing_keyword_sets", "snapshot_id", "listing_snapshots"),
        to_row("listing_keyword_sets", "scan_id", "health_scans"),
        Index(
            conv("ix_listing_keyword_sets_listing"),
            "tenant_id",
            "listing_id",
            text("created_at DESC"),
        ),
        Index(
            conv("ix_listing_keyword_sets_snapshot"),
            "tenant_id",
            "snapshot_id",
            postgresql_where=text("snapshot_id IS NOT NULL"),
        ),
        Index(conv("ix_listing_keyword_sets_version"), "listing_version_id"),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    listing_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    scan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    listing_version_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    engine_version: Mapped[str] = mapped_column(Text)
    clusters: Mapped[list[Any]] = mapped_column(JSONB, server_default=EMPTY_LIST)
    coverage: Mapped[list[Any]] = mapped_column(JSONB, server_default=EMPTY_LIST)
    created_at: Mapped[datetime] = created_at_column()
