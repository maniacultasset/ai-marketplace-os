"""The v2-6 market-data tables of revisions 0047_v2_market_data, 0050_v2_competitor_snapshots,
0051_v2_fee_tables and 0054_v2_product_research (v2-6 PLAN D9; CODE-PLAN T15, T16; V2 Week 2 T10;
DATABASE.md Appendices D, F, H and I).

Tenant: `listing_keyword_sets` (the trusted keyword clusters of one scan; SELECT and INSERT only,
append-only by the 0042/07 guard) and `comparables` (one stored competitor refresh of a listing or
of a product; SELECT, INSERT and DELETE for the keep-10 prune, never UPDATE) and `fee_tables` (a brand's own
fee table per marketplace and category; SELECT, INSERT and UPDATE of the rules, version, who and
when, never DELETE). Columns, defaults, keys and indexes mirror the revisions under the same
names; the CHECK constraints, grants, triggers and RLS policies live only in `alembic/sql/0047/`,
`alembic/sql/0050/`, `alembic/sql/0051/` and `alembic/sql/0054/`."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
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
from app.db.models.tenancy import (
    anchor,
    created_at_column,
    id_column,
    tenant_fk,
    to_membership,
    to_row,
    updated_at_column,
)

EMPTY_LIST = text("'[]'::jsonb")
EMPTY_TEXT_ARRAY = text("'{}'::text[]")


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


class Comparable(TenantScoped, Base):
    """One stored competitor refresh of its one owner, a Kuinn listing or (0054) a product that
    may have no listing: exactly one of `listing_id` and `product_id` is set
    (`ck_comparables_owner`). At most 10 other sellers' products of the same product type, the
    seller's own item and the search terms, each in the frozen competitor model's JSON
    (`api/v1/schemas/competitors.py`), prices as given (amount text plus currency). One row per
    refresh job; the newest 10 per owner are kept. `own_price` is the own price that was used,
    with its source and time (`services/market_data/own_price.py`)."""

    __tablename__ = "comparables"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_comparables")),
        anchor("comparables"),
        UniqueConstraint("tenant_id", "job_run_id", name=conv("uq_comparables_job_run_id")),
        tenant_fk("comparables"),
        to_row("comparables", "listing_id", "listings", ondelete="CASCADE"),
        to_row("comparables", "marketplace_account_id", "marketplace_accounts"),
        to_row("comparables", "job_run_id", "job_runs", ondelete="SET NULL (job_run_id)"),
        to_row("comparables", "product_id", "products", ondelete="CASCADE"),
        Index(
            conv("ix_comparables_listing"),
            "tenant_id",
            "listing_id",
            text("fetched_at DESC"),
        ),
        Index(conv("ix_comparables_marketplace_account"), "tenant_id", "marketplace_account_id"),
        Index(
            conv("ix_comparables_product"),
            "tenant_id",
            "product_id",
            text("fetched_at DESC"),
            postgresql_where=text("product_id IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    listing_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    product_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    marketplace_account_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    job_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    anchor_sku: Mapped[str] = mapped_column(Text)
    anchor_asin: Mapped[str | None] = mapped_column(Text)
    query: Mapped[list[Any]] = mapped_column(JSONB, server_default=EMPTY_LIST)
    own: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    own_price: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    items: Mapped[list[Any]] = mapped_column(JSONB, server_default=EMPTY_LIST)
    pricing: Mapped[str] = mapped_column(Text)
    cannot_measure: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=EMPTY_TEXT_ARRAY)
    partial: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_at_column()


class FeeTable(TenantScoped, Base):
    """A brand's own fee table for one marketplace and category (Q37: tenant-owned, nothing
    seeded; a missing pair reads `not_set`). `id` has no server default: the service derives it
    (uuid5). `rules` is opaque here (the API's `FeeRules` checks it) and never granted to the read
    roles. `version` starts at 1 and goes up by one per saved change."""

    __tablename__ = "fee_tables"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_fee_tables")),
        anchor("fee_tables"),
        UniqueConstraint("tenant_id", "marketplace", "category", name=conv("uq_fee_tables_pair")),
        tenant_fk("fee_tables"),
        to_membership("fee_tables", "updated_by"),
        Index(conv("ix_fee_tables_updated_by"), "tenant_id", "updated_by"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid)
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    marketplace: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(Text)
    rules: Mapped[dict[str, Any]] = mapped_column(JSONB)
    version: Mapped[int] = mapped_column(Integer)
    updated_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    updated_at: Mapped[datetime] = updated_at_column()
    created_at: Mapped[datetime] = created_at_column()
