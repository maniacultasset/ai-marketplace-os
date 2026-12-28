"""The V2 listing-health repositories (migration 0042; Week 1 plan TL:108), thin on purpose: only
the calls v2-0 needs or its tests use. Later steps add their own (v2-1 snapshots, v2-3 scans and
issues, v2-5 fixes).

- `ListingSnapshotRepository`: `add`, `get`; v2-1 adds `latest_for_skus` (the newest row per SKU,
  one `DISTINCT ON` query) and `add_many` (one multi-row INSERT). Snapshots are append-only by
  grant.
- `HealthScanRepository`: `add_finished`, the scan row's one write (an INSERT ... ON CONFLICT (id)
  DO NOTHING, so a replayed job writes nothing new), and `get`.
- `HealthCheckResultRepository.add_many`, `HealthIssueRepository.add_many`.
- `OptimizationVersionRepository.get`; v2-5 (T10) adds the fix writes: `add_proposed`,
  `set_after`, `move`, `set_verify_scan` (each one guarded `UPDATE ... RETURNING id` that answers
  whether it wrote; the `optimization_versions_guard` trigger is the second line), and the reads
  `open_for_listing`, `by_after_version`, `page`. Only this class and
  `HealthIssueRepository.dismiss_for_row` (`status`) issue an UPDATE here.

v2-3 (T10) adds the scan service's reads. A scan has no row while it is queued or running (the
row is inserted once, when its job ends), so its live state is read from `job_runs` (kind
`health_scan`):
- `HealthScanRepository.live_for_target` (a draft target matches on the job's `listing_id`, as
  `ux_job_runs_live` does; a snapshot target on the payload's `snapshot_id`), `count_live`,
  `get_view` (the row when written, else its job), `reusable` (a `succeeded` scan of the same
  input digest, definitions and engine version), `page` (finished scans, newest first; a listing's page includes the scans of
  its snapshots);
- `HealthCheckResultRepository.for_scan`, `HealthIssueRepository.for_scan`;
- `ListingSnapshotRepository.latest_for_listing` / `latest_for_listings`.

v2-4 (T6, T7) adds the monitor's reads: `ListingSnapshotRepository.monitored_latest`,
`changed_since` (every row of an account's event window, each with the SKU's previous row, as
`SnapshotSide` pairs for `compare_snapshots`; V2-W2 design 6.4), `latest_sides`,
`drift_baselines` (design 5.4, through the pure `adopted_rows` and `pick_drift_baseline`), `latest_suppressed` (B7), `monitored_count`; `HealthScanRepository.
scanned_snapshot_ids` (rows plus scan jobs naming the snapshot), `by_job`, `previous_for_sku` (the
score-drop baseline), `monitor_scans_since`; and the platform read `monitor_targets` (ids only).

W4 FE-06 adds `HealthScanRepository.latest_for_listings` (each listing's newest finished scan, one
`DISTINCT ON` query, for the listings list).

`health_scans` and `health_check_results` are append-only (the `listing_health_append_only()`
guard, and app_rw holds no UPDATE or DELETE): their repositories refuse the base `update_one`,
and nothing here issues an UPDATE or DELETE on them.
"""

from __future__ import annotations

import builtins
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any, Final, NoReturn
from uuid import UUID

from mkos_schemas.health import INSUFFICIENT_DATA
from sqlalchemy import (
    Text,
    Uuid,
    and_,
    any_,
    exists,
    func,
    insert,
    literal,
    literal_column,
    null,
    or_,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased

from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.integrity import to_conflict
from app.db.models.catalog_assets import MarketplaceAccount
from app.db.models.listing_health import (
    HealthCheckResult,
    HealthIssue,
    HealthScan,
    ListingSnapshot,
    OptimizationVersion,
)
from app.db.models.listings import Listing, ListingVersion
from app.db.models.market import ListingKeywordSet
from app.db.models.ops import JobRun
from app.db.models.tenancy import Tenant
from app.repositories.base import TenantScopedRepository
from app.repositories.market import ListingKeywordSetRepository

__all__ = [
    "FIX_STATES",
    "OPEN_FIX_STATES",
    "SCAN_ENTITY",
    "SCAN_REASONS",
    "SCAN_STATUSES",
    "SENT_FIX_STATES",
    "HealthCheckResultRepository",
    "HealthIssueRepository",
    "HealthScanRepository",
    "LatestScan",
    "LatestSnapshot",
    "ListingSnapshotRepository",
    "MonitorScanRow",
    "MonitoredSku",
    "OptimizationVersionRepository",
    "ScanView",
    "SnapshotEventRow",
    "SnapshotSide",
    "adopted_rows",
    "monitor_targets",
    "pick_drift_baseline",
]

# the `ck_health_scans_reason` and `ck_health_scans_status` values (0042/05)
SCAN_REASONS: Final = frozenset({"creation_gate", "manual", "bulk", "monitor", "fix_verify"})
SCAN_STATUSES: Final = frozenset({"succeeded", "unavailable", "failed"})
# the `job_runs.entity_type` of a scan job (its `entity_id` is the pre-drawn scan id)
SCAN_ENTITY: Final = "health_scan"
SCAN_KIND: Final = "health_scan"
# v2-6: a scan job's `result_json[KEYWORD_ANSWER]`, `{"answer": "found"|"none"|"thin",
# "listing_version_id"}`, written by `keyword_store.keyword_answer`
KEYWORD_ANSWER: Final = "keywords"
NO_KEYWORDS: Final = "none"
THIN_SCAN: Final = "thin"  # it read too little to say anything about the listing's keywords
# the `ck_optimization_versions_state` values (0042/09, 0046 phase A1) and the time column each state
# stamps; `validated` (0046) is open, as `uq_optimization_versions_open`. Nothing moves a fix to
# `validated` yet (the fix-safety lane writes the passing validation event first).
FIX_STATES: Final = frozenset(
    {
        "proposed",
        "validated",
        "approved",
        "rejected",
        "published",
        "verified_live",
        "verify_failed",
    }
)
OPEN_FIX_STATES: Final = ("proposed", "validated", "approved", "published")
# a fix whose version the marketplace accepted
SENT_FIX_STATES: Final = frozenset({"published", "verified_live", "verify_failed"})
FIX_STAMPS: Final = {
    "validated": "validated_at",
    "approved": "approved_at",
    "published": "published_at",
    "verified_live": "verified_at",
    "verify_failed": "verified_at",
}
DIGEST_BYTES: Final = 32
NULL_JSONB: Final = ("changes", "field_digests", "normalised_errors")
"""The nullable `listing_snapshots` jsonb columns `add_many` writes as SQL NULL when None."""
LIVE_JOB: Final = ("queued", "running")
# v2-4: the tenants a monitor pass runs for
MONITOR_TENANTS: Final = ("trial", "active")


def _uuid(name: str, value: object) -> UUID:
    if not isinstance(value, UUID):
        raise ValueError(f"{name} must be a UUID")
    return value


def _append_only(table: str) -> NoReturn:
    raise TypeError(f"{table} is append-only: a row is inserted once and never updated")


@dataclass(frozen=True, slots=True)
class LatestSnapshot:
    """v2-1 T15/T18: the newest `listing_snapshots` row of one SKU, as the write rule (D5) and
    `changes` read it. `price` is the row's B2C price, picked by the caller's `price_of`."""

    id: UUID
    seller_sku: str
    content_digest: bytes
    statuses: tuple[str, ...]
    suppressed: bool
    issue_codes: frozenset[str]
    price: Decimal | None
    fetched_at: datetime
    content: dict[str, Any]
    attributes: dict[str, Any]
    # v2-5 W2-B (CR6): the Kuinn listing the row names, so a newly adopted SKU gets a new row
    listing_id: UUID | None = None
    # V2 week 2 (T52): None is unknown, never a change
    asin: str | None = None
    # T51: the row's `changes.missing_facts` (`services.listing_snapshots.missing_facts`)
    missing_facts: dict[str, Any] = field(default_factory=dict)
    # T53: what the marketplace itself showed, as compare keys; a missing one is not known
    shown: dict[str, str] = field(default_factory=dict)
    # V2 week 2: on the database's clock, to compare with the time an item was not found
    created_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SnapshotListRow:
    """v2-1 T28: one SKU's newest row for the snapshot list: no raw `attributes`, `issues`,
    `offers` or `changes` leave here but the offers the caller prices (`price_of`)."""

    id: UUID
    marketplace_account_id: UUID
    marketplace: str
    seller_sku: str
    asin: str | None
    listing_id: UUID | None
    origin: str
    product_type: str | None
    statuses: tuple[str, ...]
    suppressed: bool
    suppressed_signal: str | None
    title: str | None
    price: Decimal | None
    content_digest: bytes
    fetched_at: datetime


MISSING_FACTS: Final = "missing_facts"
"""T51: the key of `listing_snapshots.changes` with the facts gone from the listing."""
EnforcedOf = Callable[[Any], dict[str, str]]
"""Reads a stored `issues` value (the caller passes `registry.snapshot_enforced`)."""
ShownOf = Callable[[Any], dict[str, str]]
"""T53: compare keys from stored offers (the caller passes `registry.snapshot_shown_keys`)."""


@dataclass(frozen=True, slots=True)
class SnapshotSide:
    """V2-W2 design 5.2: one `listing_snapshots` row as `compare_snapshots` reads it. `created_at`
    is the DB clock (the freshness rule, 5.4); `fetched_at` the app clock, never compared with an
    issue time. `field_digests` and `normalised_errors` are None when the row did not record them
    (every row before the Week 1 train, or an oversize map): None means unknown, never changed.
    `price` is the row's B2C price as text, read by the caller's `price_of`; `stock` the units it
    recorded, only when the caller passes `stock_of` (None: not known); `enforced` what the
    marketplace does to the listing (`{kind: reason}`, T42), only when it passes `enforced_of`;
    `asin` the marketplace's own product number as read (T52; None: not known); `missing_facts`
    what the write rule noted as gone from the listing (T51; empty on every older row); `shown`
    the title and image the marketplace itself showed, as compare keys, only when the caller
    passes `shown_of` (T53; a missing one is not known)."""

    snapshot_id: UUID
    created_at: datetime
    fetched_at: datetime
    content_digest: bytes
    field_digests: dict[str, str] | None
    normalised_errors: tuple[dict[str, Any], ...] | None
    statuses: tuple[str, ...]
    suppressed: bool
    price: str | None
    stock: int | None = None
    enforced: dict[str, str] | None = None
    asin: str | None = None
    missing_facts: dict[str, Any] = field(default_factory=dict)
    shown: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SnapshotEventRow:
    """V2-W2 design 6.4: one `listing_snapshots` row with the SKU's row before it (by
    `(fetched_at, id)`, the `ix_listing_snapshots_sku` order; None on a SKU's first row and on the
    B7 "already suppressed" rows `latest_suppressed` returns). `new.created_at` is the event
    time. `origin` is the read that stored the row, when the caller loads it (`changed_since`):
    `monitor` is a watched read (V2 week 2 T40), for which the pass starts no paid scan."""

    account_id: UUID
    seller_sku: str
    listing_id: UUID | None
    new: SnapshotSide
    previous: SnapshotSide | None
    origin: str | None = None

    @property
    def snapshot_id(self) -> UUID:
        return self.new.snapshot_id

    @property
    def created_at(self) -> datetime:
        return self.new.created_at

    @property
    def suppressed(self) -> bool:
        return self.new.suppressed


def _digests(value: object) -> dict[str, str] | None:
    """A stored `field_digests` map, or None (SQL NULL or any other shape: unknown)."""
    if not isinstance(value, dict):
        return None
    if not all(isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
        return None
    return dict(value)


def _facts(value: object) -> dict[str, Any]:
    """A stored `changes.missing_facts` map; empty for a row without one."""
    return dict(value) if isinstance(value, dict) else {}


def _errors(value: object) -> tuple[dict[str, Any], ...] | None:
    """A stored `normalised_errors` list (its dict items), or None (SQL NULL or not a list)."""
    if not isinstance(value, list):
        return None
    return tuple(item for item in value if isinstance(item, dict))


def _price_text(price: Decimal | None) -> str | None:
    return None if price is None else format(price, "f")


@dataclass(frozen=True, slots=True)
class MonitoredSku:
    """v2-4 T6: one SKU of the monitored set; `latest_created_at` None when it has no row yet."""

    seller_sku: str
    listing_id: UUID | None
    latest_created_at: datetime | None


@dataclass(frozen=True, slots=True)
class MonitorScanRow:
    """v2-4 T7: a succeeded `monitor` scan with its SKU and the score of its baseline (the SKU's
    previous succeeded snapshot scan on the same rubric that rated other content:
    `_rateable_baseline`), None when it had none."""

    scan: HealthScan
    account_id: UUID
    seller_sku: str
    listing_id: UUID | None
    baseline: Decimal | None


async def monitor_targets(
    session: Any, marketplaces: Sequence[str]
) -> builtins.list[tuple[UUID, UUID]]:
    """v2-4 T6 (AC1): `(tenant_id, account_id)` of every `active` Amazon account of a `trial` or
    `active` tenant with at least one published, not archived Kuinn listing or one snapshot row.
    Amazon only (no snapshot reader elsewhere), and only when Amazon is among `marketplaces` (the
    enabled ones). Cross-tenant: run it only in `platform_scope()`; it reads ids only."""
    if "amazon" not in marketplaces:
        return []
    account = MarketplaceAccount
    published = exists(
        select(Listing.id).where(
            Listing.tenant_id == account.tenant_id,
            Listing.marketplace_account_id == account.id,
            Listing.archived_at.is_(None),
            Listing.last_published_at.is_not(None),
        )
    )
    snapshotted = exists(
        select(ListingSnapshot.id).where(
            ListingSnapshot.tenant_id == account.tenant_id,
            ListingSnapshot.marketplace_account_id == account.id,
        )
    )
    stmt = (
        select(account.tenant_id, account.id)
        .where(
            account.status == "active",
            account.marketplace == "amazon",
            exists(
                select(Tenant.id).where(
                    Tenant.id == account.tenant_id, Tenant.status.in_(MONITOR_TENANTS)
                )
            ),
            or_(published, snapshotted),
        )
        .order_by(account.tenant_id, account.id)
    )
    return [(row[0], row[1]) for row in (await session.execute(stmt)).all()]


class _Jobs(TenantScopedRepository[JobRun]):
    model = JobRun


@dataclass(frozen=True, slots=True)
class ScanView:
    """One scan as the API shows it: its row once written, else its live or ended job."""

    id: UUID
    status: str
    reason: str
    listing_id: UUID | None
    listing_version_id: UUID | None
    snapshot_id: UUID | None
    created_at: datetime
    finished_at: datetime | None
    row: HealthScan | None
    error_code: str | None


def _payload_uuid(payload: Any, key: str) -> UUID | None:
    raw = payload.get(key) if isinstance(payload, dict) else None
    try:
        return None if raw is None else UUID(str(raw))
    except ValueError:
        return None


def pick_drift_baseline(
    sides: Sequence[SnapshotSide], cut: datetime | None, landing: timedelta
) -> SnapshotSide | None:
    """Design 5.4 drift baseline of one SKU from its rows in `(created_at, id)` order. Pure.

    The first row after `cut` (the listing's last finished own publish) **whose content shows
    the publish landed**: the first row in `(cut, cut + landing]` whose `content_digest` differs
    from the last row at or before `cut`. Status sync can read the listing before Amazon shows
    a PATCH, so the first row after a publish may still hold the old content; taking it would
    make a later revert to the old content read as "back at the baseline" (silenced), and a
    return to our new content read as drift. When no row in that span differs (the publish did
    not change the content, or no row predates it), the first row after `cut`; when `cut` is
    None or no row follows it (a listing published before snapshots began), the oldest row.
    None for no rows. A change after `landing` is never taken for our publish."""
    if not sides:
        return None
    if cut is None:
        return sides[0]
    before = [s for s in sides if s.created_at <= cut]
    after = [s for s in sides if s.created_at > cut]
    if not after:
        return sides[0]
    if before:
        old = bytes(before[-1].content_digest)
        for side in after:
            if side.created_at > cut + landing:
                break
            if bytes(side.content_digest) != old:
                return side
    return after[0]


def adopted_rows(sides: Sequence[SnapshotSide], floor: datetime | None) -> Sequence[SnapshotSide]:
    """The rows of one SKU (in `(created_at, id)` order) the drift baseline may read. Pure.

    A listing Kuinn adopted (Bring into Kuinn: an import-rooted listing) starts from the
    marketplace read it was adopted from; `floor` is that read's `fetched_at` (the listing's
    `first_published_at`). A row stored before the first row fetched at or after `floor` holds
    content Kuinn never adopted, so it is dropped: the adopted read becomes the oldest row, the
    baseline until Kuinn's own first publish. `floor` None (a listing Kuinn created), or no row
    fetched at or after it, keeps every row."""
    if floor is None:
        return sides
    for i, side in enumerate(sides):
        if side.fetched_at >= floor:
            return sides[i:]
    return sides


class ListingSnapshotRepository(TenantScopedRepository[ListingSnapshot]):
    model = ListingSnapshot

    async def get(self, snapshot_id: UUID) -> ListingSnapshot | None:
        return await self.get_by_id(_uuid("snapshot_id", snapshot_id))

    async def latest_before(
        self, account_id: UUID, seller_sku: str, at: datetime
    ) -> ListingSnapshot | None:
        """v2-5 T30: the SKU's newest row fetched before `at` (the read before a fix's publish)."""
        stmt = (
            self._select()
            .where(
                ListingSnapshot.marketplace_account_id == _uuid("account_id", account_id),
                ListingSnapshot.seller_sku == seller_sku,
                ListingSnapshot.fetched_at < at,
            )
            .order_by(ListingSnapshot.fetched_at.desc(), ListingSnapshot.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def newest_read(
        self,
        account_id: UUID,
        seller_sku: str,
        *,
        stored_until: datetime | None = None,
        fetched_before: datetime | None = None,
    ) -> ListingSnapshot | None:
        """V2 week 2 T50: the SKU's newest row stored up to `stored_until` (the DB clock) and
        fetched before `fetched_before`. A read without any attribute says nothing of what the
        listing holds, so it is passed over."""
        t = ListingSnapshot
        stmt = self._select().where(
            t.marketplace_account_id == _uuid("account_id", account_id),
            t.seller_sku == seller_sku,
            t.attributes != literal({}, t.attributes.type),
        )
        if stored_until is not None:
            stmt = stmt.where(t.created_at <= stored_until)
        if fetched_before is not None:
            stmt = stmt.where(t.fetched_at < fetched_before)
        stmt = stmt.order_by(t.fetched_at.desc(), t.id.desc()).limit(1)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def reads_after(
        self,
        account_id: UUID,
        skus: Sequence[str],
        *,
        after: datetime,
        fetched_before: datetime | None = None,
    ) -> dict[str, ListingSnapshot]:
        """V2 week 2 T60: each SKU's newest read with an attribute (as `newest_read`) among the
        ones stored after `after` (the DB clock) and fetched before `fetched_before`."""
        _uuid("account_id", account_id)
        wanted = sorted({sku for sku in skus if isinstance(sku, str)})
        if not wanted:
            return {}
        t = ListingSnapshot
        stmt = self._select().where(
            t.marketplace_account_id == account_id,
            t.seller_sku.in_(wanted),
            t.created_at > after,
            t.attributes != literal({}, t.attributes.type),
        )
        if fetched_before is not None:
            stmt = stmt.where(t.fetched_at <= fetched_before)
        stmt = stmt.order_by(t.seller_sku, t.fetched_at.desc(), t.id.desc()).distinct(t.seller_sku)
        return {row.seller_sku: row for row in (await self.db.execute(stmt)).scalars()}

    async def latest_for_listing(self, listing_id: UUID) -> ListingSnapshot | None:
        """v2-3 B6: the newest snapshot of one Kuinn listing, or None."""
        found = await self.latest_for_listings([_uuid("listing_id", listing_id)])
        return found.get(listing_id)

    async def latest_for_listings(self, listing_ids: Sequence[UUID]) -> dict[UUID, ListingSnapshot]:
        """v2-3 B6: the newest snapshot of each listing, one `DISTINCT ON (listing_id)` query over
        `ix_listing_snapshots_listing`."""
        wanted = sorted({_uuid("listing_id", i) for i in listing_ids})
        if not wanted:
            return {}
        t = ListingSnapshot
        stmt = (
            self._select()
            .where(t.listing_id.in_(wanted))
            .order_by(t.listing_id, t.fetched_at.desc(), t.id.desc())
            .distinct(t.listing_id)
        )
        rows = (await self.db.execute(stmt)).scalars().all()
        return {row.listing_id: row for row in rows if row.listing_id is not None}

    async def latest_for_skus(
        self,
        account_id: UUID,
        skus: Sequence[str],
        *,
        price_of: Callable[[Any], Decimal | None],
        shown_of: ShownOf | None = None,
    ) -> dict[str, LatestSnapshot]:
        """v2-1 T18: the newest row of each SKU on the account, in one `DISTINCT ON
        (seller_sku)` query over `ix_listing_snapshots_sku`. `price_of` reads a row's stored
        offers (the service passes `registry.snapshot_price`), so this names no offer field."""
        _uuid("account_id", account_id)
        wanted = sorted({sku for sku in skus if isinstance(sku, str)})
        if not wanted:
            return {}
        t = ListingSnapshot
        stmt = (
            self._select()
            .where(t.marketplace_account_id == account_id, t.seller_sku.in_(wanted))
            .order_by(t.seller_sku, t.fetched_at.desc(), t.id.desc())
            .distinct(t.seller_sku)
        )
        rows = (await self.db.execute(stmt)).scalars().all()
        return {
            row.seller_sku: LatestSnapshot(
                id=row.id,
                seller_sku=row.seller_sku,
                content_digest=bytes(row.content_digest),
                statuses=tuple(row.statuses or ()),
                suppressed=bool(row.suppressed),
                issue_codes=frozenset(
                    str(i["code"])
                    for i in (row.issues or [])
                    if isinstance(i, dict) and i.get("code") is not None
                ),
                price=price_of(row.offers),
                fetched_at=row.fetched_at,
                content=dict(row.content or {}),
                attributes=dict(row.attributes or {}),
                listing_id=row.listing_id,
                asin=row.asin,
                missing_facts=_facts((row.changes or {}).get(MISSING_FACTS)),
                shown={} if shown_of is None else shown_of(row.offers),
                created_at=row.created_at,
            )
            for row in rows
        }

    async def add_many(self, rows: Sequence[dict[str, Any]]) -> int:
        """v2-1 T18: insert snapshot rows (column dicts without `id`, `tenant_id` or
        `created_at`) in one INSERT, for this unit of work's tenant. A None (or absent)
        `changes`, `field_digests` or `normalised_errors` is SQL NULL, never the JSON `null`
        their CHECKs refuse; every row gets the same keys."""
        if not rows:
            return 0
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("snapshot write for another tenant's unit of work")
        columns = {attr.key for attr in ListingSnapshot.__table__.columns}
        refused = {"id", "tenant_id", "created_at"}
        values: list[dict[str, Any]] = []
        for row in rows:
            bad = sorted(key for key in row if key not in columns or key in refused)
            if bad:
                raise ValueError(f"add_many refuses column(s) {bad}")
            one = {**row, "tenant_id": self.tenant_id}
            for nullable in NULL_JSONB:  # SQL NULL, never the JSON `null` their CHECKs refuse
                if one.get(nullable) is None:
                    one[nullable] = null()
            values.append(one)
        await self.db.execute(insert(ListingSnapshot).values(values))
        return len(values)

    # ---- v2-4 (T6; AC3, AC5, B7, CD2) ----

    async def list_latest(
        self,
        *,
        account_id: UUID | None,
        in_kuinn: bool | None,
        suppressed: bool | None,
        after: tuple[UUID, str] | None,
        limit: int,
        price_of: Callable[[str, Any], Decimal | None],
    ) -> tuple[builtins.list[SnapshotListRow], bool]:
        """v2-1 T28 (D18): the newest row of each (account, SKU) first, **then** the filters (a
        SKU whose older row was suppressed and whose newest is not is not `suppressed`), ordered
        and keyset-paged on `(marketplace_account_id, seller_sku)`. `in_kuinn` is `listing_id IS
        NOT NULL`. Returns at most `limit` rows and whether more follow."""
        if account_id is not None:
            _uuid("account_id", account_id)
        t = ListingSnapshot
        inner = self._select()
        if account_id is not None:
            inner = inner.where(t.marketplace_account_id == account_id)
        latest = (
            inner.order_by(t.marketplace_account_id, t.seller_sku, t.fetched_at.desc(), t.id.desc())
            .distinct(t.marketplace_account_id, t.seller_sku)
            .with_only_columns(
                t.id,
                t.marketplace_account_id,
                t.marketplace,
                t.seller_sku,
                t.asin,
                t.listing_id,
                t.origin,
                t.product_type,
                t.statuses,
                t.suppressed,
                t.suppressed_signal,
                t.content["title"].astext.label("title"),
                t.offers,
                t.content_digest,
                t.fetched_at,
            )
            .subquery()
        )
        c = latest.c
        outer = select(latest)
        if in_kuinn is not None:
            outer = outer.where(c.listing_id.is_not(None) if in_kuinn else c.listing_id.is_(None))
        if suppressed is not None:
            outer = outer.where(c.suppressed.is_(suppressed))
        if after is not None:
            outer = outer.where(
                tuple_(c.marketplace_account_id, c.seller_sku)
                > tuple_(literal(after[0], Uuid()), literal(after[1], Text()))
            )
        stmt = self._scoped_outer(
            outer.order_by(c.marketplace_account_id, c.seller_sku).limit(limit + 1), latest
        )
        found = (await self.db.execute(stmt)).mappings().all()
        out = [
            SnapshotListRow(
                id=r["id"],
                marketplace_account_id=r["marketplace_account_id"],
                marketplace=str(r["marketplace"]),
                seller_sku=str(r["seller_sku"]),
                asin=r["asin"],
                listing_id=r["listing_id"],
                origin=str(r["origin"]),
                product_type=r["product_type"],
                statuses=tuple(r["statuses"] or ()),
                suppressed=bool(r["suppressed"]),
                suppressed_signal=r["suppressed_signal"],
                title=r["title"],
                price=price_of(str(r["marketplace"]), r["offers"]),
                content_digest=bytes(r["content_digest"] or b""),
                fetched_at=r["fetched_at"],
            )
            for r in found[:limit]
        ]
        return out, len(found) > limit

    async def monitored_latest(
        self,
        account_id: UUID,
        stale_days: int,
        kuinn_skus: dict[str, UUID],
        *,
        limit: int,
    ) -> builtins.list[MonitoredSku]:
        """The account's monitored SKUs: every Kuinn SKU (`kuinn_skus`, SKU -> listing; with or
        without a row) plus each SKU whose newest row is at most `stale_days` old. Oldest first
        (no row first), then SKU; at most `limit`."""
        _uuid("account_id", account_id)
        t = ListingSnapshot
        kuinn = sorted(kuinn_skus)
        recent = t.created_at >= func.now() - timedelta(days=stale_days)
        stmt = (
            self._select()
            .where(
                t.marketplace_account_id == account_id,
                or_(recent, t.seller_sku.in_(kuinn)) if kuinn else recent,
            )
            .order_by(t.seller_sku, t.fetched_at.desc(), t.id.desc())
            .distinct(t.seller_sku)
            .with_only_columns(t.seller_sku, t.listing_id, t.created_at)
        )
        found = {
            sku: MonitoredSku(sku, kuinn_skus.get(sku, listing_id), created_at)
            for sku, listing_id, created_at in (await self.db.execute(stmt)).all()
        }
        for sku in kuinn:
            found.setdefault(sku, MonitoredSku(sku, kuinn_skus[sku], None))
        ordered = sorted(
            found.values(),
            key=lambda m: (m.latest_created_at is not None, m.latest_created_at, m.seller_sku),
        )
        return ordered[: max(limit, 0)]

    def _side_columns(self, t: Any, issues: bool = False) -> builtins.list[Any]:
        """The columns `_side` reads, by position; `issues` (large) last, only when asked for."""
        return [
            t.id,
            t.created_at,
            t.fetched_at,
            t.content_digest,
            t.field_digests,
            t.normalised_errors,
            t.statuses,
            t.suppressed,
            t.offers,
            t.asin,
            t.changes[MISSING_FACTS].label(MISSING_FACTS),
            *((t.issues,) if issues else ()),
        ]

    @staticmethod
    def _side(
        values: Sequence[Any],
        price_of: Callable[[Any], Decimal | None],
        stock_of: Callable[[Any], int | None] | None = None,
        enforced_of: EnforcedOf | None = None,
        shown_of: ShownOf | None = None,
    ) -> SnapshotSide | None:
        if values[0] is None:
            return None
        return SnapshotSide(
            snapshot_id=values[0],
            created_at=values[1],
            fetched_at=values[2],
            content_digest=bytes(values[3] or b""),
            field_digests=_digests(values[4]),
            normalised_errors=_errors(values[5]),
            statuses=tuple(values[6] or ()),
            suppressed=bool(values[7]),
            price=_price_text(price_of(values[8])),
            stock=None if stock_of is None else stock_of(values[8]),
            asin=values[9] or None,
            missing_facts=_facts(values[10]),
            enforced=None if enforced_of is None else enforced_of(values[11]),
            shown={} if shown_of is None else shown_of(values[8]),
        )

    async def changed_since(
        self,
        account_id: UUID,
        after: datetime,
        until: datetime,
        *,
        price_of: Callable[[Any], Decimal | None],
        enforced_of: EnforcedOf | None = None,
        shown_of: ShownOf | None = None,
    ) -> builtins.list[SnapshotEventRow]:
        """Every row of the account inserted in `(after, until]` (`created_at`, the DB clock;
        `ix_listing_snapshots_account_created`), oldest first, each with the SKU's row before it
        (a LATERAL on `(fetched_at, id)`, `ix_listing_snapshots_sku`). No `changes` prefilter:
        a new error with a known code on another field, or a field-digest change the stored
        `changes` did not name, must still reach `classify` (about one row per SKU a day).
        `price_of` reads stored offers (the caller passes `registry.snapshot_price`),
        `enforced_of` stored issues (`registry.snapshot_enforced`)."""
        t = ListingSnapshot
        issues = enforced_of is not None
        stmt = self.changed_since_statement(account_id, after, until, issues=issues)
        out: builtins.list[SnapshotEventRow] = []
        width = len(self._side_columns(t, issues))
        for row in (await self.db.execute(stmt)).all():
            new = self._side(row[3 : 3 + width], price_of, None, enforced_of, shown_of)
            if new is None:  # pragma: no cover - the row's own id is NOT NULL
                continue
            out.append(
                SnapshotEventRow(
                    account_id=row[0],
                    seller_sku=row[1],
                    listing_id=row[2],
                    new=new,
                    previous=self._side(
                        row[3 + width : 3 + 2 * width], price_of, None, enforced_of, shown_of
                    ),
                    origin=row[3 + 2 * width],
                )
            )
        return out

    def changed_since_statement(
        self, account_id: UUID, after: datetime, until: datetime, *, issues: bool = False
    ) -> Any:
        """`changed_since`'s statement, tenant-scoped (the DB test EXPLAINs this very statement
        to prove it uses `ix_listing_snapshots_account_created`, design 6.4)."""
        _uuid("account_id", account_id)
        t, p = ListingSnapshot, aliased(ListingSnapshot)
        previous = (
            select(*self._side_columns(p, issues))
            .where(
                p.tenant_id == self.tenant_id,
                p.tenant_id == t.tenant_id,
                p.marketplace_account_id == t.marketplace_account_id,
                p.seller_sku == t.seller_sku,
                or_(p.fetched_at < t.fetched_at, and_(p.fetched_at == t.fetched_at, p.id < t.id)),
            )
            .order_by(p.fetched_at.desc(), p.id.desc())
            .limit(1)
            .lateral("previous")
        )
        stmt = (
            self._select()
            .outerjoin(previous, true())
            .where(
                t.marketplace_account_id == account_id,
                t.created_at > after,
                t.created_at <= until,
            )
            .order_by(t.created_at, t.id)
            .with_only_columns(
                t.marketplace_account_id,
                t.seller_sku,
                t.listing_id,
                *self._side_columns(t, issues),
                *previous.c,
                t.origin,
            )
        )
        return stmt

    async def latest_sides(
        self,
        account_id: UUID,
        skus: Sequence[str],
        *,
        price_of: Callable[[Any], Decimal | None],
        stock_of: Callable[[Any], int | None] | None = None,
        enforced_of: EnforcedOf | None = None,
        shown_of: ShownOf | None = None,
    ) -> dict[str, SnapshotSide]:
        """The newest row of each SKU on the account (by `(fetched_at, id)`), as a
        `SnapshotSide`: the close rules read its `created_at` (freshness) and its digests, the
        "not buyable" text its `stock` and `enforced`."""
        _uuid("account_id", account_id)
        wanted = sorted({sku for sku in skus if isinstance(sku, str)})
        if not wanted:
            return {}
        t = ListingSnapshot
        stmt = (
            self._select()
            .where(t.marketplace_account_id == account_id, t.seller_sku.in_(wanted))
            .order_by(t.seller_sku, t.fetched_at.desc(), t.id.desc())
            .distinct(t.seller_sku)
            .with_only_columns(t.seller_sku, *self._side_columns(t, enforced_of is not None))
        )
        out: dict[str, SnapshotSide] = {}
        for row in (await self.db.execute(stmt)).all():
            side = self._side(row[1:], price_of, stock_of, enforced_of, shown_of)
            if side is not None:
                out[str(row[0])] = side
        return out

    async def latest_sides_of(
        self,
        account_ids: Sequence[UUID],
        skus: Sequence[str],
        *,
        stock_of: Callable[[str, Any], int | None],
        enforced_of: Callable[[str, Any], dict[str, str]],
    ) -> dict[tuple[UUID, str], SnapshotSide]:
        """V2 week 2 T48: `latest_sides` over several accounts in one query over
        `ix_listing_snapshots_sku`, by `(account, SKU)`, without the price; the two readers get
        the row's marketplace first."""
        accounts = sorted({_uuid("account_id", i) for i in account_ids})
        wanted = sorted({sku for sku in skus if isinstance(sku, str)})
        if not accounts or not wanted:
            return {}
        t = ListingSnapshot
        key = (t.marketplace_account_id, t.seller_sku)
        stmt = (
            self._select()
            .where(key[0].in_(accounts), key[1].in_(wanted))
            .order_by(*key, t.fetched_at.desc(), t.id.desc())
            .distinct(*key)
            .with_only_columns(*key, t.marketplace, *self._side_columns(t, issues=True))
        )
        out: dict[tuple[UUID, str], SnapshotSide] = {}
        for row in (await self.db.execute(stmt)).all():
            side = self._side(
                row[3:],
                lambda _offers: None,
                partial(stock_of, row[2]),
                partial(enforced_of, row[2]),
            )
            if side is not None:
                out[(row[0], str(row[1]))] = side
        return out

    async def last_on_sale(
        self,
        account_ids: Sequence[UUID],
        skus: Sequence[str],
        *,
        sold_status: str,
        after: datetime,
    ) -> dict[tuple[UUID, str], datetime]:
        """V2 week 2 T48: when a row stored after `after` last showed each SKU on sale
        (`sold_status` among its statuses, and not `suppressed`), by `(account, SKU)`; a SKU
        without one is absent. One query. A row with `sold_status` whose catalogue page alone is
        removed counts as on sale: only its `issues` (large, not read here) would tell."""
        accounts = sorted({_uuid("account_id", i) for i in account_ids})
        wanted = sorted({sku for sku in skus if isinstance(sku, str)})
        if not accounts or not wanted:
            return {}
        t = ListingSnapshot
        key = (t.marketplace_account_id, t.seller_sku)
        stmt = (
            self._select()
            .where(
                key[0].in_(accounts),
                key[1].in_(wanted),
                t.created_at > after,
                literal(sold_status, Text) == any_(t.statuses),
                t.suppressed.is_(False),
            )
            .group_by(*key)
            .with_only_columns(*key, func.max(t.created_at))
        )
        rows = (await self.db.execute(stmt)).all()
        return {(account, str(sku)): at for account, sku, at in rows}

    async def asin_history(
        self, account_id: UUID, skus: Sequence[str]
    ) -> dict[str, builtins.list[tuple[datetime, str | None]]]:
        """V2 week 2 T52: `(created_at, asin)` of every stored row of each SKU on the account, in
        the order `changed_since` pairs them (`(fetched_at, id)`). One query, and only SKUs with
        an ASIN change or an open alert of one are asked."""
        _uuid("account_id", account_id)
        wanted = sorted({sku for sku in skus if isinstance(sku, str)})
        if not wanted:
            return {}
        t = ListingSnapshot
        stmt = (
            self._select()
            .where(t.marketplace_account_id == account_id, t.seller_sku.in_(wanted))
            .order_by(t.seller_sku, t.fetched_at, t.id)
            .with_only_columns(t.seller_sku, t.created_at, t.asin)
        )
        out: dict[str, builtins.list[tuple[datetime, str | None]]] = {}
        for sku, at, asin in (await self.db.execute(stmt)).all():
            out.setdefault(str(sku), []).append((at, asin or None))
        return out

    async def shown_history[T](
        self, account_id: UUID, skus: Sequence[str], *, shown_of: Callable[[Any], T]
    ) -> dict[str, builtins.list[tuple[datetime, T]]]:
        """V2 week 2 T53: `(created_at, shown_of(offers))` of every stored row of each SKU, in
        `asin_history`'s order. Only SKUs with such a change or an open alert of one are asked."""
        _uuid("account_id", account_id)
        wanted = sorted({sku for sku in skus if isinstance(sku, str)})
        if not wanted:
            return {}
        t = ListingSnapshot
        stmt = (
            self._select()
            .where(t.marketplace_account_id == account_id, t.seller_sku.in_(wanted))
            .order_by(t.seller_sku, t.fetched_at, t.id)
            .with_only_columns(t.seller_sku, t.created_at, t.offers)
        )
        out: dict[str, builtins.list[tuple[datetime, T]]] = {}
        for sku, at, offers in (await self.db.execute(stmt)).all():
            out.setdefault(str(sku), []).append((at, shown_of(offers)))
        return out

    async def own_history(
        self, account_id: UUID, skus: Sequence[str], *, paths: Mapping[str, str]
    ) -> dict[str, dict[datetime, tuple[dict[str, str | None], str | None]]]:
        """V2 week 2 T53: `created_at -> (own, asin)` of every stored row of each SKU: the digest
        of the seller's own value at each of `paths` (by its name there), None when it is not
        known, and the product number. A read without any attribute says nothing of the values
        (`newest_read`). Only SKUs with a change of what the marketplace shows are asked."""
        _uuid("account_id", account_id)
        wanted = sorted({sku for sku in skus if isinstance(sku, str)})
        if not wanted:
            return {}
        t = ListingSnapshot
        stmt = (
            self._select()
            .where(t.marketplace_account_id == account_id, t.seller_sku.in_(wanted))
            .with_only_columns(
                t.seller_sku,
                t.created_at,
                t.asin,
                t.attributes != literal({}, t.attributes.type),
                *(t.field_digests[path].astext for path in paths.values()),
            )
        )
        out: dict[str, dict[datetime, tuple[dict[str, str | None], str | None]]] = {}
        for sku, at, asin, read, *digests in (await self.db.execute(stmt)).all():
            own = dict(zip(paths, digests if read else [None] * len(paths), strict=True))
            out.setdefault(str(sku), {})[at] = (own, asin or None)
        return out

    async def missing_facts_history(
        self, account_id: UUID, skus: Sequence[str]
    ) -> dict[str, builtins.list[tuple[datetime, dict[str, Any]]]]:
        """V2 week 2 T51: `(created_at, missing_facts)` of every row of each SKU that noted one, in
        `asin_history`'s order. Only SKUs with a loss or an open alert of extra photos are asked."""
        _uuid("account_id", account_id)
        wanted = sorted({sku for sku in skus if isinstance(sku, str)})
        if not wanted:
            return {}
        t = ListingSnapshot
        stmt = (
            self._select()
            .where(
                t.marketplace_account_id == account_id,
                t.seller_sku.in_(wanted),
                t.changes.has_key(MISSING_FACTS),
            )
            .order_by(t.seller_sku, t.fetched_at, t.id)
            .with_only_columns(t.seller_sku, t.created_at, t.changes[MISSING_FACTS])
        )
        out: dict[str, builtins.list[tuple[datetime, dict[str, Any]]]] = {}
        for sku, at, noted in (await self.db.execute(stmt)).all():
            out.setdefault(str(sku), []).append((at, _facts(noted)))
        return out

    async def drift_baselines(
        self,
        account_id: UUID,
        since: Mapping[str, datetime | None],
        *,
        price_of: Callable[[Any], Decimal | None],
        landing_s: int,
        until: datetime | None = None,
    ) -> dict[str, SnapshotSide]:
        """Design 5.4 drift baseline of each SKU (`pick_drift_baseline` over the SKU's rows, with
        `since` the listing's last finished own publish and `landing_s` how long a publish may
        take to show on the marketplace). One query per call: every row of the SKUs is read in
        `(created_at, id)` order (bounded by snapshot retention, and only SKUs with a drift event
        or an open drift alert are asked), each with its adopt floor: the `first_published_at`
        of an import-rooted listing of the SKU on the account (`adopted_rows`), else NULL. With
        `until` only the rows stored up to then: the baseline as it was at that time (T50)."""
        _uuid("account_id", account_id)
        wanted = sorted({sku for sku in since if isinstance(sku, str)})
        if not wanted:
            return {}
        t, lst, ver = ListingSnapshot, Listing, ListingVersion
        import_root = (
            select(ver.id)
            .where(
                ver.tenant_id == self.tenant_id,
                ver.listing_id == lst.id,
                ver.origin == "import",
                ver.parent_version_id.is_(None),
            )
            .exists()
        )
        floors = (
            select(
                lst.marketplace_sku.label("sku"),
                func.max(lst.first_published_at).label("floor"),
            )
            .where(
                lst.tenant_id == self.tenant_id,
                lst.marketplace_account_id == account_id,
                lst.marketplace_sku.in_(wanted),
                lst.first_published_at.is_not(None),
                import_root,
            )
            .group_by(lst.marketplace_sku)
            .subquery("adopt_floors")
        )
        stmt = (
            self._select()
            .outerjoin(floors, floors.c.sku == t.seller_sku)
            .where(t.marketplace_account_id == account_id, t.seller_sku.in_(wanted))
            .order_by(t.seller_sku, t.created_at, t.id)
            .with_only_columns(t.seller_sku, floors.c.floor, *self._side_columns(t))
        )
        if until is not None:
            stmt = stmt.where(t.created_at <= until)
        by_sku: dict[str, builtins.list[SnapshotSide]] = {}
        floor_of: dict[str, datetime] = {}
        for row in (await self.db.execute(stmt)).all():
            if isinstance(row[1], datetime):
                floor_of[str(row[0])] = row[1]
            side = self._side(row[2:], price_of)
            if side is not None:
                by_sku.setdefault(str(row[0]), []).append(side)
        landing = timedelta(seconds=landing_s)
        return {
            sku: picked
            for sku, sides in by_sku.items()
            if (
                picked := pick_drift_baseline(
                    adopted_rows(sides, floor_of.get(sku)), since.get(sku), landing
                )
            )
            is not None
        }

    async def pairs_for_listing(
        self,
        listing_id: UUID,
        *,
        before: tuple[datetime, UUID] | None,
        limit: int,
        price_of: Callable[[Any], Decimal | None],
        enforced_of: EnforcedOf | None = None,
        shown_of: ShownOf | None = None,
    ) -> tuple[builtins.list[SnapshotEventRow], bool]:
        """v2-4 timeline: a Kuinn listing's rows, newest first by `(created_at, id)` (keyset
        below `before`), each with its SKU's previous row (the `changed_since` LATERAL); at most
        `limit`, and whether more follow."""
        _uuid("listing_id", listing_id)
        t, p = ListingSnapshot, aliased(ListingSnapshot)
        issues = enforced_of is not None
        previous = (
            select(*self._side_columns(p, issues))
            .where(
                p.tenant_id == self.tenant_id,
                p.tenant_id == t.tenant_id,
                p.marketplace_account_id == t.marketplace_account_id,
                p.seller_sku == t.seller_sku,
                or_(p.fetched_at < t.fetched_at, and_(p.fetched_at == t.fetched_at, p.id < t.id)),
            )
            .order_by(p.fetched_at.desc(), p.id.desc())
            .limit(1)
            .lateral("previous")
        )
        stmt = self._select().outerjoin(previous, true()).where(t.listing_id == listing_id)
        if before is not None:
            at, last = before
            stmt = stmt.where(or_(t.created_at < at, and_(t.created_at == at, t.id < last)))
        stmt = (
            stmt.order_by(t.created_at.desc(), t.id.desc())
            .limit(limit + 1)
            .with_only_columns(
                t.marketplace_account_id,
                t.seller_sku,
                t.listing_id,
                *self._side_columns(t, issues),
                *previous.c,
            )
        )
        width = len(self._side_columns(t, issues))
        out: builtins.list[SnapshotEventRow] = []
        for row in (await self.db.execute(stmt)).all():
            new = self._side(row[3 : 3 + width], price_of, None, enforced_of, shown_of)
            if new is None:  # pragma: no cover - the row's own id is NOT NULL
                continue
            out.append(
                SnapshotEventRow(
                    account_id=row[0],
                    seller_sku=row[1],
                    listing_id=row[2],
                    new=new,
                    previous=self._side(row[3 + width :], price_of, None, enforced_of, shown_of),
                )
            )
        return out[:limit], len(out) > limit

    async def latest_suppressed(
        self,
        account_id: UUID,
        *,
        price_of: Callable[[Any], Decimal | None],
        enforced_of: EnforcedOf | None = None,
    ) -> builtins.list[SnapshotEventRow]:
        """B7: each SKU's newest row of the account when it is suppressed, as a first row (no
        previous side), so a listing already suppressed before the first window still reaches
        the Inbox. Ordered by SKU."""
        _uuid("account_id", account_id)
        t = ListingSnapshot
        latest = (
            self._select()
            .where(t.marketplace_account_id == account_id)
            .order_by(t.seller_sku, t.fetched_at.desc(), t.id.desc())
            .distinct(t.seller_sku)
            .with_only_columns(
                t.seller_sku, t.listing_id, *self._side_columns(t, enforced_of is not None)
            )
            .subquery()
        )
        stmt = self._scoped_outer(
            select(latest).where(latest.c.suppressed.is_(True)).order_by(latest.c.seller_sku),
            latest,
        )
        out: builtins.list[SnapshotEventRow] = []
        for row in (await self.db.execute(stmt)).all():
            side = self._side(row[2:], price_of, None, enforced_of)
            if side is not None:
                out.append(
                    SnapshotEventRow(
                        account_id=account_id,
                        seller_sku=str(row[0]),
                        listing_id=row[1],
                        new=side,
                        previous=None,
                    )
                )
        return out

    async def monitored_count(self, account_id: UUID | None, stale_days: int) -> int:
        """The summary's monitored count: distinct `(account, SKU)` with a row at most
        `stale_days` old (one account, or all of the tenant's). Provisional: a Kuinn SKU with no
        row yet is not counted."""
        t = ListingSnapshot
        stmt = self._select().where(t.created_at >= func.now() - timedelta(days=stale_days))
        if account_id is not None:
            stmt = stmt.where(t.marketplace_account_id == _uuid("account_id", account_id))
        pairs = stmt.with_only_columns(t.marketplace_account_id, t.seller_sku).distinct().subquery()
        counted = self._scoped_outer(select(func.count()).select_from(pairs), pairs)
        return int((await self.db.execute(counted)).scalar_one())

    async def update_one(self, id: UUID, /, **values: object) -> None:
        _append_only("listing_snapshots")


def _rateable_baseline(
    baseline: Any, baseline_snapshot: Any, content_digest: Any
) -> tuple[Any, ...]:
    """A score-drop baseline is a scan that rated the content (a score, not the contract's
    `insufficient_data` band) of other content than the scan it is compared with: its snapshot's
    `content_digest` differs. Not the snapshot id: a manual scan's fresh read and a later status
    sync can store the same content as two rows, and two scans of one content are no change."""
    return (
        baseline.score.is_not(None),
        baseline.band.is_distinct_from(INSUFFICIENT_DATA),
        baseline_snapshot.content_digest.is_distinct_from(content_digest),
    )


@dataclass(frozen=True, slots=True)
class LatestScan:
    """The summary columns of a listing's newest finished scan (`latest_for_listings`)."""

    scan_id: UUID
    status: str
    score: Decimal | None
    band: str | None
    confidence: str | None
    finished_at: datetime
    coverage: Decimal | None = None


@dataclass(frozen=True, slots=True)
class PreviousScore:
    """The score of a listing's scan before another of its kind, and its rubric
    (`previous_scored`)."""

    score: Decimal
    checks_version: int | None
    engine_version: str | None
    category_pack_version: int | None = None


class HealthScanRepository(TenantScopedRepository[HealthScan]):
    model = HealthScan

    async def add_finished(
        self,
        scan_id: UUID,
        *,
        reason: str,
        status: str,
        listing_id: UUID | None = None,
        listing_version_id: UUID | None = None,
        snapshot_id: UUID | None = None,
        job_run_id: UUID | None = None,
        **summary: Any,
    ) -> UUID:
        """Insert the finished scan `scan_id` (the id pre-drawn into `job_runs.entity_id`), of a
        draft version (with its listing) or of a snapshot, exactly one. `summary` carries the
        report columns of a stored report (`engine_version`, `checks_version`, `model_versions`,
        `score`, `band`, `coverage`, `confidence`, `hard_gates`, `not_measured`, `data_as_of`,
        `report`, `input_digest`, `cost_usd`, `previous_scan_id`, and the 0046 `content_band`,
        `compliance_score`, `compliance_state`, `compliance_coverage`, `category_pack_version`).
        A second call with the same id writes nothing and returns the id again (a replayed
        job)."""
        _uuid("scan_id", scan_id)
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("scan write for another tenant's unit of work")
        if (listing_version_id is None) == (snapshot_id is None):
            raise ValueError("a scan is of a draft version or of a snapshot, exactly one")
        if (listing_version_id is None) != (listing_id is None):
            raise ValueError("a draft scan names its listing; a snapshot scan names none")
        if reason not in SCAN_REASONS:
            raise ValueError(f"unknown scan reason {reason!r}")
        if status not in SCAN_STATUSES:
            raise ValueError(f"unknown scan status {status!r}")
        columns = {attr.key for attr in HealthScan.__table__.columns}
        refused = {"id", "tenant_id", "created_at"} | {"reason", "status", "job_run_id"}
        bad = sorted(key for key in summary if key not in columns or key in refused)
        if bad:
            raise ValueError(f"add_finished refuses column(s) {bad}")
        if "cost_usd" in summary and not isinstance(summary["cost_usd"], Decimal):
            raise ValueError("cost_usd must be a Decimal")
        stmt = (
            pg_insert(HealthScan)
            .values(
                id=scan_id,
                tenant_id=self.tenant_id,
                reason=reason,
                status=status,
                listing_id=listing_id,
                listing_version_id=listing_version_id,
                snapshot_id=snapshot_id,
                job_run_id=job_run_id,
                **summary,
            )
            .on_conflict_do_nothing(index_elements=[HealthScan.id])
        )
        await self.db.execute(stmt)
        return scan_id

    async def get(self, scan_id: UUID) -> HealthScan | None:
        return await self.get_by_id(_uuid("scan_id", scan_id))

    async def scores(self, scan_ids: Sequence[UUID | None]) -> dict[UUID, Any]:
        """Each stored scan's score, one query (v2-5: the fix reads); a missing scan is absent."""
        wanted = sorted({s for s in scan_ids if isinstance(s, UUID)})
        if not wanted:
            return {}
        stmt = (
            self._select()
            .where(HealthScan.id.in_(wanted))
            .with_only_columns(HealthScan.id, HealthScan.score)
        )
        return {row[0]: row[1] for row in (await self.db.execute(stmt)).all()}

    async def latest_for_listings(self, listing_ids: Sequence[UUID]) -> dict[UUID, LatestScan]:
        """W4 FE-06: the newest finished scan of each listing (any status), one `DISTINCT ON`
        query. A listing's scans are its draft scans and the scans of its snapshots, as `page`
        reads them; the key is the scan's `listing_id`, else its snapshot's. Summary columns
        only (never the report). A listing with no scan is absent; empty `listing_ids`: no
        query."""
        wanted = sorted({_uuid("listing_id", i) for i in listing_ids})
        if not wanted:
            return {}
        scan, snap = HealthScan, ListingSnapshot
        snapshots = ListingSnapshotRepository(self.db, self.tenant_id)
        of_listings = (
            snapshots._select().where(snap.listing_id.in_(wanted)).with_only_columns(snap.id)
        )
        owner = (
            snapshots._select()
            .where(snap.id == scan.snapshot_id)
            .with_only_columns(snap.listing_id)
            .scalar_subquery()
        )
        key = func.coalesce(scan.listing_id, owner).label("owner_listing_id")
        stmt = (
            self._select()
            .where(or_(scan.listing_id.in_(wanted), scan.snapshot_id.in_(of_listings)))
            .with_only_columns(
                key,
                scan.id,
                scan.status,
                scan.score,
                scan.band,
                scan.confidence,
                scan.created_at,
                scan.coverage,
            )
            .order_by(literal_column("owner_listing_id"), scan.created_at.desc(), scan.id.desc())
            .distinct(literal_column("owner_listing_id"))
        )
        found: dict[UUID, LatestScan] = {}
        for row in (await self.db.execute(stmt)).all():
            listing_id, scan_id, status, score, band, confidence, at, coverage = row
            if listing_id is not None:
                found[listing_id] = LatestScan(
                    scan_id, status, score, band, confidence, at, coverage
                )
        return found

    async def previous_scored(self, scan_ids: Sequence[UUID]) -> dict[UUID, PreviousScore]:
        """For each of these scans that rated its content (succeeded, a score, not
        `insufficient_data`), the listing's scan of the same kind before it that did too, whatever
        its rubric: a scan of the live listing (a snapshot) against the live scan before it, a
        draft scan against the draft scan before it. A fix's after-scan is of its draft, so it
        never stands for the live listing. A live scan is compared only when the live scan before
        it read the same seller SKU: a listing with sizes has one stored row per SKU, the scores
        of two SKUs are not one listing's movement, and the scan before is the one the history
        shows as the last. One `lag` query over the scans of their Kuinn listings,
        a listing's scans as `latest_for_listings` reads them. A listing's first such scan of its
        kind, a scan that rated nothing and a scan of an imported listing are absent; empty
        `scan_ids`: no query."""
        wanted = sorted({_uuid("scan_id", i) for i in scan_ids})
        if not wanted:
            return {}
        scan, snap, asked = HealthScan, ListingSnapshot, aliased(HealthScan)
        snapshots = ListingSnapshotRepository(self.db, self.tenant_id)

        def owner(of: Any) -> Any:
            return func.coalesce(
                of.listing_id,
                snapshots._select()
                .where(snap.id == of.snapshot_id)
                .with_only_columns(snap.listing_id)
                .scalar_subquery(),
            )

        listings = select(owner(asked)).where(
            asked.tenant_id == self.tenant_id, asked.id.in_(wanted)
        )
        of_listings = (
            snapshots._select().where(snap.listing_id.in_(listings)).with_only_columns(snap.id)
        )

        sku = (
            snapshots._select()
            .where(snap.id == scan.snapshot_id)
            .with_only_columns(snap.seller_sku)
            .scalar_subquery()
        )

        def before(column: Any) -> Any:
            return func.lag(column).over(
                partition_by=(owner(scan), scan.snapshot_id.is_(None)),
                order_by=(scan.created_at, scan.id),
            )

        scored = (
            self._select()
            .where(
                or_(scan.listing_id.in_(listings), scan.snapshot_id.in_(of_listings)),
                scan.status == "succeeded",
                scan.score.is_not(None),
                scan.band.is_distinct_from(INSUFFICIENT_DATA),
            )
            .with_only_columns(
                scan.id.label("id"),
                before(scan.score).label("score"),
                before(scan.checks_version).label("checks_version"),
                before(scan.engine_version).label("engine_version"),
                before(scan.category_pack_version).label("category_pack_version"),
                sku.label("sku"),
                before(sku).label("sku_before"),
            )
            .subquery()
        )
        stmt = (
            self._select()
            .join(scored, scored.c.id == scan.id)
            .where(
                scan.id.in_(wanted),
                scored.c.score.is_not(None),
                scored.c.sku.is_not_distinct_from(scored.c.sku_before),
            )
            .with_only_columns(
                scan.id,
                scored.c.score,
                scored.c.checks_version,
                scored.c.engine_version,
                scored.c.category_pack_version,
            )
        )
        return {row[0]: PreviousScore(*row[1:]) for row in (await self.db.execute(stmt)).all()}

    def _jobs(self) -> Any:
        return _Jobs(self.db, self.tenant_id)._select()

    async def live_for_target(
        self, *, listing_id: UUID | None = None, snapshot_id: UUID | None = None
    ) -> UUID | None:
        """The scan id of the live (`queued`/`running`) scan job of one target, or None. A draft
        target is keyed on its listing (so an edit between two requests still finds the live
        scan), a snapshot target on the job payload's `snapshot_id`."""
        if (listing_id is None) == (snapshot_id is None):
            raise ValueError("name exactly one of listing_id and snapshot_id")
        stmt = self._jobs().where(JobRun.kind == SCAN_KIND, JobRun.status.in_(LIVE_JOB))
        if listing_id is not None:
            stmt = stmt.where(JobRun.listing_id == _uuid("listing_id", listing_id))
        else:
            stmt = stmt.where(
                JobRun.listing_id.is_(None),
                JobRun.payload_json["snapshot_id"].astext == str(_uuid("snapshot_id", snapshot_id)),
            )
        stmt = stmt.order_by(JobRun.queued_at, JobRun.id).limit(1)
        job = (await self.db.execute(stmt)).scalar_one_or_none()
        return None if job is None else job.entity_id

    async def live_for_fix(self, fix_id: UUID) -> UUID | None:
        """v2-5 T30: the scan id of a fix's live verify scan job (payload `fix_id`), or None.
        Callers take `lock_entity(f"fix_verify:{fix_id}")` first, in the same transaction."""
        stmt = (
            self._jobs()
            .where(
                JobRun.kind == SCAN_KIND,
                JobRun.status.in_(LIVE_JOB),
                JobRun.payload_json["fix_id"].astext == str(_uuid("fix_id", fix_id)),
            )
            .order_by(JobRun.queued_at, JobRun.id)
            .limit(1)
        )
        job = (await self.db.execute(stmt)).scalar_one_or_none()
        return None if job is None else job.entity_id

    async def count_live(self) -> int:
        """This tenant's live scan jobs (kind `health_scan`, `queued` or `running`), whatever
        their entity, so verify scans count too: they share the one-slot `scan` queue."""
        stmt = (
            self._jobs()
            .where(JobRun.kind == SCAN_KIND, JobRun.status.in_(LIVE_JOB))
            .with_only_columns(func.count())
        )
        return int((await self.db.execute(stmt)).scalar_one())

    async def _job(self, *, job_id: UUID | None = None, scan_id: UUID | None = None) -> Any:
        stmt = self._jobs()
        if job_id is not None:
            stmt = stmt.where(JobRun.id == job_id)
        else:
            stmt = stmt.where(JobRun.entity_type == SCAN_ENTITY, JobRun.entity_id == scan_id)
        stmt = stmt.order_by(JobRun.queued_at.desc(), JobRun.id.desc()).limit(1)
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def get_view(self, scan_id: UUID) -> ScanView | None:
        """The scan as the API shows it: the row once written (its job's `queued_at` as
        `created_at` while the job is kept), else the job whose entity is the scan (`queued`,
        `running`, or `failed` when it ended without a row); None when neither exists.

        The worker writes the row and ends the job in one transaction, but this read is two
        statements, each on its own READ COMMITTED snapshot: a row read just before that commit
        and a job read just after it would show a finished scan as `failed` with no error code.
        So an ended job read after a missing row reads the row once more."""
        _uuid("scan_id", scan_id)
        row = await self.get(scan_id)
        if row is None:
            job = await self._job(scan_id=scan_id)
            if job is None:
                return None
            if job.status in LIVE_JOB:
                return self._job_view(scan_id, job)
            row = await self.get(scan_id)
            if row is None:
                return self._job_view(scan_id, job)
        job = None if row.job_run_id is None else await self._job(job_id=row.job_run_id)
        return ScanView(
            id=row.id,
            status=row.status,
            reason=row.reason,
            listing_id=row.listing_id,
            listing_version_id=row.listing_version_id,
            snapshot_id=row.snapshot_id,
            created_at=row.created_at if job is None else job.queued_at,
            finished_at=row.created_at,
            row=row,
            error_code=None if job is None or row.status != "failed" else job.error_code,
        )

    @staticmethod
    def _job_view(scan_id: UUID, job: Any) -> ScanView:
        """A scan with no row: its live job, or `failed` once the job ended without one."""
        payload = job.payload_json
        reason = payload.get("reason") if isinstance(payload, dict) else None
        version = _payload_uuid(payload, "listing_version_id")
        return ScanView(
            id=scan_id,
            status=job.status if job.status in LIVE_JOB else "failed",
            reason=reason if reason in SCAN_REASONS else "manual",
            listing_id=job.listing_id if version is not None else None,
            listing_version_id=version,
            snapshot_id=_payload_uuid(payload, "snapshot_id"),
            created_at=job.queued_at,
            finished_at=None if job.status in LIVE_JOB else job.finished_at,
            row=None,
            error_code=None if job.status in LIVE_JOB else job.error_code,
        )

    async def queued_at(self, job_ids: Sequence[UUID]) -> dict[UUID, datetime]:
        """When each scan job was queued (the scan's `created_at` in the API), one query; a job
        removed by retention is simply absent."""
        wanted = sorted({j for j in job_ids if isinstance(j, UUID)})
        if not wanted:
            return {}
        stmt = (
            self._jobs().where(JobRun.id.in_(wanted)).with_only_columns(JobRun.id, JobRun.queued_at)
        )
        return {row[0]: row[1] for row in (await self.db.execute(stmt)).all()}

    async def reusable(
        self,
        input_digest: bytes,
        checks_version: int,
        engine_version: str,
        since: datetime,
        need_answer: bool = False,
    ) -> HealthScan | None:
        """The newest `succeeded` scan of the same input digest, definitions and engine version
        since `since` (a scan scored by another engine is never reused). `need_answer` (v2-6):
        only one that looked for keywords, so it has a keyword set or its job says why not
        (`keyword_store.keyword_answer`)."""
        stmt = (
            self._select()
            .where(
                HealthScan.input_digest == input_digest,
                HealthScan.checks_version == checks_version,
                HealthScan.engine_version == engine_version,
                HealthScan.status == "succeeded",
                HealthScan.created_at >= since,
            )
            .order_by(HealthScan.created_at.desc(), HealthScan.id.desc())
            .limit(1)
        )
        if need_answer:
            has_set = (
                ListingKeywordSetRepository(self.db, self.tenant_id)
                ._select()
                .where(ListingKeywordSet.scan_id == HealthScan.id)
            )
            said = self._answered(NO_KEYWORDS, THIN_SCAN)
            stmt = stmt.where(or_(has_set.exists(), said.exists()))
        return (await self.db.execute(stmt)).scalar_one_or_none()

    def _answered(self, *answers: str) -> Any:
        """The job of the outer `HealthScan` row when its keyword answer is one of `answers`."""
        return self._jobs().where(
            JobRun.id == HealthScan.job_run_id,
            JobRun.result_json[KEYWORD_ANSWER]["answer"].astext.in_(answers),
        )

    async def found_no_keywords(self, listing_id: UUID, version_id: UUID) -> bool:
        """v2-6: whether a scan of this listing looked for keywords for this version and the
        engine gave none; a scan that read too little says nothing (`THIN_SCAN`). Read from the
        scan's job, so it is forgotten with it (90 days)."""
        stmt = (
            self._select()
            .where(
                self._of_listing(listing_id),
                HealthScan.status == "succeeded",
                self._answered(NO_KEYWORDS)
                .where(
                    JobRun.result_json[KEYWORD_ANSWER]["listing_version_id"].astext
                    == str(_uuid("version_id", version_id))
                )
                .exists(),
            )
            .with_only_columns(HealthScan.id)
            .limit(1)
        )
        return (await self.db.execute(stmt)).first() is not None

    def _of_listing(self, listing_id: UUID) -> Any:
        """The scans of a listing: of its versions, and of its snapshots."""
        snapshots = (
            ListingSnapshotRepository(self.db, self.tenant_id)
            ._select()
            .where(ListingSnapshot.listing_id == _uuid("listing_id", listing_id))
            .with_only_columns(ListingSnapshot.id)
        )
        return or_(HealthScan.listing_id == listing_id, HealthScan.snapshot_id.in_(snapshots))

    async def page(
        self,
        *,
        listing_id: UUID | None = None,
        snapshot_id: UUID | None = None,
        after: tuple[datetime, UUID] | None = None,
        limit: int = 50,
    ) -> tuple[builtins.list[HealthScan], bool]:
        """Finished scans, newest first, keyset `(created_at, id)`; `(rows, has_more)`. A listing's
        page also holds the scans of its snapshots. A live scan is not history."""
        stmt = self._select()
        if listing_id is not None:
            stmt = stmt.where(self._of_listing(listing_id))
        if snapshot_id is not None:
            stmt = stmt.where(HealthScan.snapshot_id == _uuid("snapshot_id", snapshot_id))
        if after is not None:
            at, last = after
            stmt = stmt.where(
                or_(
                    HealthScan.created_at < at,
                    and_(HealthScan.created_at == at, HealthScan.id < last),
                )
            )
        stmt = stmt.order_by(HealthScan.created_at.desc(), HealthScan.id.desc()).limit(limit + 1)
        rows = builtins.list((await self.db.execute(stmt)).scalars())
        return rows[:limit], len(rows) > limit

    # ---- v2-4 (T7; AC9, AC11, AC15; B1) ----

    async def scanned_snapshot_ids(
        self, ids: Sequence[UUID], *, reason: str | None = None
    ) -> set[UUID]:
        """The snapshots among `ids` that already have a scan: a `health_scans` row of any status,
        or any `health_scan` job naming the snapshot in its payload (queued, running or ended). A
        queued or running scan has no row yet (append-only), so the job half stops a retried pass
        re-targeting it. `reason` counts only scans (rows and jobs) of that reason: the monitor
        pass asks for `monitor`, because a manual or bulk scan's fresh read can write the drifted
        row first, and only a `monitor` scan raises a score drop (its re-scan of that row is a
        free digest reuse once the manual scan is stored; the scan queue runs one job at a time).
        Empty `ids`: no query."""
        wanted = sorted({_uuid("snapshot_id", i) for i in ids})
        if not wanted:
            return set()
        rows = (
            self._select()
            .where(HealthScan.snapshot_id.in_(wanted))
            .with_only_columns(HealthScan.snapshot_id)
        )
        if reason is not None:
            rows = rows.where(HealthScan.reason == reason)
        found = {i for i in (await self.db.execute(rows)).scalars() if i is not None}
        named = JobRun.payload_json["snapshot_id"].astext
        jobs = (
            self._jobs()
            .where(JobRun.kind == SCAN_KIND, named.in_([str(i) for i in wanted]))
            .with_only_columns(named)
        )
        if reason is not None:
            jobs = jobs.where(JobRun.payload_json["reason"].astext == reason)
        for raw in (await self.db.execute(jobs)).scalars():
            parsed = _payload_uuid({"snapshot_id": raw}, "snapshot_id")
            if parsed is not None:
                found.add(parsed)
        return found

    async def by_job(self, job_run_id: UUID) -> HealthScan | None:
        """The scan row a scan job wrote, or None (not ended yet, or ended with no row)."""
        stmt = (
            self._select()
            .where(HealthScan.job_run_id == _uuid("job_run_id", job_run_id))
            .order_by(HealthScan.created_at.desc(), HealthScan.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def previous_for_sku(
        self, account_id: UUID, seller_sku: str, before_scan_id: UUID
    ) -> HealthScan | None:
        """D11 baseline: the newest `succeeded` snapshot scan of the SKU on the account created
        before the scan `before_scan_id` (by `(created_at, id)`), **on the same rubric**: equal
        `checks_version`, `engine_version` and `category_pack_version` (None on both counts as
        equal). A score from other checks, another engine or another pack is not comparable, so
        neither a pin move nor a pack that takes effect later reads as a drop. A draft or creation-gate scan has
        no snapshot, so it is never a baseline; None when the scan is unknown or no scan on its
        rubric precedes it. A baseline is rateable other content: a scan with a score, not
        `insufficient_data`, whose snapshot's `content_digest` differs (`_rateable_baseline`)."""
        _uuid("account_id", account_id)
        before = await self.get(before_scan_id)
        if before is None:
            return None
        scan, snap = HealthScan, ListingSnapshot
        own = aliased(ListingSnapshot)
        before_digest = (
            select(own.content_digest)
            .where(own.tenant_id == self.tenant_id, own.id == before.snapshot_id)
            .scalar_subquery()
        )
        stmt = self._scoped_read(
            select(scan)
            .join(snap, and_(snap.id == scan.snapshot_id, snap.tenant_id == scan.tenant_id))
            .where(
                self._criterion_for(scan),
                self._criterion_for(snap),
                snap.marketplace_account_id == account_id,
                snap.seller_sku == seller_sku,
                scan.status == "succeeded",
                scan.checks_version == before.checks_version,
                scan.engine_version == before.engine_version,
                scan.category_pack_version.is_not_distinct_from(before.category_pack_version),
                scan.id != before.id,
                *_rateable_baseline(scan, snap, before_digest),
                or_(
                    scan.created_at < before.created_at,
                    and_(scan.created_at == before.created_at, scan.id < before.id),
                ),
            )
            .order_by(scan.created_at.desc(), scan.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalars().first()

    async def monitor_scans_since(
        self,
        account_id: UUID | None,
        *,
        since: datetime | None = None,
        listing_id: UUID | None = None,
        seller_sku: str | None = None,
        after: tuple[datetime, UUID] | None = None,
        limit: int | None = None,
    ) -> builtins.list[MonitorScanRow]:
        """Succeeded `monitor` scans (newest first, keyset `(created_at, id)` below `after`), each
        with its SKU and its baseline score (the SKU's previous succeeded snapshot scan on the
        same rubric, one correlated subquery; `previous_for_sku`). Filters: the account, `since`
        (`created_at >= since`), a listing, a SKU."""
        scan, snap = HealthScan, ListingSnapshot
        bs, bn = aliased(HealthScan), aliased(ListingSnapshot)
        baseline = (
            select(bs.score)
            .join(bn, and_(bn.id == bs.snapshot_id, bn.tenant_id == bs.tenant_id))
            .where(
                bs.tenant_id == self.tenant_id,
                bs.tenant_id == scan.tenant_id,
                bn.marketplace_account_id == snap.marketplace_account_id,
                bn.seller_sku == snap.seller_sku,
                bs.status == "succeeded",
                bs.checks_version == scan.checks_version,
                bs.engine_version == scan.engine_version,
                bs.category_pack_version.is_not_distinct_from(scan.category_pack_version),
                *_rateable_baseline(bs, bn, snap.content_digest),
                or_(
                    bs.created_at < scan.created_at,
                    and_(bs.created_at == scan.created_at, bs.id < scan.id),
                ),
            )
            .order_by(bs.created_at.desc(), bs.id.desc())
            .limit(1)
            .correlate(scan, snap)
            .scalar_subquery()
        )
        where: builtins.list[Any] = [
            self._criterion_for(scan),
            self._criterion_for(snap),
            scan.reason == "monitor",
            scan.status == "succeeded",
        ]
        if account_id is not None:
            where.append(snap.marketplace_account_id == _uuid("account_id", account_id))
        if since is not None:
            where.append(scan.created_at >= since)
        if listing_id is not None:
            where.append(snap.listing_id == _uuid("listing_id", listing_id))
        if seller_sku is not None:
            where.append(snap.seller_sku == seller_sku)
        if after is not None:
            at, last = after
            where.append(or_(scan.created_at < at, and_(scan.created_at == at, scan.id < last)))
        stmt = (
            select(
                scan,
                snap.marketplace_account_id,
                snap.seller_sku,
                snap.listing_id,
                baseline.label("baseline"),
            )
            .join(snap, and_(snap.id == scan.snapshot_id, snap.tenant_id == scan.tenant_id))
            .where(*where)
            .order_by(scan.created_at.desc(), scan.id.desc())
        )
        if limit is not None:
            stmt = stmt.limit(limit)
        stmt = self._scoped_read(stmt)
        return [
            MonitorScanRow(
                scan=row[0],
                account_id=row[1],
                seller_sku=row[2],
                listing_id=row[3],
                baseline=row[4],
            )
            for row in (await self.db.execute(stmt)).all()
        ]

    async def update_one(self, id: UUID, /, **values: object) -> None:
        _append_only("health_scans")


class HealthCheckResultRepository(TenantScopedRepository[HealthCheckResult]):
    model = HealthCheckResult

    async def add_many(self, rows: Sequence[HealthCheckResult]) -> builtins.list[HealthCheckResult]:
        """Insert a scan's check results (in the scan row's transaction)."""
        return [await self.add(row) for row in rows]

    async def for_scan(self, scan_id: UUID) -> builtins.list[HealthCheckResult]:
        stmt = (
            self._select()
            .where(HealthCheckResult.scan_id == _uuid("scan_id", scan_id))
            .order_by(HealthCheckResult.check_id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def update_one(self, id: UUID, /, **values: object) -> None:
        _append_only("health_check_results")


class HealthIssueRepository(TenantScopedRepository[HealthIssue]):
    model = HealthIssue

    async def add_many(self, rows: Sequence[HealthIssue]) -> builtins.list[HealthIssue]:
        """Insert a scan's issues (`approval_required` stays its default, true)."""
        return [await self.add(row) for row in rows]

    async def for_scan(self, scan_id: UUID) -> builtins.list[HealthIssue]:
        stmt = (
            self._select()
            .where(HealthIssue.scan_id == _uuid("scan_id", scan_id))
            .order_by(HealthIssue.issue_key)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def dismiss_for_row(self, listing_issue_id: UUID) -> int:
        """A person dismissed the Inbox row these open issues are mirrored into: `dismissed`, so
        the answer stays with the check and its scan. `status` is one of the two columns app_rw may
        update here."""
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(HealthIssue)
            .where(
                criterion,
                HealthIssue.listing_issue_id == _uuid("listing_issue_id", listing_issue_id),
                HealthIssue.status == "open",
            )
            .values(status="dismissed")
        ).returning(HealthIssue.id)
        return len((await self.db.execute(stmt)).all())

    async def checks_of_rows(self, listing_issue_ids: Sequence[UUID]) -> dict[UUID, set[str]]:
        """Every check behind each of these Inbox rows: the check ids of the scan issues mirrored
        into it. A row no stored issue names is absent."""
        wanted = sorted({_uuid("listing_issue_id", i) for i in listing_issue_ids})
        if not wanted:
            return {}
        stmt = (
            self._select()
            .where(HealthIssue.listing_issue_id.in_(wanted))
            .with_only_columns(HealthIssue.listing_issue_id, HealthIssue.check_ids)
        )
        found: dict[UUID, set[str]] = {}
        for row_id, checks in (await self.db.execute(stmt)).all():
            found[row_id] = found.get(row_id, set()) | set(checks)
        return found


class OptimizationVersionRepository(TenantScopedRepository[OptimizationVersion]):
    model = OptimizationVersion

    async def get(self, fix_id: UUID) -> OptimizationVersion | None:
        return await self.get_by_id(_uuid("fix_id", fix_id))

    async def add_proposed(
        self,
        listing_id: UUID,
        before_version_id: UUID,
        before_digest: bytes,
        before_scan_id: UUID,
    ) -> UUID:
        """A new `proposed` fix; a second open fix of the listing is 409 `LISTING_BUSY`
        (`uq_optimization_versions_open`)."""
        if not isinstance(before_digest, bytes) or len(before_digest) != DIGEST_BYTES:
            raise ValueError("before_digest must be 32 bytes")
        row = OptimizationVersion(
            listing_id=_uuid("listing_id", listing_id),
            before_version_id=_uuid("before_version_id", before_version_id),
            before_digest=before_digest,
            before_scan_id=_uuid("before_scan_id", before_scan_id),
        )
        return (await self.add(row)).id

    async def _write(self, fix_id: UUID, where: Sequence[Any], values: dict[str, Any]) -> bool:
        stmt = self._scoped_write(
            update(OptimizationVersion)
            .where(
                OptimizationVersion.id == _uuid("fix_id", fix_id),
                self._tenant_criterion(include_platform=False),
                *where,
            )
            .values(**values)
            .returning(OptimizationVersion.id)
        )
        try:
            result = await self.db.execute(stmt)
        except IntegrityError as exc:
            raise to_conflict(exc) from exc
        return result.first() is not None

    async def set_after(
        self,
        fix_id: UUID,
        after_version_id: UUID,
        after_digest: bytes,
        after_scan_id: UUID | None,
    ) -> bool:
        """Link the drafted version, once: only a `proposed` fix with no after-version."""
        if not isinstance(after_digest, bytes) or len(after_digest) != DIGEST_BYTES:
            raise ValueError("after_digest must be 32 bytes")
        return await self._write(
            fix_id,
            [
                OptimizationVersion.state == "proposed",
                OptimizationVersion.after_version_id.is_(None),
            ],
            {
                "after_version_id": _uuid("after_version_id", after_version_id),
                "after_digest": after_digest,
                "after_scan_id": (
                    None if after_scan_id is None else _uuid("after_scan_id", after_scan_id)
                ),
            },
        )

    async def move(
        self, fix_id: UUID, *, from_states: Sequence[str], to: str, at: datetime
    ) -> bool:
        """`from_states -> to`, stamping `to`'s time column; False when the fix is in no state of
        `from_states` (nothing written)."""
        if to not in FIX_STATES or not from_states or set(from_states) - FIX_STATES:
            raise ValueError("unknown fix state")
        values: dict[str, Any] = {"state": to}
        stamp = FIX_STAMPS.get(to)
        if stamp is not None:
            values[stamp] = at
        return await self._write(
            fix_id, [OptimizationVersion.state.in_(builtins.list(from_states))], values
        )

    async def set_verify_scan(self, fix_id: UUID, scan_id: UUID) -> bool:
        """Name the verify scan of a `published` fix."""
        return await self._write(
            fix_id,
            [OptimizationVersion.state == "published"],
            {"verify_scan_id": _uuid("scan_id", scan_id)},
        )

    async def open_for_listing(
        self, listing_id: UUID, *, for_update: bool = False
    ) -> OptimizationVersion | None:
        """The listing's open fix (`proposed`, `validated`, `approved` or `published`), if any."""
        stmt = self._select().where(
            OptimizationVersion.listing_id == _uuid("listing_id", listing_id),
            OptimizationVersion.state.in_(OPEN_FIX_STATES),
        )
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def by_after_version(self, version_id: UUID) -> OptimizationVersion | None:
        """The fix whose drafted version this is (newest first; a version is one fix's)."""
        stmt = (
            self._select()
            .where(OptimizationVersion.after_version_id == _uuid("version_id", version_id))
            .order_by(OptimizationVersion.proposed_at.desc(), OptimizationVersion.id.desc())
            .limit(1)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def ids_by_after_version(self, version_ids: Sequence[UUID]) -> dict[UUID, UUID]:
        """drafted version -> its fix, in one query (`by_after_version` for many)."""
        wanted = sorted(set(version_ids))
        if not wanted:
            return {}
        stmt = (
            self._select()
            .where(OptimizationVersion.after_version_id.in_(wanted))
            .order_by(OptimizationVersion.proposed_at, OptimizationVersion.id)
            .with_only_columns(OptimizationVersion.after_version_id, OptimizationVersion.id)
        )
        return {row[0]: row[1] for row in (await self.db.execute(stmt)).all()}

    async def sent_ids(self, fix_ids: Sequence[UUID]) -> set[UUID]:
        """The fixes among `fix_ids` that were sent to the marketplace (`SENT_FIX_STATES`)."""
        wanted = sorted(set(fix_ids))
        if not wanted:
            return set()
        stmt = (
            self._select()
            .where(
                OptimizationVersion.id.in_(wanted),
                OptimizationVersion.state.in_(sorted(SENT_FIX_STATES)),
            )
            .with_only_columns(OptimizationVersion.id)
        )
        return {row[0] for row in (await self.db.execute(stmt)).all()}

    async def page(
        self,
        *,
        listing_id: UUID | None = None,
        state: str | None = None,
        after: tuple[datetime, UUID] | None = None,
        limit: int = 50,
    ) -> tuple[builtins.list[OptimizationVersion], bool]:
        """Fixes, newest first, keyset `(proposed_at, id)`; `(rows, has_more)`."""
        stmt = self._select()
        if listing_id is not None:
            stmt = stmt.where(OptimizationVersion.listing_id == _uuid("listing_id", listing_id))
        if state is not None:
            if state not in FIX_STATES:
                raise ValueError("unknown fix state")
            stmt = stmt.where(OptimizationVersion.state == state)
        if after is not None:
            at, last = after
            stmt = stmt.where(
                or_(
                    OptimizationVersion.proposed_at < at,
                    and_(OptimizationVersion.proposed_at == at, OptimizationVersion.id < last),
                )
            )
        stmt = stmt.order_by(
            OptimizationVersion.proposed_at.desc(), OptimizationVersion.id.desc()
        ).limit(limit + 1)
        rows = builtins.list((await self.db.execute(stmt)).scalars())
        return rows[:limit], len(rows) > limit
