"""`marketplace_accounts` (DATABASE.md §5.5), `images` (§5.2), `image_candidates` (SI7, 0018),
`photo_links` (G2, 0040) and `batches` (§5.3). Columns, defaults, keys and indexes mirror the revisions under the same names;
the CHECK constraints live only in the revisions."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, deferred, mapped_column
from sqlalchemy.sql.elements import conv

from app.db.base import Base, request_id_column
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

EMPTY_OBJECT = text("'{}'::jsonb")
# T31 (DATABASE.md:1015): one live seller account, one tenant, across all tenants. The repository
# maps a violation of this index to `SellerLiveElsewhere` by this name.
UQ_MA_SELLER_LIVE = "uq_marketplace_accounts_marketplace_seller_id"


class MarketplaceAccount(TenantScoped, Base):
    __tablename__ = "marketplace_accounts"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_marketplace_accounts")),
        anchor("marketplace_accounts"),
        # the `(marketplace_account_id, marketplace)` target on listings
        UniqueConstraint("id", "marketplace", name=conv("uq_ma_id_marketplace")),
        tenant_fk("marketplace_accounts"),
        to_membership("marketplace_accounts", "connected_by_user_id"),
        to_membership("marketplace_accounts", "settings_updated_by"),
        Index(
            conv("uq_marketplace_accounts_tenant_id_marketplace"),
            "tenant_id",
            "marketplace",
            unique=True,
            postgresql_where=text("status <> 'revoked'"),
        ),
        # T31: one seller account, one tenant (global by design)
        Index(
            conv(UQ_MA_SELLER_LIVE),
            "marketplace",
            "seller_id",
            unique=True,
            postgresql_where=text("status <> 'revoked'"),
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    marketplace: Mapped[str] = mapped_column(Text)
    seller_id: Mapped[str] = mapped_column(Text)
    region: Mapped[str | None] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'::text[]"))
    # KMS-wrapped AES-256-GCM token (invariant 6): never loaded unless asked for, never granted
    # to the read-only roles, decrypted only inside an adapter call.
    token_enc: Mapped[bytes | None] = deferred(mapped_column(LargeBinary))
    kms_key_version: Mapped[str | None] = mapped_column(Text)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_refresh_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    connected_by_user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    status: Mapped[str] = mapped_column(Text, server_default=text("'active'"))
    status_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    needs_reconnect_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_refresh_error_code: Mapped[str | None] = mapped_column(Text)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=EMPTY_OBJECT)
    settings_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    settings_updated_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class Image(TenantScoped, Base):
    __tablename__ = "images"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_images")),
        anchor("images"),
        UniqueConstraint("tenant_id", "storage_key", name=conv("uq_images_tenant_id_storage_key")),
        tenant_fk("images"),
        to_row("images", "product_id", "products"),
        to_row("images", "colourway_id", "product_colourways", ondelete="RESTRICT"),
        # product_id is the colourway's style (MATCH SIMPLE: no colourway, no check)
        ForeignKeyConstraint(
            ["colourway_id", "product_id"],
            ["product_colourways.id", "product_colourways.style_product_id"],
            ondelete="RESTRICT",
            name=conv("fk_images_colourway_id_product_id"),
        ),
        Index(
            conv("ix_images_product_id"), "product_id", postgresql_where=text("deleted_at IS NULL")
        ),
        Index(conv("ix_images_tenant_id_status"), "tenant_id", "status"),
        Index(
            conv("ix_images_tenant_id_colourway_id"),
            "tenant_id",
            "colourway_id",
            postgresql_where=text("colourway_id IS NOT NULL"),
        ),
        Index(
            conv("images_one_main"),
            "product_id",
            "colourway_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
            postgresql_where=text("slot = 'main' AND deleted_at IS NULL"),
        ),
        # 0015 (ADR-0026): one public name across tenants
        Index(
            conv("images_public_id_uq"),
            "public_id",
            unique=True,
            postgresql_where=text("public_id IS NOT NULL"),
        ),
        # 0018 (SI7): the image this one was made from; cleared, never repointed
        to_row("images", "parent_image_id", "images", ondelete="SET NULL (parent_image_id)"),
        # 0023 (SI12): one live Back and one live Close-up per product and colourway
        Index(
            conv("images_one_role"),
            "product_id",
            "colourway_id",
            "role",
            unique=True,
            postgresql_nulls_not_distinct=True,
            postgresql_where=text("role IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    product_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    colourway_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # an object key, never a URL; signed at read time
    storage_key: Mapped[str] = mapped_column(Text)
    slot: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'uploaded'"))
    metadata_: Mapped[dict[str, Any]] = mapped_column(
        "metadata", JSONB, server_default=EMPTY_OBJECT
    )
    compliance_status: Mapped[str] = mapped_column(Text, server_default=text("'pending'"))
    image_report_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    position: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    source_url: Mapped[str | None] = mapped_column(Text)
    content_hash: Mapped[str | None] = mapped_column(Text)
    mime_type: Mapped[str | None] = mapped_column(Text)
    width_px: Mapped[int | None] = mapped_column(Integer)
    height_px: Mapped[int | None] = mapped_column(Integer)
    bytes: Mapped[int | None] = mapped_column(BigInteger)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 0015 (ADR-0026): the EXIF-free copy in the private bucket, and the public copy's name.
    # A deleted row keeps `public_id` as a tombstone (CP16).
    clean_content_hash: Mapped[str | None] = mapped_column(Text)
    clean_mime_type: Mapped[str | None] = mapped_column(Text)
    public_id: Mapped[str | None] = mapped_column(Text)
    public_written_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # 0018 (SI7, ADR-0030): write-once provenance. `candidate_id` has no FK (CP-D3).
    origin: Mapped[str] = mapped_column(Text, server_default=text("'seller'"))
    parent_image_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    candidate_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # 0023 (SI12): `back` | `close_up` on a `secondary` image (ck_images_role); null otherwise
    role: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


# The failures a seller may retry: they stay outside the cache index (CP-D19). `source_changed`
# is a source that changed or went away before the candidate could be made or accepted: a state,
# not a verdict on the pixels, so the same photo asked for again is a new candidate.
RETRYABLE_FAILURES = ("model_failed", "credit_used_up", "budget", "source_changed")
# An accepted row is provenance, not a cache entry (0030, ADR-0030 amendment 2026-11-11): it
# answers a create only while its image is still the live main it became (the service checks),
# so the same pixels asked for again after that image was replaced or deleted, or for another
# colourway, get a new candidate.
CANDIDATE_CACHE_WHERE = (
    "status <> 'accepted' AND NOT (status = 'failed' AND failure_reason IN "
    "('model_failed', 'credit_used_up', 'budget', 'source_changed'))"
)


class ImageCandidate(TenantScoped, Base):
    """A proposed product image (SI7). Never read by the `images` readers: it becomes an image only
    when the seller accepts it."""

    __tablename__ = "image_candidates"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_image_candidates")),
        anchor("image_candidates"),
        tenant_fk("image_candidates"),
        to_row("image_candidates", "product_id", "products"),
        to_row("image_candidates", "colourway_id", "product_colourways", ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["colourway_id", "product_id"],
            ["product_colourways.id", "product_colourways.style_product_id"],
            ondelete="RESTRICT",
            name=conv("fk_image_candidates_colourway_id_product_id"),
        ),
        to_row("image_candidates", "source_image_id", "images"),
        to_row("image_candidates", "accepted_image_id", "images"),
        to_membership("image_candidates", "created_by"),
        to_membership("image_candidates", "decided_by"),
        Index(
            conv("uq_image_candidates_cache"),
            "tenant_id",
            "product_id",
            "kind",
            "source_hash",
            "generator_key",
            unique=True,
            postgresql_where=text(CANDIDATE_CACHE_WHERE),
        ),
        Index(
            conv("ix_image_candidates_product"),
            "tenant_id",
            "product_id",
            text("created_at DESC"),
        ),
        Index(conv("ix_image_candidates_tenant_id_created_at"), "tenant_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    product_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    colourway_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source_image_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text, server_default=text("'queued'"))
    failure_reason: Mapped[str | None] = mapped_column(Text)
    # sha256 of the source's clean copy (or of the size chart); never granted to the read roles
    source_hash: Mapped[str] = mapped_column(Text)
    generator_key: Mapped[str] = mapped_column(Text)
    storage_key: Mapped[str | None] = mapped_column(Text)
    mime_type: Mapped[str | None] = mapped_column(Text)
    width_px: Mapped[int | None] = mapped_column(Integer)
    height_px: Mapped[int | None] = mapped_column(Integer)
    fidelity_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    served_provider: Mapped[str | None] = mapped_column(Text)
    # soft reference, no FK: agent_runs is pruned at 13 months, a candidate lives with its product
    agent_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), server_default=text("0"))
    job_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    accepted_image_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


PHOTO_LINKS_WAITING_WHERE = "status IN ('queued', 'fetching')"


class PhotoLink(TenantScoped, Base):
    """A photo link a bulk import named for a product (G2): downloaded in the background and
    stored through the upload path. `url` and `url_hash` are never granted to the read roles."""

    __tablename__ = "photo_links"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_photo_links")),
        anchor("photo_links"),
        tenant_fk("photo_links"),
        to_row("photo_links", "product_id", "products"),
        to_row("photo_links", "colourway_id", "product_colourways", ondelete="RESTRICT"),
        ForeignKeyConstraint(
            ["colourway_id", "product_id"],
            ["product_colourways.id", "product_colourways.style_product_id"],
            ondelete="RESTRICT",
            name=conv("fk_photo_links_colourway_id_product_id"),
        ),
        to_row("photo_links", "image_id", "images"),
        to_membership("photo_links", "requested_by"),
        Index(
            conv("uq_photo_links_dedupe"),
            "tenant_id",
            "product_id",
            "colourway_id",
            "url_hash",
            unique=True,
            postgresql_nulls_not_distinct=True,
        ),
        Index(conv("ix_photo_links_import_rows"), "tenant_id", "import_id", "row_number"),
        Index(
            conv("ix_photo_links_waiting"),
            "tenant_id",
            "product_id",
            postgresql_where=text(PHOTO_LINKS_WAITING_WHERE),
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    product_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    colourway_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # the seller's link as typed (it may carry a signed token: never logged)
    url: Mapped[str] = mapped_column(Text)
    # sha256 of the direct-download link the fetcher opens; never granted to the read roles
    url_hash: Mapped[str] = mapped_column(Text)
    source_column: Mapped[str] = mapped_column(Text)
    position: Mapped[int] = mapped_column(SmallInteger)
    status: Mapped[str] = mapped_column(Text, server_default=text("'queued'"))
    problem: Mapped[str | None] = mapped_column(Text)
    http_status: Mapped[int | None] = mapped_column(SmallInteger)
    file_type: Mapped[str | None] = mapped_column(Text)
    image_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # soft references, no FK: imports and job rows are pruned sooner than a link
    import_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    row_number: Mapped[int | None] = mapped_column(Integer)
    requested_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    job_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


class Batch(TenantScoped, Base):
    __tablename__ = "batches"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_batches")),
        anchor("batches"),
        tenant_fk("batches"),
        to_membership("batches", "created_by_user_id"),
        Index(
            conv("ix_batches_tenant_id_created_at"),
            "tenant_id",
            text("created_at DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    kind: Mapped[str] = mapped_column(Text)
    item_count: Mapped[int] = mapped_column(Integer)
    created_by_user_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    # soft reference: imports is 0003; set only on a `generate` batch
    import_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    request_id: Mapped[str | None] = request_id_column()
    created_at: Mapped[datetime] = created_at_column()


class BatchItem(TenantScoped, Base):
    """One bulk-draft item of a `generate` batch (0046; DOC:302-305): a product on a marketplace,
    its state, skip reason, error (temporary or permanent), tries, backoff time and cost. Kept
    with its batch after `job_runs` is pruned (`job_run_id` is a soft reference); deleting the
    listing clears only `listing_id`. app_rw updates the progress columns only; only the purges
    delete."""

    __tablename__ = "batch_items"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_batch_items")),
        anchor("batch_items"),
        UniqueConstraint("tenant_id", "batch_id", "position", name=conv("uq_batch_items_position")),
        UniqueConstraint(
            "tenant_id",
            "batch_id",
            "product_id",
            "marketplace",
            name=conv("uq_batch_items_item"),
        ),
        tenant_fk("batch_items"),
        to_row("batch_items", "batch_id", "batches"),
        to_row("batch_items", "listing_id", "listings", ondelete="SET NULL (listing_id)"),
        to_row("batch_items", "product_id", "products"),
        Index(conv("ix_batch_items_state"), "tenant_id", "batch_id", "state", "position"),
        Index(
            conv("ix_batch_items_job"),
            "tenant_id",
            "job_run_id",
            postgresql_where=text("job_run_id IS NOT NULL"),
        ),
        Index(
            conv("ix_batch_items_listing"),
            "tenant_id",
            "listing_id",
            postgresql_where=text("listing_id IS NOT NULL"),
        ),
        Index(
            conv("ix_batch_items_retry"),
            "tenant_id",
            "next_attempt_at",
            postgresql_where=text("state = 'queued' AND next_attempt_at IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    batch_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    position: Mapped[int] = mapped_column(Integer)
    product_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    marketplace: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(Text, server_default=text("'queued'"))
    skip_reason: Mapped[str | None] = mapped_column(Text)
    error_code: Mapped[str | None] = mapped_column(Text)
    retryable: Mapped[bool | None] = mapped_column(Boolean)
    # the seller-facing reason: never granted to the read roles
    message: Mapped[str | None] = mapped_column(Text)
    listing_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    job_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    attempts: Mapped[int] = mapped_column(SmallInteger, server_default=text("0"))
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), server_default=text("0"))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
