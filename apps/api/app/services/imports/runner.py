"""The `bulk_import` job body (DATABASE.md:954-976; BACKEND-ARCHITECTURE §3.3; S13 B9-B12, PD10,
Q7, Q12).

`run_import(ctx)` reads the import's CSV object (or, for a rows retry, the failed rows' stored
cells), builds **units** and runs them in batches, one transaction per batch:

- A unit is one standalone row, or one whole family: every row whose `parent_style_id` names the
  same style, plus the row whose `seller_sku` is that style, in order of first appearance. A
  family never spans two commits, even when its rows are scattered through the file (Q12).
- A batch is whole units up to `BATCH_ROWS` rows (a larger family is a batch of its own). Each
  batch commit also writes the job's progress (`result_json = {import_id, progress_pct}`, Q8),
  fenced on the claimed attempt, so a worker whose lease was reaped stops at its next commit.
- A resumed run (after a crash or a shutdown abort) skips every unit whose rows all have a
  finished `import_rows` row and re-runs the rest; every write is an upsert, so a re-run is
  idempotent.
- A rows retry re-runs the failed rows; each failed family member is re-checked with its
  imported siblings (loaded from their stored cells as context, never written), so the family
  checks and the style's identity stay those of the first run (invariant 10).

Each row (B4 → duplicate SKU → category lookup → writes) runs in its own SAVEPOINT: the product
upsert, its facts (FactWriter), its parties, its colourway and matrix cell, and its `imported`
`import_rows` row. A database refusal rolls back that row alone and writes a `failed` row whose
message names the A.6 column from a fixed table, never the cell or the driver message. Rows are
written `imported` or `failed`, never `pending`. The body never starts generation (T67).

A family is two passes (DATABASE.md:971-974, T17): pass 1 upserts the style (its title, brand
and classification must agree across the family, else `CROSS_FIELD_MISMATCH` on the row that
disagrees) and its colourways; pass 2 writes each child with its available cell, then one
derived `not_provided` cell per missing colour x size, so the matrix is complete. A style SKU
that is a saved standalone (the variants screen's "Save variants") is converted as the size run
converts it (`family_conversion`): a barcode, stock reference or own size fails the family with
`VARIATION_INVALID`, its GTIN exemption moves to the variants without a barcode, and its unsent
listings go back to `blocked/validation_errors`. Parties
(B11): the manufacturer is matched on its dedupe key with the address kept whole (a PIN is
taken only when exactly one trails it); consumer care equal to the brand default is inherited
(no product override), otherwise a nameless consumer-care party, never an invented name.

G2 (`SHEET_PHOTOS_ENABLED`, read once per run): each written row's photo links become
`photo_links` rows inside the row's savepoint (`app.services.photo_links.plan_row`; no network,
and a refused link write never fails the row): a standalone or style row's on its product, a
variant row's on its style and, on a family split by colour, its colourway. Each batch commit
then queues one download job per product that got a new or requeued link. Off: nothing is written.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, JobKind
from mkos_schemas.errors import MAX_ERROR_ITEMS, ErrorItem, ErrorReport

from app.adapters.storage import (
    StorageNotFound,
    StorageUnavailable,
    csv_bucket,
    get_storage,
)
from app.core.config import get_settings
from app.core.errors import ConflictError, InputError, RowCountError
from app.core.logging import get_logger
from app.db.models.catalog import Product
from app.db.models.ops import Import
from app.repositories.brand_profile import BrandPromptRepository
from app.repositories.column_maps import ImportColumnMapRepository
from app.repositories.facts import FactWriter
from app.repositories.imports import (
    ImportRepository,
    ImportRowRepository,
    RowWrite,
    mapped_categories,
)
from app.repositories.jobs import JobRunRepository
from app.repositories.listings import UserActor
from app.repositories.parties import BrandProfileRepository, BusinessPartyRepository, PartyFields
from app.repositories.products import ProductRepository, ProductUpsert, Upserted
from app.repositories.templates import CategoryTemplateRepository
from app.repositories.transactions import RowDbError, row_savepoint, unit_of_work
from app.repositories.uow import repositories_on
from app.repositories.variants import ColourwayRepository, MatrixCellRepository
from app.services import family_conversion as conversion
from app.services.catalog_categories import category_label
from app.services.category_confirm import settle_on_category_write
from app.services.category_gate import category_enabled, category_hidden
from app.services.imports.column_map import Renamer, apply_map
from app.services.imports.csv_file import CsvRow, ImportFileError, iter_rows
from app.services.imports.db_errors import column_for_field, row_db_item
from app.services.imports.row_model import (
    ProductImportRow,
    RowResult,
    category_hint,
    normalize_row,
    row_error,
    validate_row,
)
from app.services.intake_values import inherited_money_breach
from app.services.photo_links import ImportPlan, enqueue_fetch, new_plan, plan_row
from app.services.product_facts import fact_stamp
from app.workers.errors import JobFailed, RetryableJobError, system_report
from app.workers.policy import POLICIES
from app.workers.registry import JobContext, Outcome

log = get_logger(__name__)
BATCH_ROWS: Final = 100
MAX_SIZE_RUN: Final = 40
_PIN: Final = re.compile(r"(?<![0-9])([1-9][0-9]{5})(?![0-9])")
_TRAILING_PIN: Final = re.compile(r"(?<![0-9])([1-9][0-9]{5})[\s.,;:)-]*$")
_DIGITS: Final = re.compile(r"[^0-9]")
# a saved standalone's identity fact no style may own (family_conversion.blocker)
_HELD: Final = {
    "product_identifier": "the saved product has a barcode; a barcode belongs to one variant, "
    "so clear it on the product and give it to a variant row",
    "stock_ref": "the saved product has a stock reference; clear it before adding variants",
    "attributes.size": "the saved product has its own size; clear it before adding variants",
}


class StaleAttempt(Exception):  # noqa: N818 - control flow: this worker lost its lease
    """The job's progress write was fenced off: a newer attempt owns the job."""


class RowRefused(Exception):  # noqa: N818 - control flow: a check after the row's writes
    """A row's writes broke a cross-row rule; its savepoint rolls back and the row fails with
    `item`."""

    def __init__(self, item: ErrorItem) -> None:
        super().__init__(item.message)
        self.item = item


# ---- units (Q12) ----


@dataclass
class Prepared:
    """One CSV row after the row model: its cells as uploaded, and either the typed row or its
    errors (a row the CSV parser already refused carries only that error)."""

    row_number: int
    raw: dict[str, str]
    sku: str | None
    parent_sku: str | None
    result: RowResult
    errors: list[ErrorItem] = field(default_factory=list)
    # a rows retry's imported family member: validation context only, never written
    skip: bool = False

    @property
    def row(self) -> ProductImportRow | None:
        return None if self.errors else self.result.row


@dataclass
class Unit:
    family: str | None
    rows: list[Prepared]

    @property
    def row_numbers(self) -> set[int]:
        return {p.row_number for p in self.rows if not p.skip}

    @property
    def size(self) -> int:
        """The rows this unit writes (a rows retry's imported context rows are not counted)."""
        return sum(1 for p in self.rows if not p.skip)


def _prepare(
    csv_row: CsvRow,
    brands: Sequence[str],
    renamer: Renamer | None = None,
    categories: Mapping[str, str] = MappingProxyType({}),
) -> Prepared:
    if csv_row.error is not None:
        code, message = csv_row.error
        item = row_error(code, message)
        return Prepared(csv_row.row_number, {}, None, None, RowResult(None, [item]), [item])
    # SI14: a confirmed column map renames the cells; `raw` keeps the file's own keys (the
    # seller's file is the audit truth), so a rows retry renames them again the same way
    cells = csv_row.cells if renamer is None else renamer.row(csv_row.cells)
    norm = normalize_row(cells)
    result = validate_row(norm, brands=brands, categories=categories)
    return Prepared(
        csv_row.row_number,
        dict(csv_row.cells),
        norm.get("seller_sku"),
        norm.get("parent_style_id"),
        result,
        list(result.errors),
    )


def build_units(
    rows: Iterable[CsvRow],
    skip: Collection[int] = (),
    *,
    brands: Sequence[str],
    renamer: Renamer | None = None,
    categories: Mapping[str, str] = MappingProxyType({}),
) -> list[Unit]:
    """Units in file order; the rows numbered in `skip` (a rows retry's imported family
    members) join their family for its checks only. `brands` (SI8): the tenant's own brand
    names, read once per job."""
    ordered = sorted(rows, key=lambda r: r.row_number)
    prepared = [_prepare(r, brands, renamer, categories) for r in ordered]
    for p in prepared:
        p.skip = p.row_number in skip
    families = {p.parent_sku for p in prepared if p.parent_sku}
    units: list[Unit] = []
    by_family: dict[str, Unit] = {}
    for p in prepared:
        key = p.parent_sku or (p.sku if p.sku in families else None)
        if key is None:
            units.append(Unit(None, [p]))
            continue
        if key not in by_family:
            by_family[key] = Unit(key, [])
            units.append(by_family[key])
        by_family[key].rows.append(p)
    return units


def batches(units: Sequence[Unit], size: int | None = None) -> list[list[Unit]]:
    size = BATCH_ROWS if size is None else size
    out: list[list[Unit]] = []
    current: list[Unit] = []
    rows = 0
    for unit in units:
        if current and rows + unit.size > size:
            out.append(current)
            current, rows = [], 0
        current.append(unit)
        rows += unit.size
    if current:
        out.append(current)
    return out


def mark_duplicates(units: Sequence[Unit], earlier: dict[str, int] | None = None) -> None:
    """`DUPLICATE_SKU_IN_FILE` on every repeat of a SKU after its first row (file order); a
    rows retry passes the imported rows' SKUs, which stay the first occurrences.

    A row that failed validation still claims its SKU: otherwise a later repeat of an invalid
    row would import as the first occurrence. Only a typed row gets the error, so an invalid
    repeat does not pile up extra errors."""
    first: dict[str, int] = dict(earlier or {})
    for p in sorted((p for u in units for p in u.rows), key=lambda p: p.row_number):
        if p.sku is None:
            continue
        seen = first.get(p.sku)
        if seen is None:
            first[p.sku] = p.row_number
        elif seen < p.row_number and p.row is not None:
            p.errors.append(
                row_error(ErrorCode.DUPLICATE_SKU_IN_FILE, "seller_sku repeats an earlier row")
            )


# ---- facts ----


class Facts:
    """Seller facts for one run: `source=seller`, `captured_via=import`, one timestamp."""

    def __init__(self, stamp: str) -> None:
        self.stamp = stamp

    def provenance(self) -> dict[str, Any]:
        return {"source": "seller", "captured_via": "import", "updated_at": self.stamp}

    def fact(self, value: Any = None, normalized: Any = None) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if value is not None:
            out["value"] = value
        if normalized is not None:
            out["normalized"] = normalized
        return {**out, **self.provenance()}


# ---- one run ----


@dataclass
class Run:
    ctx: JobContext
    imp: Import
    facts: Facts
    total: int
    done: int = 0
    mapped: set[str] = field(default_factory=set)
    # slug -> label of what this brand may use: the hint of an unknown category names only these
    categories: Mapping[str, str] = field(default_factory=dict)
    brand_care: Any = None
    brand_care_loaded: bool = False
    photo_plan: ImportPlan | None = None  # G2: None while the sheet photo switch is off

    @property
    def tenant(self) -> uuid.UUID:
        return self.ctx.tenant_id

    @property
    def evidence(self) -> str:
        return f"import:{self.imp.id}"


def _failure(code: ErrorCode, message: str, ctx: JobContext) -> JobFailed:
    return JobFailed(
        system_report(
            code,
            message,
            attempt=ctx.attempt,
            max_attempts=POLICIES[JobKind.BULK_IMPORT].max_attempts,
            request_id=ctx.request_id,
        )
    )


def _report(errors: Sequence[ErrorItem], warnings: Sequence[ErrorItem]) -> dict[str, Any] | None:
    items = list(errors) + list(warnings)
    if not items:
        return None
    report = ErrorReport(
        status="failed" if errors else "passed",
        error_code=errors[0].error_code if errors else None,
        retryable=False,
        errors=items[:MAX_ERROR_ITEMS],
    )
    return report.model_dump(mode="json")


@dataclass
class Loaded:
    imp: Import
    finished: set[int]
    retry_rows: list[CsvRow] | None = None
    imported_skus: dict[str, int] = field(default_factory=dict)
    context_rows: set[int] = field(default_factory=set)
    renamer: Renamer | None = None  # SI14: the confirmed column map of the upload


async def _load(ctx: JobContext) -> Loaded:
    """The import (while this job owns it), the finished rows, and for a rows retry the failed
    rows' stored cells, the imported rows' SKUs, and the imported members of every family a
    failed row belongs to (`context_rows`): the retry checks a failed member against its whole
    family, as the first run did, but writes only the failed rows (invariant 10)."""
    async with unit_of_work(ctx.tenant_id) as session:
        jobs = JobRunRepository(session, ctx.tenant_id)
        job = await jobs.get_by_id(ctx.job_run_id)
        if job is None:
            raise _failure(ErrorCode.IMPORT_FAILED, "the import job is missing", ctx)
        imports = ImportRepository(session, ctx.tenant_id)
        imp = await imports.get_for_job(job.entity_id, ctx.job_run_id)
        if imp is None:
            raise _failure(ErrorCode.IMPORT_FAILED, "the import belongs to another job", ctx)
        renamer = await _renamer(session, ctx, imp)
        await imports.mark_running(imp.id, ctx.job_run_id)
        rows = ImportRowRepository(session, ctx.tenant_id)
        if not ctx.payload.get("retry"):
            return Loaded(imp, await rows.finished_row_numbers(imp.id), renamer=renamer)
        # A row the parser refused (more cells than the header, an over-long cell) was stored
        # with no cells (`_prepare`): a retry cannot fix it without a new file, so it keeps its
        # stored error report and is not re-run (KNOWN-ISSUES §E, S26 fix round 1).
        failed = [r for r in await rows.failed_rows(imp.id) if r.raw_row]
        keys = {k for r in failed for k in (r.sku, r.parent_sku) if k}
        family = await rows.imported_family_rows(imp.id, keys)
        retry = [
            CsvRow(r.row_number, {str(k): str(v) for k, v in (r.raw_row or {}).items()})
            for r in [*failed, *family]
        ]
        imported = await rows.imported_skus(imp.id)
        return Loaded(imp, set(), retry, imported, {r.row_number for r in family}, renamer)


async def _renamer(session: Any, ctx: JobContext, imp: Import) -> Renamer | None:
    """SI14: the upload's confirmed column map as a renamer (no map, no renamer)."""
    if imp.column_map_id is None:
        return None
    row = await ImportColumnMapRepository(session, ctx.tenant_id).get(imp.column_map_id)
    if row is None or row.status != "confirmed":
        raise _failure(ErrorCode.IMPORT_FAILED, "the column map is missing", ctx)
    return apply_map(list(row.headers or []), list(row.mappings or []))


async def _read_object(run_ctx: JobContext, imp: Import) -> bytes:
    if not imp.storage_key.startswith(f"{run_ctx.tenant_id}/imports/"):
        raise _failure(ErrorCode.IMPORT_FAILED, "the import object is outside the tenant", run_ctx)
    try:
        return await get_storage().get(csv_bucket(), imp.storage_key)
    except StorageNotFound:
        raise _failure(ErrorCode.IMPORT_FAILED, "the import file is missing", run_ctx) from None
    except StorageUnavailable:
        raise RetryableJobError(ErrorCode.TIMEOUT) from None


async def _known_categories(session: Any, tenant_id: uuid.UUID) -> dict[str, str]:
    """slug -> label of the categories this brand may use, for the hint of an unknown one."""
    settings = get_settings()
    return {
        found.category: category_label(found.category)
        for found in await CategoryTemplateRepository(session).current_categories()
        if category_enabled(found.category, settings, tenant_id=tenant_id)
    }


async def run_import(ctx: JobContext) -> Outcome:
    loaded = await _load(ctx)
    imp, finished, retry_rows = loaded.imp, loaded.finished, loaded.retry_rows
    if retry_rows is None:
        data = await _read_object(ctx, imp)
        try:
            csv_rows = list(iter_rows(data))
        except ImportFileError:
            raise _failure(
                ErrorCode.IMPORT_FAILED, "the import file is not readable", ctx
            ) from None
    else:
        csv_rows = retry_rows
    async with unit_of_work(ctx.tenant_id) as session:  # SI8: one read per job
        brands = await BrandPromptRepository(session, ctx.tenant_id).brand_choices()
        known = await _known_categories(session, ctx.tenant_id)
    units = build_units(
        csv_rows, loaded.context_rows, brands=brands, renamer=loaded.renamer, categories=known
    )
    mark_duplicates(units, loaded.imported_skus)
    todo = [u for u in units if u.size and not u.row_numbers <= finished]
    run = Run(ctx, imp, Facts(fact_stamp(datetime.now(UTC))), total=sum(u.size for u in units))
    run.photo_plan = new_plan(imp.id, imp.created_by)
    run.categories = known
    run.done = run.total - sum(u.size for u in todo)
    for batch in batches(todo):
        await _run_batch(run, batch)
    async with unit_of_work(ctx.tenant_id) as session:
        totals = await ImportRowRepository(session, ctx.tenant_id).totals(imp.id)
    result = {
        "import_id": str(imp.id),
        "progress_pct": 100,
        "total_rows": totals.total,
        "imported": totals.imported,
        "failed": totals.failed,
    }
    log.info(
        "import.finished",
        import_id=str(imp.id),
        imported=totals.imported,
        failed=totals.failed,
        retry=bool(retry_rows is not None),
    )
    return Outcome("partial" if totals.failed else "succeeded", result)


async def _run_batch(run: Run, batch: list[Unit]) -> None:
    async with unit_of_work(run.tenant) as session:
        categories = {p.row.category for u in batch for p in u.rows if p.row is not None}
        # W3C-24: a category hidden from the tenant (NEW_CATEGORIES_ENABLED) reads as unmapped,
        # so its rows fail CATEGORY_NOT_MAPPED and never land; lamps and V1 rows are untouched
        settings = get_settings()
        run.mapped = {
            c
            for c in await mapped_categories(session, categories)
            if not category_hidden(c, settings, tenant_id=run.tenant)
        }
        writer = _Writer(run, session)
        for unit in batch:
            if unit.family is None:
                await writer.standalone(unit.rows[0])
            else:
                await writer.family(unit)
        await _queue_photo_downloads(run, session)
        run.done += sum(u.size for u in batch)
        progress = min(99, (100 * run.done) // max(run.total, 1))
        fenced = await JobRunRepository(session, run.tenant).set_result(
            run.ctx.job_run_id,
            run.ctx.attempt,
            {"import_id": str(run.imp.id), "progress_pct": progress},
        )
        if not fenced:
            raise StaleAttempt("a newer attempt owns the job")
    log.info("import.batch_committed", import_id=str(run.imp.id), rows=run.done)


async def _queue_photo_downloads(run: Run, session: Any) -> None:
    """G2: one download job per product the batch gave a new or requeued photo link, in the
    batch's transaction (a refused enqueue is logged; the sweeper queues it later)."""
    plan = run.photo_plan
    if plan is None or not plan.targets:
        return
    uow = repositories_on(session, run.tenant)
    for product_id in sorted(plan.targets, key=str):
        try:
            async with row_savepoint(session):
                await enqueue_fetch(
                    uow, product_id, created_by=run.imp.created_by, import_id=run.imp.id
                )
        except RowDbError as exc:
            log.warning(
                "import.photo_job_refused",
                import_id=str(run.imp.id),
                product_id=str(product_id),
                sqlstate=exc.sqlstate,
            )
    plan.targets.clear()


# ---- the writes of one batch ----


class _Writer:
    def __init__(self, run: Run, session: Any) -> None:
        self.run = run
        self.session = session
        tenant = run.tenant
        self.products = ProductRepository(session, tenant)
        self.facts = FactWriter(session, tenant)
        self.rows = ImportRowRepository(session, tenant)
        self.parties = BusinessPartyRepository(session, tenant)
        self.colourways = ColourwayRepository(session, tenant)
        self.cells = MatrixCellRepository(session, tenant)
        # G2: the targets the row in progress planned, kept only when its savepoint commits
        self._photo_targets: set[uuid.UUID] = set()
        self._photo_planned = 0

    # -- G2: photo links --

    async def _plan_photos(
        self,
        p: Prepared,
        row: ProductImportRow,
        product_id: uuid.UUID,
        colourway_id: uuid.UUID | None = None,
    ) -> None:
        plan = self.run.photo_plan
        if plan is None or not row.image_urls:
            return
        self._photo_targets |= await plan_row(
            self.session,
            self.run.tenant,
            plan,
            product_id=product_id,
            colourway_id=colourway_id,
            image_urls=row.image_urls,
            main_image_count=row.main_image_count,
            row_number=p.row_number,
        )

    def _photos_begin(self) -> None:
        self._photo_targets = set()
        self._photo_planned = self.run.photo_plan.planned if self.run.photo_plan else 0

    def _photos_end(self, *, committed: bool) -> None:
        plan = self.run.photo_plan
        if plan is not None:
            if committed:
                plan.targets |= self._photo_targets
            else:  # the row's savepoint rolled its links back
                plan.planned = self._photo_planned
        self._photo_targets = set()

    # -- import_rows --

    async def _write_row(
        self,
        p: Prepared,
        status: str,
        product_id: uuid.UUID | None = None,
        errors: Sequence[ErrorItem] = (),
    ) -> None:
        await self.rows.write(
            self.run.imp.id,
            self.run.ctx.job_run_id,
            RowWrite(
                row_number=p.row_number,
                status=status,
                raw_row=p.raw,
                sku=p.sku[:500] if p.sku else None,
                parent_sku=p.parent_sku[:500] if p.parent_sku else None,
                product_id=product_id,
                error_report_json=_report(errors, p.result.warnings),
            ),
        )

    async def _fail(self, p: Prepared, errors: Sequence[ErrorItem]) -> None:
        await self._write_row(p, "failed", errors=errors)

    def _precheck(self, p: Prepared) -> list[ErrorItem]:
        if p.errors:
            return p.errors
        row = p.row
        assert row is not None  # noqa: S101 - no errors means a typed row
        if row.category not in self.run.mapped:
            hint = category_hint(row.category, self.run.categories)
            return [
                row_error(
                    ErrorCode.CATEGORY_NOT_MAPPED,
                    "category has no marketplace template yet" + (f".{hint}" if hint else ""),
                    source=ErrorSource.RULES_ENGINE,
                )
            ]
        return []

    async def _guarded(self, p: Prepared, write: Any) -> uuid.UUID | None:
        """`write()` in the row's savepoint; a refusal becomes the row's `failed` result."""
        self._photos_begin()
        committed = False
        try:
            async with row_savepoint(self.session):
                product_id: uuid.UUID = await write()
                await self._write_row(p, "imported", product_id)
            committed = True
            return product_id
        except RowDbError as exc:
            await self._fail(p, [row_db_item(exc.sqlstate, exc.constraint)])
        except RowRefused as exc:
            await self._fail(p, [exc.item])
        except InputError as exc:
            await self._fail(
                p,
                [
                    row_error(
                        exc.code, f"{column_for_field(exc.field)} was refused by the dictionary"
                    )
                ],
            )
        except RowCountError:
            await self._fail(
                p, [row_error(ErrorCode.VALUE_NOT_ALLOWED, "the row could not be written")]
            )
        finally:
            self._photos_end(committed=committed)
        return None

    # -- standalone (B9) --

    async def standalone(self, p: Prepared) -> None:
        problems = self._precheck(p)
        if problems:
            await self._fail(p, problems)
            return
        row = p.row
        assert row is not None  # noqa: S101
        role = await self.products.family_role_of_sku(row.sku)
        if role is not None and (role[0] is not None or role[1] is not None):
            # a family's member sent as a plain row: a child would be detached from its matrix
            # cell, a style would lose its theme and size run under its children and cells
            reason = (
                "parent_style_id is missing for a variant of a family"
                if role[0] is not None
                else "a family's style must be sent with its children (parent_style_id)"
            )
            await self._fail(p, [row_error(ErrorCode.CROSS_FIELD_MISMATCH, reason)])
            return

        async def write() -> uuid.UUID:
            before = await self.products.category_of_sku(row.sku)
            done = await self._upsert_product(self._upsert(row))
            await self._settle_category(done.id, before, row.category)
            await self._row_facts(done.id, row, level="standalone")
            await self._plan_photos(p, row, done.id)
            return done.id

        await self._guarded(p, write)

    async def _settle_category(
        self, product_id: uuid.UUID, before: str | None, category: str | None
    ) -> None:
        """SI14 (AC6): an import that changes a stored product's category is a seller category
        write, like PATCH: it settles the suggestion and applies the live category review."""
        if category is None or category == before:
            return
        product = await self.products.get_for_update(product_id)
        if product is None:
            return
        await settle_on_category_write(
            repositories_on(self.session, self.run.tenant),
            self.run.imp.created_by,
            product,
            category,
        )

    async def _upsert_product(
        self, upsert: ProductUpsert, *, parent_product_id: uuid.UUID | None = None
    ) -> Upserted:
        """`upsert_by_sku`; a revived row (its product was deleted) gets its archived listings
        back, audited, so it can be drafted again (PD1)."""
        done = await self.products.upsert_by_sku(upsert, parent_product_id=parent_product_id)
        if done.revived:
            uow = repositories_on(self.session, self.run.tenant)
            for listing_id in await uow.listings.unarchive_for_revived_product(done.id):
                await uow.audit.write(
                    tenant_id=self.run.tenant,
                    actor_type="user",
                    actor_user_id=self.run.imp.created_by,
                    action="listing.unarchived",
                    entity_type="listing",
                    entity_id=listing_id,
                    before=json.dumps({"archived": True}),
                    after=json.dumps({"archived": False}),
                    reason=f"product_reimported;{self.run.evidence}",
                )
        return done

    def _upsert(self, row: ProductImportRow, **family: Any) -> ProductUpsert:
        return ProductUpsert(
            sku=family.pop("sku", row.sku),
            title=row.title,
            category=row.category,
            stamp=self.run.facts.provenance(),
            brand_name=row.brand_name,
            sub_category=row.sub_category,
            product_type=row.product_type,
            gender=row.gender,
            source_image_urls=row.image_urls,  # empty keeps the stored URLs (KEEP_WHEN_EMPTY)
            **family,
        )

    async def _row_facts(
        self,
        product_id: uuid.UUID,
        row: ProductImportRow,
        *,
        level: str,
        inherited_exemption: bool | None = None,
    ) -> None:
        """`inherited_exemption`: a variant's style row said `identifier_exemption` (SI5 D15);
        it applies when the variant gives neither a barcode nor its own exemption."""
        f = self.run.facts
        w = self.facts
        for column in ("mrp", "selling_price", "tax_rate", "hsn_code", "country_of_origin"):
            value = getattr(row, column)
            if value is not None:
                await w.set_typed(product_id, column, value, f.provenance())
        exempt = row.identifier_exemption
        if exempt is None and row.identifier_value is None:
            exempt = inherited_exemption
        if row.identifier_value is not None and level != "style":
            await w.set_typed_group(
                product_id,
                {
                    "identifier_type": row.identifier_type,
                    "identifier_value": row.identifier_value,
                    "identifier_status": "provided",
                },
                f.provenance(),
            )
        elif exempt is True and level != "style":
            await w.set_typed_group(
                product_id,
                {"identifier_type": None, "identifier_value": None, "identifier_status": "exempt"},
                f.provenance(),
            )
        if row.package_length_cm is not None:
            await w.set_typed_group(
                product_id,
                {
                    "package_length_cm": row.package_length_cm,
                    "package_breadth_cm": row.package_breadth_cm,
                    "package_height_cm": row.package_height_cm,
                },
                f.provenance(),
            )
        if row.package_weight_g is not None:
            await w.set_typed(product_id, "package_weight_g", row.package_weight_g, f.provenance())
        for key, value in sorted(row.attributes.items()):
            if key == "fiber_composition" and row.fiber_fibres:
                # SI1 D9(a): the seller's text and the parsed fibres
                await w.set_attribute(product_id, key, f.fact(value, list(row.fiber_fibres)))
                continue
            await w.set_attribute(product_id, key, f.fact(value))
        if row.style_number is not None:
            if level == "variant":  # style-owned (`ck_products_style_owned`)
                raise InputError(ErrorCode.FACT_LEVEL_INVALID, "style_number")
            await w.set_typed(product_id, "style_number", row.style_number, f.provenance())
        if row.size_chart_url is not None and level in ("standalone", "style"):
            await w.set_attribute(product_id, "size_chart_url", f.fact(row.size_chart_url))
        if level in ("standalone", "style") and row.size_system is not None:
            await w.set_attribute(product_id, "size_system", f.fact(row.size_system))
        if level == "standalone":
            if row.color_name is not None:
                await w.set_attribute(
                    product_id, "color", f.fact(row.color_name, row.normalized_color)
                )
            if row.size_name is not None or row.size_key is not None:
                await w.set_attribute(product_id, "size", f.fact(row.size_name, row.size_key))
        await self._parties(product_id, row)

    # -- parties (B11) --

    async def _parties(self, product_id: uuid.UUID, row: ProductImportRow) -> None:
        f = self.run.facts
        if row.manufacturer_name is not None:
            address = row.manufacturer_address
            party = await self.parties.match_or_create(
                PartyFields(
                    role="manufacturer",
                    legal_name=row.manufacturer_name,
                    address_line1=address,
                    postal_code=unambiguous_pin(address),
                )
            )
            await self.facts.set_typed(
                product_id,
                "manufacturer_party_id",
                party,
                f.fact(address if address is not None else row.manufacturer_name),
            )
        if row.consumer_care_email is not None or row.consumer_care_phone is not None:
            if await self._is_brand_care(row):
                return  # inherited from the brand default: no product override
            party = await self.parties.match_or_create(
                PartyFields(
                    role="consumer_care",
                    email=row.consumer_care_email,
                    phone=row.consumer_care_phone,
                )
            )
            await self.facts.set_typed(product_id, "consumer_care_party_id", party, f.provenance())

    async def _is_brand_care(self, row: ProductImportRow) -> bool:
        if not self.run.brand_care_loaded:
            self.run.brand_care = await BrandProfileRepository(
                self.session, self.run.tenant
            ).consumer_care()
            self.run.brand_care_loaded = True
        care = self.run.brand_care
        if care is None:
            return False
        return same_contact(
            care.email, care.phone, row.consumer_care_email, row.consumer_care_phone
        )

    # -- families (B10) --

    async def family(self, unit: Unit) -> None:
        key = unit.family
        assert key is not None  # noqa: S101
        for p in unit.rows:
            p.errors = self._precheck(p)
        valid = [p for p in unit.rows if not p.errors]
        style_row = next((p for p in valid if p.sku == key and p.parent_sku is None), None)
        children = [p for p in unit.rows if p is not style_row and p.parent_sku == key]
        orphans = [p for p in unit.rows if p is not style_row and p not in children]
        for p in orphans:  # a second row claiming the style SKU without a parent
            if not p.errors:
                p.errors = [
                    row_error(ErrorCode.DUPLICATE_SKU_IN_FILE, "seller_sku repeats an earlier row")
                ]
        imported = any(p.skip for p in unit.rows)
        lead = _lead(style_row, children, imported)
        if lead is None or lead.row is None:
            await self._fail_all(unit, "the family has no valid row")
            return
        style = lead.row
        rejected_style: Prepared | None = None
        if style_row is not None and style_row is not lead:
            # a rows retry: the failed style row must agree with its imported family
            self._agree(style, [style_row])
            if style_row.errors:
                rejected_style, style_row = style_row, None
        live = [p for p in children if not p.errors]
        self._agree(style, live)
        live = [p for p in live if not p.errors]
        axes = self._axes(live)
        live = [p for p in live if not p.errors]
        sizes: list[str] = []
        colours: dict[str, str] = {}
        for p in live:
            row = p.row
            assert row is not None  # noqa: S101
            if "size" in axes and row.size_key not in sizes:
                sizes.append(row.size_key or "")
            if "color" in axes and row.colour_key not in colours:
                colours[row.colour_key or ""] = row.color_name or ""
        theme = {("size",): "size", ("color",): "color", ("color", "size"): "size_color"}.get(
            tuple(sorted(axes))
        )
        if theme is None or len(sizes) > MAX_SIZE_RUN:
            await self._fail_all(
                unit,
                (
                    "a family needs size_name or color_name on every child"
                    if theme is None
                    else f"a family has at most {MAX_SIZE_RUN} sizes"
                ),
            )
            return

        # pass 1: the style and its colourways. Once a member of the family is imported, the
        # style's identity columns are written only from its own (retried) style row.
        identity = style_row.row if style_row is not None and not style_row.skip else None
        style_id = await self.products.id_of_sku(key) if imported and identity is None else None
        if style_id is None and identity is None:
            identity = style  # a new family: the style comes from its lead
        if identity is not None and await self.products.family_of_sku(key) is not None:
            # the style key is a stored variant of another family: writing it as a style would
            # detach it from that family's matrix cell
            item = row_error(
                ErrorCode.CROSS_FIELD_MISMATCH, "parent_style_id names a variant of another family"
            )
            for p in unit.rows:
                if not p.skip:
                    await self._fail(p, p.errors or [item])
            return
        colourway_ids: dict[str, uuid.UUID] = {}
        # a saved standalone's GTIN exemption, moved to the variants it gains (family_conversion)
        carried_exemption = False

        async def write_style() -> uuid.UUID:
            nonlocal carried_exemption
            if identity is not None:
                standalone = await self.products.standalone_of_sku_for_update(key)
                if standalone is not None:
                    carried_exemption = await self._to_style(standalone)
                before = await self.products.category_of_sku(key)
                done = await self._upsert_product(
                    self._upsert(
                        identity,
                        sku=key,
                        variation_theme=theme,
                        size_run=tuple(sizes) if "size" in axes else None,
                    )
                )
                written = done.id
                await self._settle_category(written, before, identity.category)
                if style_row is not None:
                    await self._row_facts(written, identity, level="style")
                    await self._style_money(written, live)
                    if identity is style_row.row:  # G2: the style row's own links
                        await self._plan_photos(style_row, identity, written)
                elif identity.size_system is not None:
                    await self.facts.set_attribute(
                        written, "size_system", self.run.facts.fact(identity.size_system)
                    )
            else:
                assert style_id is not None  # noqa: S101
                written = style_id
                if "size" in axes:
                    await self.products.extend_size_run(written, sizes)
            for position, (colour_key, name) in enumerate(colours.items(), start=1):
                normalized = next(
                    (
                        p.row.normalized_color
                        for p in live
                        if p.row is not None and p.row.colour_key == colour_key
                    ),
                    None,
                )
                colourway_ids[colour_key] = await self.colourways.upsert(
                    written, self.run.facts.fact(name, normalized), position
                )
            return written

        self._photos_begin()
        try:
            async with row_savepoint(self.session):
                style_id = await write_style()
                if style_row is not None and not style_row.skip:
                    await self._write_row(style_row, "imported", style_id)
        except (RowDbError, RowRefused, InputError, RowCountError) as exc:
            self._photos_end(committed=False)
            item = self._item(exc)
            for p in unit.rows:
                if not p.skip:
                    await self._fail(p, p.errors or [item])
            return
        self._photos_end(committed=True)
        assert style_id is not None  # noqa: S101

        # pass 2: the children and their cells (a retry's imported members stay as they are)
        # the family's style row's exemption (a child lead names its own parent), else the one
        # the saved standalone carried
        exemption = style.identifier_exemption if style.parent_sku is None else None
        if exemption is None and carried_exemption:
            exemption = True
        for p in children:
            if p.skip:
                continue
            if p.errors:
                await self._fail(p, p.errors)
                continue
            await self._child(p, style_id, style, theme, colourway_ids, exemption)
        for p in [*orphans, *([rejected_style] if rejected_style is not None else [])]:
            if not p.skip:
                await self._fail(p, p.errors)
        await self._fill_gaps(style_id, theme)

    async def _to_style(self, row: Product) -> bool:
        """The saved standalone `row` is about to take the family's theme: refuse what a style
        may not own (PRV03 otherwise), void its listings' content and clear its exemption;
        True when that exemption moves to the new variants."""
        held = conversion.blocker(row)
        if held is not None:
            raise RowRefused(row_error(ErrorCode.VARIATION_INVALID, _HELD[held]))
        uow = repositories_on(self.session, self.run.tenant)
        try:
            found = await conversion.listings(uow, row)
        except ConflictError as exc:
            message = (
                "a listing of the product is being written; retry when it finishes"
                if exc.code == ErrorCode.LISTING_BUSY
                else "the product's listing was sent to a marketplace; it cannot gain variants"
            )
            raise RowRefused(row_error(ErrorCode.VARIATION_INVALID, message)) from exc
        exempt = await conversion.drop_identity(uow, row)
        await conversion.supersede(uow, found, UserActor(self.run.imp.created_by))
        return exempt

    async def _fail_all(self, unit: Unit, reason: str) -> None:
        """The whole family fails: each written row with its own errors, else `reason`."""
        for p in unit.rows:
            if not p.skip:
                await self._fail(p, p.errors or [row_error(ErrorCode.VARIATION_INVALID, reason)])

    def _item(self, exc: Exception) -> ErrorItem:
        if isinstance(exc, RowRefused):
            return exc.item
        if isinstance(exc, RowDbError):
            return row_db_item(exc.sqlstate, exc.constraint)
        if isinstance(exc, InputError):
            return row_error(
                exc.code, f"{column_for_field(exc.field)} was refused by the dictionary"
            )
        return row_error(ErrorCode.VALUE_NOT_ALLOWED, "the row could not be written")

    async def _style_money(self, style_id: uuid.UUID, live: list[Prepared]) -> None:
        """CP14 for a style row: each stored child that inherits one money side from the style
        (with this file's values for a child it re-sends) must still hold price <= MRP."""
        style_money = await self.products.money_of(style_id)
        sent = {p.row.sku: p.row for p in live if p.row is not None}
        for sku, price, mrp in await self.products.child_money(style_id):
            row = sent.get(sku)
            if row is not None:
                price = row.selling_price if row.selling_price is not None else price
                mrp = row.mrp if row.mrp is not None else mrp
            side = inherited_money_breach((price, mrp), style_money)
            if side is not None:
                message = (
                    "mrp is below the selling_price of a child that inherits it"
                    if side == "mrp"
                    else "selling_price is above the mrp of a child that inherits it"
                )
                raise RowRefused(row_error(ErrorCode.PRICE_ABOVE_MRP, message))

    async def _child_money(self, child_id: uuid.UUID, style_id: uuid.UUID) -> None:
        """CP14 for a child row: its own or inherited price is at most its own or inherited
        MRP (the row CHECK compares one row only)."""
        child = await self.products.money_of(child_id)
        side = inherited_money_breach(child, await self.products.money_of(style_id))
        if side is not None:
            message = (
                "selling_price is above the mrp it inherits from its style"
                if side == "mrp"
                else "selling_price inherited from its style is above mrp"
            )
            raise RowRefused(row_error(ErrorCode.PRICE_ABOVE_MRP, message))

    def _agree(self, style: ProductImportRow, live: list[Prepared]) -> None:
        """Title, brand and classification must agree across the family (DATABASE.md:971)."""
        for p in live:
            row = p.row
            assert row is not None  # noqa: S101
            for column in (
                "title",
                "category",
                "brand_name",
                "sub_category",
                "product_type",
                "gender",
            ):
                mine, theirs = getattr(row, column), getattr(style, column)
                # a child's value equal to the style's is dropped; a different one is an error
                if mine is not None and mine != theirs:
                    shown = "product_name" if column == "title" else column
                    p.errors = [
                        row_error(
                            ErrorCode.CROSS_FIELD_MISMATCH,
                            f"{shown} differs from the rest of its parent_style_id family",
                        )
                    ]
                    break

    def _axes(self, live: list[Prepared]) -> set[str]:
        """The family's axes (size, colour); a child without one of them, or one whose axes repeat
        another child's after case-folding (`M/Navy` vs `m/navy`), is `VARIATION_INVALID`."""
        axes: set[str] = set()
        for p in live:
            row = p.row
            assert row is not None  # noqa: S101
            if row.size_key is not None:
                axes.add("size")
            if row.colour_key is not None:
                axes.add("color")
        seen: set[tuple[str | None, str | None]] = set()
        for p in live:
            row = p.row
            assert row is not None  # noqa: S101
            mine = {
                a for a, v in (("size", row.size_key), ("color", row.colour_key)) if v is not None
            }
            if mine != axes:
                p.errors = [
                    row_error(
                        ErrorCode.VARIATION_INVALID,
                        "every child of a family needs the same size_name/color_name columns",
                    )
                ]
                continue
            variant = (row.size_key, row.colour_key)
            if variant in seen:
                p.errors = [
                    row_error(
                        ErrorCode.VARIATION_INVALID,
                        "size_name and color_name repeat another child of the family",
                    )
                ]
                continue
            seen.add(variant)
        return axes

    async def _child(
        self,
        p: Prepared,
        style_id: uuid.UUID,
        style: ProductImportRow,
        theme: str,
        colourway_ids: dict[str, uuid.UUID],
        exemption: bool | None,
    ) -> None:
        row = p.row
        assert row is not None  # noqa: S101
        variant: dict[str, str] = {}
        if row.size_key is not None and theme in ("size", "size_color"):
            variant["size"] = row.size_key
        if row.colour_key is not None and theme in ("color", "size_color"):
            variant["color"] = row.colour_key

        async def write() -> uuid.UUID:
            upsert = ProductUpsert(
                sku=row.sku,
                title=row.title,
                category=style.category,
                stamp=self.run.facts.provenance(),
                variant_attributes=variant,
                source_image_urls=row.image_urls,
            )
            done = await self._upsert_product(upsert, parent_product_id=style_id)
            if "size" in variant:
                await self.facts.set_attribute(
                    done.id, "size", self.run.facts.fact(row.size_name, row.size_key)
                )
            await self._row_facts(done.id, row, level="variant", inherited_exemption=exemption)
            await self._child_money(done.id, style_id)
            colourway = colourway_ids.get(variant["color"]) if "color" in variant else None
            await self.cells.upsert(style_id, colourway, variant.get("size"), done.id)
            await self.cells.check_now()
            # G2: a variant's photos belong to its style, and to its colour when split by colour
            await self._plan_photos(p, row, style_id, colourway)
            return done.id

        await self._guarded(p, write)

    async def _fill_gaps(self, style_id: uuid.UUID, theme: str) -> None:
        """One derived gap per missing colour x size of the **stored** family: its whole
        `size_run` and every live colourway, so a family that grows in a later file stays
        complete (AC 17). A one-axis theme has no gaps: each stored size or colour came from a
        child that holds its available cell."""
        if theme != "size_color":
            return
        async with row_savepoint(self.session):
            sizes = await self.products.size_run_of(style_id)
            for colourway in await self.colourways.live_ids(style_id):
                for size in sizes:
                    await self.cells.fill_gap(style_id, colourway, size, self.run.evidence)


# ---- helpers ----


def _lead(style_row: Prepared | None, children: list[Prepared], imported: bool) -> Prepared | None:
    """The row the family is checked against: its valid style row, else its first valid child.
    In a rows retry of a partly imported family it is an imported member (the style row if it
    was imported, else the first imported child), so a failed member never re-defines the
    family it failed against."""
    if imported:
        if style_row is not None and style_row.skip:
            return style_row
        first = next((p for p in children if p.skip and not p.errors), None)
        if first is not None:
            return first
    return style_row or next((p for p in children if not p.errors), None)


def unambiguous_pin(address: str | None) -> str | None:
    """The PIN of a one-cell address only when exactly one 6-digit PIN appears and it trails."""
    if address is None:
        return None
    if len(_PIN.findall(address)) != 1:
        return None
    match = _TRAILING_PIN.search(address)
    return match.group(1) if match else None


def same_contact(
    email_a: str | None, phone_a: str | None, email_b: str | None, phone_b: str | None
) -> bool:
    """Equal when every contact the row gives matches the stored one (case-folded email, phone
    digits only)."""
    if email_b is not None and (email_a or "").lower() != email_b.lower():
        return False
    return phone_b is None or _DIGITS.sub("", phone_a or "") == _DIGITS.sub("", phone_b)
