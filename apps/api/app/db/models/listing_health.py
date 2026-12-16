"""The V2 listing-health tables of revisions 0042_v2_listing_health (Week 1 plan TL:449-463) and
0046_v2_week1_v11 (the v1.1 columns, the `validated` fix state, `fix_events` and
`marketplace_capabilities`).

Platform: `evaluation_dimensions`, `evaluation_checks` (no tenant, versioned by
`checks_version`). Tenant: `listing_snapshots` (append-only by grant), `health_scans` and
`health_check_results` (append-only: the `listing_health_append_only()` guard), `health_issues`
and `optimization_versions` (the forward-only `optimization_versions_guard()`). Columns, defaults, keys and indexes mirror the revision under the same names;
the CHECK constraints, guards, grants and RLS policies live only in `alembic/sql/0042/` and
`alembic/sql/0046/` (and the phase A lists of the 0046 revision)."""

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
    Identity,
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
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.elements import conv

from app.db.base import Base
from app.db.models._tenant import TenantScoped
from app.db.models.tenancy import (
    anchor,
    created_at_column,
    id_column,
    tenant_fk,
    to_row,
    updated_at_column,
)

EMPTY_TEXT_ARRAY = text("'{}'::text[]")
EMPTY_OBJECT = text("'{}'::jsonb")
EMPTY_LIST = text("'[]'::jsonb")
# = the 0046 revision's BAND_COMMENT (alembic check compares column comments)
BAND_COMMENT = (
    "The overall band: the worse of Content Quality (content_band) and the compliance gate. "
    "score, coverage and confidence are Content Quality."
)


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
        # 0047 (built CONCURRENTLY): the monitor's daily event window per account (created_at)
        Index(
            conv("ix_listing_snapshots_account_created"),
            "tenant_id",
            "marketplace_account_id",
            "created_at",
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
    # 0046 (DOC:398, 402): field path -> hex sha256, and the `NormalisedError` items; NULL on
    # rows written before 0046 (not recorded); never granted to the read roles
    field_digests: Mapped[dict[str, str] | None] = mapped_column(JSONB(none_as_null=True))
    normalised_errors: Mapped[list[Any] | None] = mapped_column(JSONB(none_as_null=True))


class HealthScan(TenantScoped, Base):
    """One finished listing-health scan (TL:456-457), of a draft version or of a snapshot.
    Append-only: inserted once when the scan ends (`created_at`), never updated; the only change
    the guard lets through is the job-retention `job_run_id` SET NULL."""

    __tablename__ = "health_scans"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_health_scans")),
        anchor("health_scans"),
        UniqueConstraint("tenant_id", "job_run_id", name=conv("uq_health_scans_job_run_id")),
        tenant_fk("health_scans"),
        to_row("health_scans", "listing_id", "listings"),
        to_row("health_scans", "listing_version_id", "listing_versions"),
        ForeignKeyConstraint(
            ["listing_id", "listing_version_id"],
            ["listing_versions.listing_id", "listing_versions.id"],
            name=conv("fk_health_scans_listing_id_listing_version_id"),
        ),
        to_row("health_scans", "snapshot_id", "listing_snapshots"),
        ForeignKeyConstraint(
            ["tenant_id", "previous_scan_id"],
            ["health_scans.tenant_id", "health_scans.id"],
            name=conv("fk_health_scans_previous_scan_id"),
        ),
        to_row("health_scans", "job_run_id", "job_runs", ondelete="SET NULL (job_run_id)"),
        Index(conv("ix_health_scans_listing"), "tenant_id", "listing_id", text("created_at DESC")),
        Index(
            conv("ix_health_scans_snapshot"), "tenant_id", "snapshot_id", text("created_at DESC")
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    listing_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    listing_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    snapshot_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reason: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    job_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    previous_scan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    engine_version: Mapped[str | None] = mapped_column(Text)
    checks_version: Mapped[int | None] = mapped_column(Integer)
    model_versions: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    score: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    band: Mapped[str | None] = mapped_column(Text, comment=BAND_COMMENT)
    coverage: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    confidence: Mapped[str | None] = mapped_column(Text)
    hard_gates: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=EMPTY_TEXT_ARRAY)
    not_measured: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=EMPTY_TEXT_ARRAY)
    data_as_of: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # the HealthReport document; never granted to the read roles
    report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    input_digest: Mapped[bytes | None] = mapped_column(LargeBinary)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4), server_default=text("0"))
    created_at: Mapped[datetime] = created_at_column()
    # 0046 (v1.1 report split): Content Quality's band and the compliance section; NULL on rows
    # written before 0046 or by an engine without the split
    content_band: Mapped[str | None] = mapped_column(Text)
    compliance_score: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    compliance_state: Mapped[str | None] = mapped_column(Text)
    compliance_coverage: Mapped[Decimal | None] = mapped_column(Numeric(5, 4))
    category_pack_version: Mapped[int | None] = mapped_column(Integer)


class HealthCheckResult(TenantScoped, Base):
    """One check's result in one scan (TL:458-459); append-only, inserted with its scan row."""

    __tablename__ = "health_check_results"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_health_check_results")),
        anchor("health_check_results"),
        UniqueConstraint(
            "tenant_id", "scan_id", "check_id", name=conv("uq_health_check_results_scan_check")
        ),
        tenant_fk("health_check_results"),
        to_row("health_check_results", "scan_id", "health_scans"),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    scan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    check_id: Mapped[str] = mapped_column(Text)
    dimension: Mapped[str] = mapped_column(Text)
    result: Mapped[str] = mapped_column(Text)
    score: Mapped[int | None] = mapped_column(SmallInteger)
    status: Mapped[str | None] = mapped_column(Text)
    # the EvidenceItem list; never granted to the read roles
    evidence: Mapped[list[Any]] = mapped_column(JSONB, server_default=EMPTY_LIST)
    source: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = created_at_column()


class HealthIssue(TenantScoped, Base):
    """One issue a scan reported (TL:461). `approval_required` is always true; app_rw changes only
    `status` and the Inbox link; `recommendation` and `fix` are never granted to the read roles."""

    __tablename__ = "health_issues"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_health_issues")),
        anchor("health_issues"),
        UniqueConstraint(
            "tenant_id", "scan_id", "issue_key", name=conv("uq_health_issues_scan_issue")
        ),
        tenant_fk("health_issues"),
        to_row("health_issues", "scan_id", "health_scans"),
        to_row(
            "health_issues",
            "listing_issue_id",
            "listing_issues",
            ondelete="SET NULL (listing_issue_id)",
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    scan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    issue_key: Mapped[str] = mapped_column(Text)
    check_ids: Mapped[list[str]] = mapped_column(ARRAY(Text))
    severity: Mapped[str] = mapped_column(Text)
    impact: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    effort: Mapped[int] = mapped_column(SmallInteger)
    priority: Mapped[Decimal] = mapped_column(Numeric(4, 3))
    root_cause: Mapped[str | None] = mapped_column(Text)
    label: Mapped[str] = mapped_column(Text)
    recommendation: Mapped[str] = mapped_column(Text)
    approval_required: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    status: Mapped[str] = mapped_column(Text, server_default=text("'open'"))
    fix: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # the Inbox mirror (v2-3), cleared when that Inbox row is deleted
    listing_issue_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()


OPEN_FIX_STATES_WHERE = "state IN ('proposed', 'validated', 'approved', 'published')"


class OptimizationVersion(TenantScoped, Base):
    """One proposed fix of a listing (TL:463), from its before-version to its after-version; the
    state moves forward only, and `approved` needs an approved after-version."""

    __tablename__ = "optimization_versions"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_optimization_versions")),
        anchor("optimization_versions"),
        tenant_fk("optimization_versions"),
        to_row("optimization_versions", "listing_id", "listings"),
        to_row("optimization_versions", "before_version_id", "listing_versions"),
        to_row("optimization_versions", "after_version_id", "listing_versions"),
        ForeignKeyConstraint(
            ["listing_id", "before_version_id"],
            ["listing_versions.listing_id", "listing_versions.id"],
            name=conv("fk_optimization_versions_listing_id_before_version_id"),
        ),
        ForeignKeyConstraint(
            ["listing_id", "after_version_id"],
            ["listing_versions.listing_id", "listing_versions.id"],
            name=conv("fk_optimization_versions_listing_id_after_version_id"),
        ),
        to_row("optimization_versions", "before_scan_id", "health_scans"),
        to_row("optimization_versions", "after_scan_id", "health_scans"),
        to_row("optimization_versions", "verify_scan_id", "health_scans"),
        # 0046: the key fix_events references, so an event names its fix's own listing
        UniqueConstraint(
            "tenant_id",
            "id",
            "listing_id",
            name=conv("uq_optimization_versions_tenant_id_id_listing_id"),
        ),
        Index(
            conv("uq_optimization_versions_open"),
            "tenant_id",
            "listing_id",
            unique=True,
            postgresql_where=text(OPEN_FIX_STATES_WHERE),
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    listing_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    before_version_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    after_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    before_digest: Mapped[bytes] = mapped_column(LargeBinary)
    after_digest: Mapped[bytes | None] = mapped_column(LargeBinary)
    before_scan_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    after_scan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verify_scan_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    state: Mapped[str] = mapped_column(Text, server_default=text("'proposed'"))
    proposed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()")
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_at_column()
    updated_at: Mapped[datetime] = updated_at_column()
    # 0046: when the fix passed its safety checks (state `validated`); frozen after `proposed`
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class FixEvent(TenantScoped, Base):
    """One thing that happened to a fix (0046; DOC:283, 379, 389, 411): a `state` move (written
    by the log trigger), the `request` (the listing's prior status, reason and approval pointer,
    recorded only), a `validation` round, a `seller_edit` or `feedback`. Append-only (the 0042/07
    guard); `seq` is the replay order; `actor_user_id` and `job_run_id` are soft references."""

    __tablename__ = "fix_events"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_fix_events")),
        anchor("fix_events"),
        tenant_fk("fix_events"),
        # the fix, on its own listing
        ForeignKeyConstraint(
            ["tenant_id", "fix_id", "listing_id"],
            [
                "optimization_versions.tenant_id",
                "optimization_versions.id",
                "optimization_versions.listing_id",
            ],
            name=conv("fk_fix_events_fix_id"),
        ),
        to_row("fix_events", "listing_id", "listings"),
        ForeignKeyConstraint(
            ["listing_id", "prior_approved_version_id"],
            ["listing_versions.listing_id", "listing_versions.id"],
            name=conv("fk_fix_events_listing_id_prior_approved_version_id"),
        ),
        ForeignKeyConstraint(
            ["listing_id", "version_id"],
            ["listing_versions.listing_id", "listing_versions.id"],
            name=conv("fk_fix_events_listing_id_version_id"),
        ),
        Index(conv("ix_fix_events_fix"), "tenant_id", "fix_id", "seq"),
        Index(conv("ix_fix_events_listing"), "tenant_id", "listing_id", text("created_at DESC")),
    )

    id: Mapped[uuid.UUID] = id_column()
    tenant_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    fix_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    listing_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=True))
    kind: Mapped[str] = mapped_column(Text)
    from_state: Mapped[str | None] = mapped_column(Text)
    to_state: Mapped[str | None] = mapped_column(Text)
    round: Mapped[int | None] = mapped_column(SmallInteger)
    prior_status: Mapped[str | None] = mapped_column(Text)
    prior_status_reason: Mapped[str | None] = mapped_column(Text)
    prior_approved_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    issue_keys: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    target_fields: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    # listing text and the seller's words: never granted to the read roles
    validation: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    passed: Mapped[bool | None] = mapped_column(Boolean)
    changes: Mapped[list[Any] | None] = mapped_column(JSONB(none_as_null=True))
    report: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    changed_paths: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    reason_code: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text)
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), server_default=text("0"))
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    job_run_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created_at_column()


class MarketplaceCapability(Base):
    """One cell of the API capability matrix (0046; DOC:335): what `marketplace` lets Kuinn do
    for `capability`, versioned per pair (content immutable, only `is_current` moves, never
    deleted). Platform data: no tenant, no RLS, written only by the `capabilities load` CLI."""

    __tablename__ = "marketplace_capabilities"
    __table_args__ = (
        PrimaryKeyConstraint("id", name=conv("pk_marketplace_capabilities")),
        UniqueConstraint(
            "marketplace", "capability", "version", name=conv("uq_marketplace_capabilities_key")
        ),
        Index(
            conv("uq_marketplace_capabilities_current"),
            "marketplace",
            "capability",
            unique=True,
            postgresql_where=text("is_current"),
        ),
    )

    id: Mapped[uuid.UUID] = id_column()
    marketplace: Mapped[str] = mapped_column(Text)
    capability: Mapped[str] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer)
    access: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    fields: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=EMPTY_TEXT_ARRAY)
    restrictions: Mapped[str | None] = mapped_column(Text)
    rate_limit: Mapped[str | None] = mapped_column(Text)
    effective_from: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    is_current: Mapped[bool] = mapped_column(Boolean)
    created_at: Mapped[datetime] = created_at_column()
