"""`listings` and `listing_versions` (DATABASE.md:740-789, §6.1 :1376-1402; S18 T3, T5).

- `ListingRepository`: reads (plain or `FOR UPDATE`), `create` (status `created`, event `create`;
  a concurrent creator of the same `(product_id, marketplace)` gets 409 `LISTING_BUSY`), the
  newest `listing_generate` job of a listing, and `move`: the one writer of `status`. A move
  always sets `last_event` and `status_reason` explicitly (DATABASE.md:1402). A `UserActor` move
  needs the session's user GUC to be that user; a `JobActor` move binds the job GUC for its
  statement only (`bind_job_actor`). The guard's refusals come back as their 409s
  (`LST01` → `INVALID_STATUS_TRANSITION`, `LST02` → `LISTING_PAUSED|LISTING_ARCHIVED`).
- `ListingVersionRepository`: the next version number (call it under the listing lock), the
  INSERT of an immutable version, and reads scoped to one listing.

S19 adds `ListingRepository.lock_many(ids)` (every target listing `FOR UPDATE` in one statement,
in id order, so two overlapping approve batches cannot deadlock, DATABASE.md §7.1) and
`page(filters, after=, limit=)`: the review queue (`validated` or `needs_review`, not paused or
archived) oldest first by `(status_changed_at, id)`, any other filter newest first by
`(last_event_at, id)`.

`ListingRepository.preview_source` (S20 T18) reads what a marketplace adapter needs to know about
one listing, SELECT only and under the tenant's RLS session: the listing, its current version,
its product, the product's live children (sorted by SKU, a family's send order) and the template
the version pinned (`listing_versions.category_template_id`, current or not). Each table is read
through its own tenant-scoped repository; the template is platform-global. Another tenant's
listing id is `None`, exactly as an unknown one.
"""

from __future__ import annotations

import builtins
import uuid
from collections.abc import AsyncIterator, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind
from mkos_schemas.jobs import CategoryTemplate as WireTemplate
from sqlalchemy import exists, func, literal, not_, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.core.errors import ConflictError, RowCountError
from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.db.integrity import map_db_error, to_conflict
from app.db.job_context import bind_job_actor, unbind_job_actor
from app.db.models.catalog import Product, ProductColourway, VariantMatrixCell
from app.db.models.catalog_assets import Image
from app.db.models.listings import Listing, ListingVersion
from app.db.models.ops import JobRun
from app.db.session import USER_INFO_KEY
from app.repositories.base import TenantScopedRepository
from app.repositories.home import in_bucket, waiting_only
from app.repositories.templates import CategoryTemplateRepository, PinnedTemplate, takes_current

__all__ = [
    "QUEUE_STATUSES",
    "DbNow",
    "JobActor",
    "ListingFilter",
    "ListingRepository",
    "ListingVersionRepository",
    "NewVersion",
    "PreviewSource",
    "SourceProduct",
    "SourceVersion",
    "UserActor",
]


QUEUE_STATUSES: Final = frozenset({"validated", "needs_review"})
# S21: the columns a publish or a status sync writes (with or without a status change)
PUBLISH_COLUMNS: Final = frozenset(
    {
        "published_version_id",
        "live_version_id",
        "first_published_at",
        "last_published_at",
        "external_id",
        "marketplace_sku",
        "marketplace_state",
        "marketplace_state_changed_at",
        "live_url",
        "live_confirmed_at",
        "last_synced_at",
        "next_sync_at",
        "sync_poll_count",
        "marketplace_account_id",
        "last_event_at",
    }
)
PAGE_LIMIT_MAX: Final = 200


@dataclass(frozen=True, slots=True)
class ListingFilter:
    status: str | None = None
    marketplace: str | None = None
    product_id: uuid.UUID | None = None
    bucket: str | None = None
    """A Home bucket filter (`app.repositories.home.BUCKET_FILTERS`), so the list a Home count
    opens holds exactly the listings it counts."""
    skip_waiting: bool = False
    """Leave out the listings that only wait for a marketplace format (`home.waiting_only`)."""

    @property
    def queue(self) -> bool:
        """The review queue: oldest first by `status_changed_at` (BACKEND-ARCHITECTURE §3.5)."""
        return self.status in QUEUE_STATUSES


@asynccontextmanager
async def job_actor(db: Any, job_id: uuid.UUID | None) -> AsyncIterator[None]:
    """Name `job_id` as the actor of the statements inside (S21: `li_guard` lets only a publish or
    sync job write an item `live`); None binds nothing. A refused statement aborts the
    transaction, so the GUC dies with it."""
    if job_id is None:
        yield
        return
    await bind_job_actor(db, job_id)
    yield
    await unbind_job_actor(db)


@dataclass(frozen=True, slots=True)
class DbNow:
    """A column value the database stamps: `now() + offset` (S21: publish and sync times)."""

    offset: timedelta = timedelta(0)


def db_values(values: Mapping[str, Any]) -> dict[str, Any]:
    """`DbNow` values as `now() + offset` expressions; anything else as given."""
    return {
        k: (func.now() + v.offset if v.offset else func.now()) if isinstance(v, DbNow) else v
        for k, v in values.items()
    }


@dataclass(frozen=True, slots=True)
class UserActor:
    user_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class JobActor:
    """A worker move: only the generation worker, its persist and the job hooks build one (a meta
    test pins the call sites)."""

    job_id: uuid.UUID


Actor = UserActor | JobActor


class _Jobs(TenantScopedRepository[JobRun]):
    model = JobRun


@dataclass(frozen=True, slots=True)
class SourceVersion:
    id: uuid.UUID
    version: int
    content: Mapping[str, Any]
    category_template_id: uuid.UUID | None


@dataclass(frozen=True, slots=True)
class SourceProduct:
    id: uuid.UUID
    sku: str
    variation_theme: str | None
    attributes: Mapping[str, Any] = field(default_factory=dict)
    variant_attributes: Mapping[str, str] = field(default_factory=dict)
    colour_key: str | None = None
    """A child's colourway key, through its available matrix cell (S22 C1); else None."""
    colour_sku: str | None = None


@dataclass(frozen=True, slots=True)
class PreviewSource:
    listing_id: uuid.UUID
    marketplace: str
    category: str
    status: str
    product: SourceProduct
    version: SourceVersion | None
    """None while the listing has no current version."""
    children: tuple[SourceProduct, ...] = ()
    template: PinnedTemplate | None = None
    """None when the version pinned no template, or a template with no `product_type`."""
    colour_images: Mapping[str, tuple[uuid.UUID, ...]] = field(default_factory=dict)
    """colour_key -> the live images of that colourway, main first, then by position (S22 C1)."""
    live: bool = False
    """SI9 B4: the listing has a published version (its next full send is an update)."""
    current_template: WireTemplate | None = None
    """18 Nov: the category's current template when the version pinned
    another one, so an issue on an attribute only it maps reaches the seller; else None."""


class _Versions(TenantScopedRepository[ListingVersion]):
    model = ListingVersion


class _Products(TenantScopedRepository[Product]):
    model = Product


class _Cells(TenantScopedRepository[VariantMatrixCell]):
    model = VariantMatrixCell


class _Colourways(TenantScopedRepository[ProductColourway]):
    model = ProductColourway


class _Images(TenantScopedRepository[Image]):
    model = Image


@dataclass(frozen=True)
class ListingFacts:
    """A listing as a bulk draft classifies it (v2-2 T13)."""

    listing_id: uuid.UUID
    status: str
    paused: bool
    archived: bool


class ListingRepository(TenantScopedRepository[Listing]):
    model = Listing

    def _pairs_select(self, pairs: Sequence[tuple[uuid.UUID, str]]) -> Any:
        wanted = sorted(set(pairs))
        return (
            self._select()
            .where(tuple_(Listing.product_id, Listing.marketplace).in_(wanted))
            .with_only_columns(
                Listing.id,
                Listing.product_id,
                Listing.marketplace,
                Listing.status,
                Listing.paused_at.is_not(None),
                Listing.archived_at.is_not(None),
            )
            .order_by(Listing.id)
        )

    @staticmethod
    def _facts(rows: Any) -> dict[tuple[uuid.UUID, str], ListingFacts]:
        return {
            (row[1], row[2]): ListingFacts(row[0], row[3], bool(row[4]), bool(row[5]))
            for row in rows
        }

    async def statuses_for_pairs(
        self, pairs: Sequence[tuple[uuid.UUID, str]]
    ) -> dict[tuple[uuid.UUID, str], ListingFacts]:
        """v2-2 T13: `(product_id, marketplace)` -> the listing's facts, in one read; a pair with
        no listing of this tenant is absent."""
        if not pairs:
            return {}
        return self._facts((await self.db.execute(self._pairs_select(pairs))).all())

    async def lock_pairs(
        self, pairs: Sequence[tuple[uuid.UUID, str]]
    ) -> dict[tuple[uuid.UUID, str], ListingFacts]:
        """v2-2 T13 (B4): the same read `FOR UPDATE`, in listing id order, held to commit, so a
        bulk draft classifies each listing under its lock."""
        if not pairs:
            return {}
        stmt = self._pairs_select(pairs).with_for_update(of=Listing)
        return self._facts((await self.db.execute(stmt)).all())

    def _own_session(self) -> None:
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("listings write for another tenant's unit of work")

    async def get(self, listing_id: uuid.UUID) -> Listing | None:
        return await self.get_by_id(listing_id)

    async def get_many(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Listing]:
        """The listings among `ids` of this tenant, in one SELECT, not locked."""
        wanted = sorted({_uuid(i) for i in ids})
        if not wanted:
            return {}
        stmt = self._select().where(Listing.id.in_(wanted))
        return {row.id: row for row in (await self.db.execute(stmt)).scalars()}

    async def product_ids(self, listing_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, uuid.UUID]:
        """listing id -> its product id, for the given listings of this tenant."""
        if not listing_ids:
            return {}
        stmt = (
            self._select()
            .where(Listing.id.in_(list(set(listing_ids))))
            .with_only_columns(Listing.id, Listing.product_id)
        )
        return {row[0]: row[1] for row in (await self.db.execute(stmt)).all()}

    async def any_for_product(self, product_id: uuid.UUID) -> bool:
        """True when the product has a listing of any status (SI1: its category is then fixed)."""
        stmt = (
            self._select()
            .where(Listing.product_id == product_id)
            .with_only_columns(Listing.id)
            .limit(1)
        )
        return (await self.db.execute(stmt)).first() is not None

    def import_rooted_select(self, listing_id: uuid.UUID) -> Any:
        """The `import_rooted` statement (v2-5 W2-A; a unit test reads its SQL)."""
        v = ListingVersion
        return (
            _Versions(self.db, self.tenant_id)
            ._select()
            .where(
                v.listing_id == listing_id,
                v.origin == "import",
                v.parent_version_id.is_(None),
            )
            .with_only_columns(v.id)
            .limit(1)
        )

    async def import_rooted(self, listing_id: uuid.UUID) -> bool:
        """v2-5 W2-A (CD14): True when the listing's root version (the one with no parent) came
        from a marketplace import, i.e. Kuinn adopted a listing it did not create. Tenant-scoped:
        another tenant's listing reads False. No switch is read here or by any caller."""
        stmt = self.import_rooted_select(listing_id)
        return (await self.db.execute(stmt)).first() is not None

    def brought_in_titles_select(self, product_id: uuid.UUID) -> Any:
        """The `brought_in_titles` statement: root `import` versions of the product's listings and
        of its style's (the size run copies a style's title to its sizes)."""
        v = ListingVersion
        style = (
            _Products(self.db, self.tenant_id)
            ._select()
            .where(Product.id == product_id, Product.parent_product_id.is_not(None))
            .with_only_columns(Product.parent_product_id)
        )
        listings = (
            self._select()
            .where(or_(Listing.product_id == product_id, Listing.product_id.in_(style)))
            .with_only_columns(Listing.id)
        )
        return (
            _Versions(self.db, self.tenant_id)
            ._select()
            .where(
                v.listing_id.in_(listings),
                v.origin == "import",
                v.parent_version_id.is_(None),
            )
            .with_only_columns(v.content_json["content"]["title"].astext)
        )

    async def brought_in_titles(self, product_id: uuid.UUID) -> set[str]:
        """The marketplace titles Kuinn stored when the seller brought this product's listing in:
        the marketplace's words, not the seller's name for the product."""
        rows = (await self.db.execute(self.brought_in_titles_select(product_id))).scalars()
        return {title for title in rows if title}

    async def insert_adopted(self, new: AdoptedListing) -> None:
        """v2-5 W2-B: the `listings` row of a listing brought in from the marketplace, already
        published there: `status published`,
        `marketplace_state processing` until the queued status sync reads it live, the current
        and published pointers on the `import` version the caller inserts next in the same
        transaction (the two FKs are deferred to commit here), no approved or live version, and
        the first and last publish times set to the read's `fetched_at`."""
        self._own_session()
        await self.db.execute(
            text(
                "SET CONSTRAINTS fk_listings_current_version_id, "
                "fk_listings_published_version_id DEFERRED"
            )
        )
        stmt = pg_insert(Listing).values(
            id=new.listing_id,
            tenant_id=self.tenant_id,
            product_id=new.product_id,
            marketplace=new.marketplace,
            category=new.category,
            status="published",
            marketplace_state="processing",
            marketplace_state_changed_at=new.published_at,
            current_version_id=new.version_id,
            published_version_id=new.version_id,
            first_published_at=new.published_at,
            last_published_at=new.published_at,
            external_id=new.external_id,
            marketplace_sku=new.marketplace_sku,
            marketplace_account_id=new.account_id,
        )
        try:
            await self.db.execute(stmt)
        except IntegrityError as exc:
            raise to_conflict(exc) from exc
        except DBAPIError as exc:
            mapped = map_db_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise

    async def for_product(self, product_id: uuid.UUID) -> list[Listing]:
        """Every listing of the product in id order, unlocked (SI13: the planner's read-only
        recategorise check)."""
        stmt = self._select().where(Listing.product_id == product_id).order_by(Listing.id)
        return list((await self.db.execute(stmt)).scalars())

    async def for_product_for_update(self, product_id: uuid.UUID) -> list[Listing]:
        """Every listing of the product, locked in id order with NOWAIT (SI9 recategorize). The
        caller already holds the product row, and a generation persist takes the listing before
        the product, so waiting here could deadlock: a held listing is `LISTING_BUSY` (409)."""
        stmt = (
            self._select()
            .where(Listing.product_id == product_id)
            .order_by(Listing.id)
            .with_for_update(nowait=True)
            .execution_options(populate_existing=True)
        )
        try:
            return list((await self.db.execute(stmt)).scalars())
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) == "55P03":
                raise ConflictError(ErrorCode.LISTING_BUSY, "listings") from exc
            raise

    async def set_category(self, listing_id: uuid.UUID, category: str) -> None:
        """SI9 recategorize: the listing's category (its next generation uses that category's
        template); never on a listing the marketplace has seen (the service checks)."""
        self._own_session()
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(Listing).where(Listing.id == listing_id, criterion).values(category=category)
        ).returning(Listing.id)
        if (await self.db.execute(stmt)).scalar_one_or_none() is None:
            raise RowCountError(1, 0)

    async def set_locks(self, listing_id: uuid.UUID, paths: Sequence[str]) -> Listing:
        """Client feedback 14: the listing's locked paths (the seller's edits no regenerate
        changes), the whole set. Returns the updated row (the caller holds its lock)."""
        self._own_session()
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(Listing)
            .where(Listing.id == listing_id, criterion)
            .values(locked_paths=list(paths))
        ).returning(Listing)
        row = (
            await self.db.execute(stmt, execution_options={"populate_existing": True})
        ).scalar_one_or_none()
        if row is None:
            raise RowCountError(1, 0)
        return row

    async def archive_for_deleted_product(
        self, listing_ids: Sequence[uuid.UUID], user_id: uuid.UUID
    ) -> list[uuid.UUID]:
        """Product delete (DATABASE.md "Pause and archive": soft-deleting a product archives its
        listings): stamp `archived_at` and the user, event `archive`, and drop the sync slot.
        The status is kept (the guard freezes it from now on). A pause is lifted, since the two
        overlays are exclusive. Never on a `generating` or `publishing` listing (the CHECK
        refuses it; the service checks first). Returns the ids archived now."""
        self._own_session()
        if not listing_ids:
            return []
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(Listing)
            .where(
                criterion,
                Listing.id.in_(sorted(set(listing_ids))),
                Listing.archived_at.is_(None),
            )
            .values(
                archived_at=func.now(),
                archived_by_user_id=user_id,
                paused_at=None,
                paused_by_user_id=None,
                next_sync_at=None,
                last_event="archive",
                last_event_at=func.now(),
            )
        ).returning(Listing.id)
        try:
            found = (await self.db.execute(stmt)).scalars()
        except IntegrityError as exc:
            raise to_conflict(exc) from exc
        return sorted(found)

    async def unarchive_for_revived_product(self, product_id: uuid.UUID) -> list[uuid.UUID]:
        """A CSV import revived a deleted product: lift the archive its delete set on the
        product's listings (event `unarchive`), so the product can be drafted again instead of
        every generate answering 409 `LISTING_ARCHIVED`. The status is untouched (the guard only
        checks a status change) and no sync slot is set: a deleted product's listing was never
        with a marketplace. Returns the ids unarchived."""
        self._own_session()
        stmt = self._scoped_write(
            update(Listing)
            .where(
                self._tenant_criterion(include_platform=False),
                Listing.product_id == product_id,
                Listing.archived_at.is_not(None),
            )
            .values(
                archived_at=None,
                archived_by_user_id=None,
                last_event="unarchive",
                last_event_at=func.now(),
            )
        ).returning(Listing.id)
        return sorted((await self.db.execute(stmt)).scalars())

    async def reviewable_for_product(self, product_id: uuid.UUID) -> list[Listing]:
        """SI9 B5 (CP-D15): the product's listings a reject re-validates (`validated`,
        `needs_review`, `approved`; not paused or archived), locked `FOR UPDATE SKIP LOCKED`, so
        a listing another transaction holds (a generation, a publish) is skipped, never waited
        on; its own run re-checks later."""
        stmt = (
            self._select()
            .where(
                Listing.product_id == product_id,
                Listing.status.in_(("validated", "needs_review", "approved")),
                Listing.paused_at.is_(None),
                Listing.archived_at.is_(None),
            )
            .order_by(Listing.id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        return list((await self.db.execute(stmt)).scalars())

    async def get_for_update(
        self, listing_id: uuid.UUID, *, skip_locked: bool = False
    ) -> Listing | None:
        """The row, locked `FOR UPDATE`. `skip_locked`: None at once when another transaction
        holds it (a read's re-check never waits, so two reads never deadlock)."""
        stmt = (
            self._select()
            .where(Listing.id == listing_id)
            .with_for_update(skip_locked=skip_locked)
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def lock_many(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, Listing]:
        """Every listing of this tenant among `ids`, locked `FOR UPDATE` in id order in one
        statement; unknown and other tenants' ids are absent."""
        wanted = sorted({_uuid(i) for i in ids})
        if not wanted:
            return {}
        stmt = (
            self._select()
            .where(Listing.id.in_(wanted))
            .order_by(Listing.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return {row.id: row for row in (await self.db.execute(stmt)).scalars()}

    async def page(
        self,
        filters: ListingFilter,
        *,
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
    ) -> tuple[builtins.list[Listing], bool]:
        """One keyset page (module docstring) and whether more rows follow."""
        if isinstance(limit, bool) or not 1 <= limit <= PAGE_LIMIT_MAX:
            raise ValueError(f"limit must be in 1..{PAGE_LIMIT_MAX}")
        # an archived listing (its product was deleted) is in no list
        stmt = self._select().where(Listing.archived_at.is_(None))
        if filters.status is not None:
            stmt = stmt.where(Listing.status == filters.status)
        if filters.marketplace is not None:
            stmt = stmt.where(Listing.marketplace == filters.marketplace)
        if filters.product_id is not None:
            stmt = stmt.where(Listing.product_id == filters.product_id)
        if filters.bucket is not None:
            stmt = stmt.where(in_bucket(filters.bucket))
        if filters.skip_waiting:
            stmt = stmt.where(not_(waiting_only()))
        if filters.queue:
            stmt = stmt.where(Listing.paused_at.is_(None), Listing.archived_at.is_(None))
            key = (Listing.status_changed_at, Listing.id)
        else:
            key = (Listing.last_event_at, Listing.id)
        if after is not None:
            at, row_id = after
            bound = tuple_(literal(at, key[0].type), literal(row_id, Listing.id.type))
            stmt = stmt.where(tuple_(*key) > bound if filters.queue else tuple_(*key) < bound)
        order = (key[0].asc(), key[1].asc()) if filters.queue else (key[0].desc(), key[1].desc())
        rows = builtins.list(
            (await self.db.execute(stmt.order_by(*order).limit(limit + 1))).scalars()
        )
        return rows[:limit], len(rows) > limit

    async def shown_page(
        self, *, after: tuple[datetime, uuid.UUID] | None, limit: int
    ) -> tuple[builtins.list[Listing], bool]:
        """V2 week 2 T48: the listings the marketplace has shown live once (not archived), newest
        first by `(created_at, id)`, which never moves while a caller pages; whether more follow."""
        if isinstance(limit, bool) or not 1 <= limit <= PAGE_LIMIT_MAX:
            raise ValueError(f"limit must be in 1..{PAGE_LIMIT_MAX}")
        key = (Listing.created_at, Listing.id)
        stmt = self._select().where(
            Listing.archived_at.is_(None), Listing.live_confirmed_at.is_not(None)
        )
        if after is not None:
            at, row_id = after
            bound = tuple_(literal(at, key[0].type), literal(row_id, key[1].type))
            stmt = stmt.where(tuple_(*key) < bound)
        stmt = stmt.order_by(key[0].desc(), key[1].desc()).limit(limit + 1)
        rows = builtins.list((await self.db.execute(stmt)).scalars())
        return rows[:limit], len(rows) > limit

    async def get_by_pair_for_update(
        self, product_id: uuid.UUID, marketplace: str
    ) -> Listing | None:
        stmt = (
            self._select()
            .where(Listing.product_id == product_id, Listing.marketplace == marketplace)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def create(self, product_id: uuid.UUID, marketplace: str, category: str) -> Listing:
        """A `created` listing; a concurrent creator of the pair waits for the winner and then
        gets 409 `LISTING_BUSY` (ON CONFLICT DO NOTHING, so the transaction stays usable)."""
        self._own_session()
        stmt = (
            pg_insert(Listing)
            .values(
                tenant_id=self.tenant_id,
                product_id=product_id,
                marketplace=marketplace,
                category=category,
            )
            .on_conflict_do_nothing(index_elements=[Listing.product_id, Listing.marketplace])
            .returning(Listing.id)
        )
        try:
            new_id = (await self.db.execute(stmt)).scalar_one_or_none()
        except IntegrityError as exc:
            raise to_conflict(exc) from exc
        except DBAPIError as exc:
            mapped = map_db_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise
        if new_id is None:
            raise ConflictError(ErrorCode.LISTING_BUSY, "uq_listings_product_id_marketplace")
        created = await self.get_for_update(new_id)
        if created is None:  # unreachable: our own row in our own transaction
            raise ConflictError(ErrorCode.LISTING_BUSY, "uq_listings_product_id_marketplace")
        return created

    async def generation_failed_ids(self) -> builtins.list[uuid.UUID]:
        """Ids of the tenant's `failed/generation_failed` listings, not paused or archived, in id
        order (the fix-state repair, 0052)."""
        stmt = (
            self._select()
            .where(
                Listing.status == "failed",
                Listing.status_reason == "generation_failed",
                Listing.paused_at.is_(None),
                Listing.archived_at.is_(None),
            )
            .order_by(Listing.id)
            .with_only_columns(Listing.id)
        )
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def latest_generate_job_id(self, listing_id: uuid.UUID) -> uuid.UUID | None:
        jobs = _Jobs(self.db, self.tenant_id)
        stmt = (
            jobs._select()
            .where(
                JobRun.listing_id == listing_id,
                JobRun.kind == JobKind.LISTING_GENERATE.value,
            )
            .order_by(JobRun.queued_at.desc(), JobRun.id.desc())
            .limit(1)
            .with_only_columns(JobRun.id)
        )
        found: uuid.UUID | None = (await self.db.execute(stmt)).scalar_one_or_none()
        return found

    async def generate_job_ids(self, listing_id: uuid.UUID, *, limit: int) -> list[uuid.UUID]:
        """The listing's newest `limit` generate job ids, newest first (the order
        `latest_generate_job_id` reads)."""
        jobs = _Jobs(self.db, self.tenant_id)
        stmt = (
            jobs._select()
            .where(
                JobRun.listing_id == listing_id,
                JobRun.kind == JobKind.LISTING_GENERATE.value,
            )
            .order_by(JobRun.queued_at.desc(), JobRun.id.desc())
            .limit(limit)
            .with_only_columns(JobRun.id)
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def move(
        self,
        listing: Listing,
        *,
        to: str,
        event: str,
        actor: Actor,
        reason: str | None = None,
        current_version_id: uuid.UUID | None = None,
        clear_approval: bool = False,
        approved_version_id: uuid.UUID | None = None,
        columns: Mapping[str, Any] | None = None,
    ) -> Listing:
        """The one status writer (module docstring). Returns the updated row. `columns` (S21)
        are publish and sync columns written in the same UPDATE, so `ck_published` and the
        event rules see them with the new status."""
        self._own_session()
        if clear_approval and approved_version_id is not None:
            raise ValueError("a move either clears the approval or sets it")
        extra = db_values(columns or {})
        if set(extra) - PUBLISH_COLUMNS:
            raise ValueError("only the publish and sync columns ride on a move")
        values: dict[str, Any] = {
            **extra,
            "status": to,
            "status_reason": reason,
            "last_event": event,
        }
        if current_version_id is not None:
            values["current_version_id"] = current_version_id
        if clear_approval:
            values["approved_version_id"] = None
        if approved_version_id is not None:
            values["approved_version_id"] = approved_version_id
        if isinstance(actor, UserActor):
            if self.db.info.get(USER_INFO_KEY) != actor.user_id:
                raise ValueError("a user move needs that user's unit of work")
        elif not isinstance(actor, JobActor):
            raise TypeError("actor must be a UserActor or a JobActor")
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(Listing).where(Listing.id == listing.id, criterion).values(**values)
        ).returning(Listing)
        try:
            if isinstance(actor, JobActor):
                await bind_job_actor(self.db, actor.job_id)
            row = (
                await self.db.execute(stmt, execution_options={"populate_existing": True})
            ).scalar_one_or_none()
            # a refused statement aborts the transaction, so the GUC dies with it; only a
            # successful move clears it for the statements that follow
            if isinstance(actor, JobActor):
                await unbind_job_actor(self.db)
        except DBAPIError as exc:
            mapped = map_db_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise
        if row is None:
            raise ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, "listings")
        return row

    async def set_columns(
        self,
        listing_id: uuid.UUID,
        *,
        event: str | None = None,
        job_id: uuid.UUID | None = None,
        **values: Any,
    ) -> bool:
        """Publish and sync columns with no status change (S21): the account at the first
        submission, the sync schedule, a marketplace state the sync read. `event` (`sync` or
        `refresh_requested`) stamps `last_event`/`last_event_at` (DATABASE.md:770: only when a
        state changed); `job_id` binds the job GUC for `external_id`/`marketplace_sku`."""
        self._own_session()
        if not values or set(values) - PUBLISH_COLUMNS:
            raise ValueError("only the publish and sync columns are written here")
        values = db_values(values)
        if event is not None:
            values = {**values, "last_event": event, "last_event_at": func.now()}
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(Listing).where(Listing.id == listing_id, criterion).values(**values)
        ).returning(Listing.id)
        try:
            if job_id is not None:
                await bind_job_actor(self.db, job_id)
            row = (await self.db.execute(stmt)).scalar_one_or_none()
            if job_id is not None:
                await unbind_job_actor(self.db)
        except DBAPIError as exc:
            mapped = map_db_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise
        return row is not None

    async def set_remote_check(
        self,
        listing_id: uuid.UUID,
        version_id: uuid.UUID,
        status: str,
        *,
        only_version: uuid.UUID | None = None,
        only_status: str | None = None,
    ) -> bool:
        """SI11: the marketplace dry run's state on one version (`ck_listings_remote_check`):
        `pending` clears the time, a verdict stamps it. `only_version` writes only while the
        stored check still names that version (a late verdict never overwrites a newer one);
        `only_status` only while it still has that status (part B fix round 2)."""
        self._own_session()
        if status not in ("pending", "clean", "issues", "failed"):
            raise ValueError("unknown remote check status")
        criterion = self._tenant_criterion(include_platform=False)
        stmt = update(Listing).where(Listing.id == listing_id, criterion)
        if only_version is not None:
            stmt = stmt.where(Listing.remote_check_version_id == only_version)
        if only_status is not None:
            stmt = stmt.where(Listing.remote_check_status == only_status)
        stmt = self._scoped_write(
            stmt.values(
                remote_check_version_id=version_id,
                remote_check_status=status,
                remote_check_at=None if status == "pending" else func.now(),
            )
        ).returning(Listing.id)
        return (await self.db.execute(stmt)).scalar_one_or_none() is not None

    async def repoint_account(
        self, marketplace: str, from_ids: Sequence[uuid.UUID], to_id: uuid.UUID
    ) -> builtins.list[uuid.UUID]:
        """Re-point every listing of `marketplace` pinned to one of `from_ids` (the tenant's
        revoked accounts) to `to_id`, its new active account (DATABASE.md:760); the ids moved.
        No status changes, so a paused or archived listing moves too."""
        self._own_session()
        if not from_ids:
            return []
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(Listing)
            .where(
                criterion,
                Listing.marketplace == marketplace,
                Listing.marketplace_account_id.in_(tuple(from_ids)),
            )
            .values(marketplace_account_id=to_id)
        ).returning(Listing.id)
        return builtins.list((await self.db.execute(stmt)).scalars())

    async def lock_due_for_sync(self, listing_id: uuid.UUID) -> Listing | None:
        """The listing, locked `FOR UPDATE SKIP LOCKED`, if its sync is still due (S21 T22: a
        second scheduler pass skips a row another holds; the enqueue sets `next_sync_at` NULL)."""
        stmt = (
            self._select()
            .where(
                Listing.id == listing_id,
                Listing.next_sync_at.is_not(None),
                Listing.next_sync_at <= func.now(),
                Listing.paused_at.is_(None),
                Listing.archived_at.is_(None),
                Listing.status != "publishing",
            )
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def lock_watched_without_slot(self, listing_id: uuid.UUID) -> Listing | None:
        """V2 week 2 T40: the listing, locked `FOR UPDATE SKIP LOCKED`, if it is still watched with
        no next read (`watched_rule`); None when it is not, or another transaction holds it."""
        stmt = (
            self._select()
            .where(Listing.id == listing_id, *watched_rule())
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def latest_job_id(self, listing_id: uuid.UUID, kind: JobKind) -> uuid.UUID | None:
        """The listing's newest job of `kind` (S21 CP3: a retry job's parent)."""
        jobs = _Jobs(self.db, self.tenant_id)
        stmt = (
            jobs._select()
            .where(JobRun.listing_id == listing_id, JobRun.kind == JobKind(kind).value)
            .order_by(JobRun.queued_at.desc(), JobRun.id.desc())
            .limit(1)
            .with_only_columns(JobRun.id)
        )
        found: uuid.UUID | None = (await self.db.execute(stmt)).scalar_one_or_none()
        return found

    async def preview_source(
        self, listing_id: uuid.UUID, *, version: SourceVersion | None = None
    ) -> PreviewSource | None:
        """The listing's adapter input. SI9 B4: with `version` (content not stored yet: the
        generation persist and the edit check it before the insert), that version replaces the
        current one, and the template is the one it pins. 18 Nov: a listing the marketplace
        never accepted is built with its category's current template instead (`takes_current`)."""
        lst = Listing
        row = (
            await self.db.execute(
                self._select()
                .where(lst.id == listing_id)
                .with_only_columns(
                    lst.id,
                    lst.marketplace,
                    lst.category,
                    lst.status,
                    lst.product_id,
                    lst.current_version_id,
                    lst.published_version_id,
                    lst.live_version_id,
                )
            )
        ).one_or_none()
        if row is None:
            return None
        products = _Products(self.db, self.tenant_id)
        product = await _product(products, row.product_id)
        if product is None:
            return None
        if version is None:
            version = await self._version(row.id, row.current_version_id)
        template = None
        if version is not None and version.category_template_id is not None:
            pinned = await CategoryTemplateRepository(self.db).pinned(version.category_template_id)
            template = pinned if pinned is not None and pinned.product_type else None
        current_template = None
        if template is not None:
            templates = CategoryTemplateRepository(self.db)
            current = await templates.current(row.marketplace, row.category)
            accepted = row.published_version_id is not None or row.live_version_id is not None
            if current is not None and takes_current(
                pinned_id=template.id,
                pinned_category=template.template.category,
                current_id=current.id,
                listing_category=row.category,
                accepted=accepted,
            ):
                # 18 Nov: never accepted, so built with the current template (`takes_current`)
                latest = await templates.pinned(current.id)
                if latest is not None and latest.product_type:
                    template = latest
            if current is not None and current.id != template.id:
                current_template = current.template
        children = await _children(products, product.id)
        colour_images: dict[str, tuple[uuid.UUID, ...]] = {}
        if children:
            children, colour_images = await self._colours(product.id, children)
        return PreviewSource(
            listing_id=row.id,
            marketplace=row.marketplace,
            category=row.category,
            status=row.status,
            product=product,
            version=version,
            children=children,
            template=template,
            colour_images=colour_images,
            live=row.published_version_id is not None,
            current_template=current_template,
        )

    async def _colours(
        self, style_id: uuid.UUID, children: tuple[SourceProduct, ...]
    ) -> tuple[tuple[SourceProduct, ...], dict[str, tuple[uuid.UUID, ...]]]:
        """Each child's colourway (its available matrix cell -> a live colourway) and each
        colourway's live images (S22 C1; DATABASE.md:438, :441-452, :480). SELECTs only, each
        through its own tenant-scoped repository (RLS and the guard)."""
        cells = _Cells(self.db, self.tenant_id)
        cell_rows = (
            await self.db.execute(
                cells._select()
                .where(
                    VariantMatrixCell.style_product_id == style_id,
                    VariantMatrixCell.availability == "available",
                    VariantMatrixCell.variant_product_id.is_not(None),
                )
                .with_only_columns(
                    VariantMatrixCell.variant_product_id, VariantMatrixCell.colourway_id
                )
            )
        ).all()
        colourways = _Colourways(self.db, self.tenant_id)
        cw_rows = (
            await self.db.execute(
                colourways._select()
                .where(
                    ProductColourway.style_product_id == style_id,
                    ProductColourway.deleted_at.is_(None),
                )
                .with_only_columns(
                    ProductColourway.id,
                    ProductColourway.colour_key,
                    ProductColourway.colour_sku,
                    ProductColourway.attributes,
                )
            )
        ).all()
        by_colourway = {
            r.id: (r.colour_key, r.colour_sku, _normalized_colour(r.attributes))
            for r in cw_rows
            if r.colour_key
        }
        by_child = {
            r.variant_product_id: by_colourway[r.colourway_id]
            for r in cell_rows
            if r.colourway_id in by_colourway
        }
        images = _Images(self.db, self.tenant_id)
        image_rows = (
            await self.db.execute(
                images._select()
                .where(
                    Image.product_id == style_id,
                    Image.colourway_id.is_not(None),
                    Image.deleted_at.is_(None),
                )
                .with_only_columns(Image.id, Image.colourway_id, Image.slot, Image.position)
            )
        ).all()
        grouped: dict[str, list[Any]] = {}
        for image in image_rows:
            colour = by_colourway.get(image.colourway_id)
            if colour is not None:
                grouped.setdefault(colour[0], []).append(image)
        colour_images = {
            key: tuple(
                i.id for i in sorted(rows, key=lambda i: (i.slot != "main", i.position, str(i.id)))
            )
            for key, rows in sorted(grouped.items())
        }
        enriched = tuple(
            _with_colour(child, *by_child[child.id]) if child.id in by_child else child
            for child in children
        )
        return enriched, colour_images

    async def _version(
        self, listing_id: uuid.UUID, version_id: uuid.UUID | None
    ) -> SourceVersion | None:
        if version_id is None:
            return None
        v = ListingVersion
        repo = _Versions(self.db, self.tenant_id)
        row = (
            await self.db.execute(
                repo._select()
                .where(v.id == version_id, v.listing_id == listing_id)
                .with_only_columns(v.id, v.version, v.content_json, v.category_template_id)
            )
        ).one_or_none()
        if row is None:
            return None
        return SourceVersion(row.id, row.version, dict(row.content_json), row.category_template_id)


@dataclass(frozen=True, slots=True)
class AdoptedListing:
    """The columns of an adopted listing's `listings` INSERT (v2-5 W2-B)."""

    listing_id: uuid.UUID
    product_id: uuid.UUID
    marketplace: str
    category: str
    account_id: uuid.UUID
    version_id: uuid.UUID
    external_id: str | None
    marketplace_sku: str
    published_at: datetime


@dataclass(frozen=True, slots=True)
class NewVersion:
    """The columns of one `listing_versions` INSERT (DATABASE.md:779-785)."""

    listing_id: uuid.UUID
    version: int
    content_json: dict[str, Any]
    generated_by_user_id: uuid.UUID
    origin: str
    locale: str = "en-IN"
    image_reports_json: Sequence[Any] = ()
    edited_by_user_id: uuid.UUID | None = None
    parent_version_id: uuid.UUID | None = None
    changed_paths: Sequence[str] | None = None
    rules_version: int | None = None
    category_template_id: uuid.UUID | None = None
    job_id: uuid.UUID | None = None
    attempts_used: int = 0
    id: uuid.UUID | None = None


class ListingVersionRepository(TenantScopedRepository[ListingVersion]):
    model = ListingVersion

    async def next_version(self, listing_id: uuid.UUID) -> int:
        stmt = (
            self._select()
            .where(ListingVersion.listing_id == listing_id)
            .with_only_columns(func.coalesce(func.max(ListingVersion.version), 0))
        )
        return int((await self.db.execute(stmt)).scalar_one()) + 1

    async def insert(self, new: NewVersion) -> ListingVersion:
        """A Core INSERT of the writable columns only: `app_rw` holds no INSERT on the two
        approval columns (lv_guard privileges, DATABASE.md:789)."""
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("listing_versions write for another tenant's unit of work")
        stmt = (
            pg_insert(ListingVersion)
            .values(
                id=new.id or uuid.uuid4(),
                tenant_id=self.tenant_id,
                listing_id=new.listing_id,
                version=new.version,
                content_json=new.content_json,
                image_reports_json=list(new.image_reports_json),
                generated_by_user_id=new.generated_by_user_id,
                edited_by_user_id=new.edited_by_user_id,
                origin=new.origin,
                parent_version_id=new.parent_version_id,
                changed_paths=None if new.changed_paths is None else list(new.changed_paths),
                locale=new.locale,
                rules_version=new.rules_version,
                category_template_id=new.category_template_id,
                job_id=new.job_id,
                attempts_used=new.attempts_used,
            )
            .returning(ListingVersion)
        )
        try:
            row = (
                await self.db.execute(stmt, execution_options={"populate_existing": True})
            ).scalar_one()
        except IntegrityError as exc:
            raise to_conflict(exc) from exc
        except DBAPIError as exc:
            mapped = map_db_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise
        return row

    async def ai_written(
        self, listing_id: uuid.UUID
    ) -> builtins.list[tuple[uuid.UUID, str, datetime]]:
        """Client feedback 14: `(id, origin, created_at)` of the listing's `generation` and
        `regeneration` versions (an edit or a fact-only version is the seller's)."""
        stmt = (
            self._select()
            .where(
                ListingVersion.listing_id == listing_id,
                ListingVersion.origin.in_(("generation", "regeneration")),
            )
            .with_only_columns(ListingVersion.id, ListingVersion.origin, ListingVersion.created_at)
        )
        return [(vid, str(origin), at) for vid, origin, at in (await self.db.execute(stmt)).all()]

    async def get(self, listing_id: uuid.UUID, version_id: uuid.UUID) -> ListingVersion | None:
        stmt = self._select().where(
            ListingVersion.listing_id == listing_id, ListingVersion.id == version_id
        )
        return (await self.db.execute(stmt)).scalar_one_or_none()

    async def current(self, listing: Listing) -> ListingVersion | None:
        if listing.current_version_id is None:
            return None
        return await self.get(listing.id, listing.current_version_id)

    async def get_many(self, ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, ListingVersion]:
        """The versions among `ids` of this tenant, in one SELECT (S19: a batch's current
        versions)."""
        wanted = sorted({_uuid(i) for i in ids})
        if not wanted:
            return {}
        stmt = self._select().where(ListingVersion.id.in_(wanted))
        return {row.id: row for row in (await self.db.execute(stmt)).scalars()}

    async def page_for_listing(
        self,
        listing_id: uuid.UUID,
        *,
        after: tuple[datetime, uuid.UUID] | None,
        limit: int,
    ) -> tuple[builtins.list[ListingVersion], bool]:
        """Item 17: one page of the listing's versions, the highest version number first, and
        whether more rows follow. The order is `version` (unique per listing), not `created_at`:
        `now()` is the transaction start, so a slow generation can take the next number after a
        quicker edit yet carry the earlier stamp. The cursor keeps the shared `(created_at, id)`
        shape; its id anchors the page at that row's version (an unknown id gives no rows)."""
        if isinstance(limit, bool) or not 1 <= limit <= PAGE_LIMIT_MAX:
            raise ValueError(f"limit must be in 1..{PAGE_LIMIT_MAX}")
        v = ListingVersion
        stmt = self._select().where(v.listing_id == listing_id)
        if after is not None:
            _, row_id = after
            anchor = (
                select(v.version)
                .where(v.listing_id == listing_id, v.id == literal(row_id, v.id.type))
                .scalar_subquery()
            )
            stmt = stmt.where(v.version < anchor)
        stmt = stmt.order_by(v.version.desc()).limit(limit + 1)
        rows = builtins.list((await self.db.execute(stmt)).scalars())
        return rows[:limit], len(rows) > limit

    async def chain_links(self, listing_id: uuid.UUID) -> builtins.list[Any]:
        """Every version of a listing with the columns the contributor chain walks (S19 T4)."""
        v = ListingVersion
        stmt = (
            self._select()
            .where(v.listing_id == listing_id)
            .with_only_columns(
                v.id,
                v.origin,
                v.parent_version_id,
                v.changed_paths,
                v.generated_by_user_id,
                v.edited_by_user_id,
            )
        )
        return builtins.list((await self.db.execute(stmt)).all())

    async def approve(
        self, listing_id: uuid.UUID, version_id: uuid.UUID, approver: uuid.UUID
    ) -> bool | None:
        """`UPDATE ... SET approved_by_user_id WHERE approved_by_user_id IS NULL` (DATABASE.md
        §7.1). `lv_guard` stamps `approved_at` and refuses a maker, an editor, an inactive or
        non-approving member or a stale version with MKC01 (→ `ConflictError`
        MAKER_CHECKER_VIOLATION). Returns the row's `self_approved` as `lv_guard` wrote it
        (ADR-0031), or None when the version was already approved."""
        if self.db.info.get(TENANT_INFO_KEY) != self.tenant_id:
            raise CrossTenantQueryError("listing_versions write for another tenant's unit of work")
        criterion = self._tenant_criterion(include_platform=False)
        stmt = self._scoped_write(
            update(ListingVersion)
            .where(
                ListingVersion.id == version_id,
                ListingVersion.listing_id == listing_id,
                ListingVersion.approved_by_user_id.is_(None),
                criterion,
            )
            .values(approved_by_user_id=approver)
        ).returning(ListingVersion.self_approved)
        try:
            row: bool | None = (await self.db.execute(stmt)).scalar_one_or_none()
        except DBAPIError as exc:
            mapped = map_db_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise
        return row


def _uuid(value: object) -> uuid.UUID:
    if not isinstance(value, uuid.UUID):
        raise ValueError("listing ids must be UUIDs")
    return value


_PRODUCT_COLUMNS = (
    Product.id,
    Product.sku,
    Product.variation_theme,
    Product.attributes,
    Product.variant_attributes,
)


def _source(row: Any) -> SourceProduct:
    return SourceProduct(
        id=row.id,
        sku=row.sku,
        variation_theme=row.variation_theme,
        attributes=dict(row.attributes or {}),
        variant_attributes={str(k): str(v) for k, v in (row.variant_attributes or {}).items()},
    )


def _normalized_colour(attributes: Any) -> str | None:
    """The colourway's normalized colour (the CSV's `normalized_color`), lower-cased; None when
    the seller gave none (the colour key, the seller value lower-cased, is used then)."""
    fact = attributes.get("color") if isinstance(attributes, Mapping) else None
    value = fact.get("normalized") if isinstance(fact, Mapping) else None
    return value.strip().lower() if isinstance(value, str) and value.strip() else None


def _with_colour(
    child: SourceProduct, colour_key: str, colour_sku: str | None, normalized: str | None = None
) -> SourceProduct:
    """A child with its colourway. Its colour axis value is the colourway's normalized colour
    when there is one (spec L2108: the marketplace gets the accepted value, the seller's value
    stays on the colourway); the colourway identity (`colour_key`) never changes."""
    variant = dict(child.variant_attributes)
    if normalized is not None and "color" in variant:
        variant["color"] = normalized
    return SourceProduct(
        id=child.id,
        sku=child.sku,
        variation_theme=child.variation_theme,
        attributes=child.attributes,
        variant_attributes=variant,
        colour_key=colour_key,
        colour_sku=colour_sku,
    )


async def _product(repo: _Products, product_id: uuid.UUID) -> SourceProduct | None:
    stmt = (
        repo._select()
        .where(Product.id == product_id, Product.deleted_at.is_(None))
        .with_only_columns(*_PRODUCT_COLUMNS)
    )
    row = (await repo.db.execute(stmt)).one_or_none()
    return None if row is None else _source(row)


async def _children(repo: _Products, parent_id: uuid.UUID) -> tuple[SourceProduct, ...]:
    stmt = (
        repo._select()
        .where(Product.parent_product_id == parent_id, Product.deleted_at.is_(None))
        .with_only_columns(*_PRODUCT_COLUMNS)
    )
    rows = (await repo.db.execute(stmt)).all()
    # code-point order, independent of the database collation
    return tuple(sorted((_source(r) for r in rows), key=lambda p: (p.sku, str(p.id))))


SYNC_TENANTS: Final = ("trial", "active")


async def due_for_sync(
    session: Any, *, limit: int = 500, marketplaces: Sequence[str] | None = None
) -> builtins.list[tuple[uuid.UUID, uuid.UUID]]:
    """`(tenant_id, listing_id)` of every listing whose status sync is due (S21 T22;
    `ix_listings_sync_due`): `next_sync_at <= now()`, not paused, archived or publishing, in a
    `trial`/`active` tenant, pinned to an `active` account (a revoked or `needs_reconnect` one
    keeps its slot), oldest slot first; with `marketplaces`, only listings of those (the
    scheduler passes the enabled ones, S22 T21, so a switched-off marketplace keeps its slot).
    Cross-tenant: run it only in `platform_scope()` (the periodic scheduler); it reads ids only."""
    from app.db.models.catalog_assets import MarketplaceAccount
    from app.db.models.tenancy import Tenant

    extra = () if marketplaces is None else (Listing.marketplace.in_(tuple(marketplaces)),)
    stmt = (
        select(Listing.tenant_id, Listing.id)
        .where(
            *extra,
            Listing.next_sync_at.is_not(None),
            Listing.next_sync_at <= func.now(),
            Listing.paused_at.is_(None),
            Listing.archived_at.is_(None),
            Listing.status != "publishing",
            exists(
                select(Tenant.id).where(
                    Tenant.id == Listing.tenant_id, Tenant.status.in_(SYNC_TENANTS)
                )
            ),
            # a sync reads through the listing's own account: a revoked or needs_reconnect one
            # keeps the slot due until the listing is on an active account again
            exists(
                select(MarketplaceAccount.id).where(
                    MarketplaceAccount.tenant_id == Listing.tenant_id,
                    MarketplaceAccount.id == Listing.marketplace_account_id,
                    MarketplaceAccount.status == "active",
                )
            ),
        )
        .order_by(Listing.next_sync_at, Listing.id)
        .limit(limit)
    )
    return [(row.tenant_id, row.id) for row in (await session.execute(stmt)).all()]


def watched_rule() -> tuple[Any, ...]:
    """V2 week 2 T40: a listing `services.status_sync.watched` says yes to, that has no next read
    and no read running (`listing_status_sync`, which sets the next slot itself)."""
    return (
        Listing.next_sync_at.is_(None),
        Listing.live_confirmed_at.is_not(None),
        Listing.paused_at.is_(None),
        Listing.archived_at.is_(None),
        Listing.status.not_in(("published", "publishing")),
        or_(
            Listing.status != "failed",
            Listing.status_reason.is_distinct_from("publish_partial"),
        ),
        not_(
            exists(
                select(JobRun.id).where(
                    JobRun.tenant_id == Listing.tenant_id,
                    JobRun.listing_id == Listing.id,
                    JobRun.kind == JobKind.LISTING_STATUS_SYNC.value,
                    JobRun.status.in_(("queued", "running")),
                )
            )
        ),
    )


async def watched_without_slot(
    session: Any,
    *,
    limit: int,
    marketplaces: Sequence[str],
    tenants: Collection[uuid.UUID] | None,
) -> builtins.list[tuple[uuid.UUID, uuid.UUID]]:
    """`(tenant_id, listing_id)` of the watched listings with no next read (`watched_rule`), the
    longest unread first, in a `trial`/`active` tenant and on an `active` account, as
    `due_for_sync` asks; with `tenants`, only theirs. Cross-tenant: run it only in
    `platform_scope()` (the periodic scheduler); it reads ids only."""
    from app.db.models.catalog_assets import MarketplaceAccount
    from app.db.models.tenancy import Tenant

    extra = () if tenants is None else (Listing.tenant_id.in_(sorted(tenants)),)
    stmt = (
        select(Listing.tenant_id, Listing.id)
        .where(
            *extra,
            *watched_rule(),
            Listing.marketplace.in_(tuple(marketplaces)),
            exists(
                select(Tenant.id).where(
                    Tenant.id == Listing.tenant_id, Tenant.status.in_(SYNC_TENANTS)
                )
            ),
            exists(
                select(MarketplaceAccount.id).where(
                    MarketplaceAccount.tenant_id == Listing.tenant_id,
                    MarketplaceAccount.id == Listing.marketplace_account_id,
                    MarketplaceAccount.status == "active",
                )
            ),
        )
        .order_by(Listing.last_synced_at.asc().nulls_first(), Listing.id)
        .limit(limit)
    )
    return [(row.tenant_id, row.id) for row in (await session.execute(stmt)).all()]
