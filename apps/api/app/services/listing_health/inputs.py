"""The listing-health builder's inputs (v2-1 T30; AC11, AC12; B2).

`health_inputs(uow, snapshot_id)` loads one stored snapshot (tenant-scoped: another tenant's id
reads as None), resolves its category, template, attribute index and price, and builds the
`HealthListing` and its ref (`builder.build_health_listing`).

- Category: a Kuinn row (`listing_id` set) uses its listing's own category; an imported row uses
  the one category whose current template files the row's product type, and None when there are
  none or several (never a guess).
- Template: the category's current template, or None; `registry.snapshot_index` maps raw
  attributes to Kuinn paths through it (B2: at build time, so the stored digest never depends on
  a template).
- Price: `registry.snapshot_price` of the stored offers (the marketplace normaliser's pick).
- Category pack version (W3C-14): the shipped pack version of the category at build time
  (`category_pack_index.pack_version`); None while the category has no released pack (every
  category today), so the listing and its scan digest are unchanged.

`snapshot_scan_inputs(uow, snapshot_id)` (v2-3 T17a; AC2, AC3) adds what a scan sends with that
listing: the current check definitions of its marketplace and category, and the deterministic
findings (`findings.snapshot_findings`) from the row's statuses and issues, the rules view of its
stored content (the category's rules run on a placeholder listing that is never stored; None when
the content is not complete enough or the rules cannot run, so those checks are `no_data`, D13)
and the product type schema check of its raw attributes (None when no PTD is stored). The rules view
reads the whole live listing; the engine is sent it without the details its facts cannot answer for
(`for_engine`). A family's
main listing shows no colour or size of its own, each variant is its own row on the marketplace,
so its rules view also reads the variants Kuinn holds (`_family_of_row`, by the row's own SKU): a
key every variant holds is not missing there. A variant's own row is never helped (a colour its
live listing does not show stays a finding), nor is a single product, an imported row or a row
whose SKU is no item of its listing. This moves the scan's digest only on a main listing whose
answer changes: a stored scan that called its colour missing keeps its report, is not reused, and
a fix on it asks for a new scan, and that new scan is a paid one. Nothing is scanned again on its
own (the monitor picks a row by its events, never by its digest). Week 1
item 6: the marketplace's capability matrix (`marketplace_capabilities`, a missing cell
unsupported) turns each check it cannot measure into `no_data` with that reason.

`draft_scan_inputs(uow, listing_id, version_id)` (v2-3 T17a draft half; AC2, AC3) does the same
for one stored Kuinn version: the content through `adapter_input.canonical_listing` (so a stored
legacy shape reads as a preview reads it) and `builder.build_draft_health_listing`, the listing's
category and its current definitions, the rules report as a seller check runs it
(`listings.rules_check`: the seller's facts over the content, the product's photo rejections; None
when the rules cannot load) and the marketplace check exactly as V1 runs it before approval
(`adapter_check.check_source`, with the stored PTD when there is one and without it otherwise,
also when the version pinned no template, so a draft V1 blocks on a missing barcode fails A08 and
C05 here too; None when there is no product family or the check cannot run). A version whose content is not a
listing raises `UnreadableDraftError`.

`unsaved_draft_inputs(uow, listing, version)` (M5-01, the creation gate) is the same for a version
that is not stored yet; `draft_scan_inputs` is it over the stored row, so a creation scan and a
later scan of the saved draft send the same request (the same `input_digest`). `family` is the
product's facts as the save will leave them, when a photo read found facts only the save writes.

`evaluate_request(inputs, ...)` is the one request a scan sends for its inputs, and
`stored_scan_inputs(uow, scan)` builds the inputs of a stored scan's target again, as they are now:
`store.input_digest` of that request equals the scan's `input_digest` while nothing the scan read
has changed (the health fix asks this before it spends anything). What a scan's live read no longer
found is in no row, so it is read back from the scan's own stored C01 evidence.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.errors import ErrorReport
from mkos_schemas.health import EvaluateRequest, HealthListing, HealthListingRef
from mkos_schemas.listing import CanonicalListing, ListingContent, ListingKeywords

from app.adapters.base import composition_text
from app.adapters.capabilities import CapabilitySource, read_capabilities, unsupported_checks
from app.adapters.registry import (
    snapshot_index,
    snapshot_price,
    snapshot_schema_items,
    snapshot_value_index,
)
from app.adapters.snapshots import SnapshotRow
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.core.resolved_facts import for_rules
from app.repositories.capabilities import CapabilityRepository
from app.repositories.evaluation_defs import CurrentDefinitions
from app.repositories.listings import PreviewSource, SourceVersion
from app.services import category_pack_index as packs
from app.services.adapter_check import check_source
from app.services.adapter_input import FamilyFacts, canonical_listing
from app.services.listing_health import report_fields as rf
from app.services.listing_health.builder import build_draft_health_listing, build_health_listing
from app.services.listing_health.findings import (
    STATUS_CHECK,
    FindingSet,
    Missing,
    SnapshotSignals,
    draft_findings,
    missing_in,
    normalised_issues,
    snapshot_findings,
)
from app.services.listing_health.seller_truth import load_seller_truth, with_seller_truth
from app.services.listing_health.trust import STALE_AFTER
from app.services.listings import rules_check
from app.services.product_type_schema import current_schemas
from app.services.rules_engine.evaluators import evaluate
from app.services.rules_loader import LoadedRules, RuleLoadError, load_rules

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "ScanInputs",
    "UnreadableDraftError",
    "draft_market_report",
    "draft_scan_inputs",
    "evaluate_request",
    "for_engine",
    "health_inputs",
    "rules_view",
    "snapshot_category",
    "snapshot_scan_inputs",
    "stored_scan_inputs",
    "unsaved_draft_inputs",
]

log = get_logger(__name__)

# the placeholder product of the rules view: never stored, never sent
VIEW_PRODUCT_ID: Final = uuid.UUID(int=0)
# `listing_items.item_role` of a family's main listing
PARENT_ROLE: Final = "parent"


# Live details that come from the seller's record and not from the copy. `seller_truth` sends the engine
# no party, package or style number, so it would call each one wrong ("your product details do not say
# so"), and a draft never carries them either.
FACTS_NOT_SENT: Final = frozenset(
    {"manufacturer", "package_dimensions", "package_weight", "style_number"}
)
COMPOSITION: Final = "fiber_composition"


class UnreadableDraftError(Exception):
    """The stored version's content is not a canonical listing: nothing can be sent."""


@dataclass(frozen=True, slots=True)
class ScanInputs:
    """One scan target, ready to send: the engine input and its ref, the category, the current
    definitions (None when none are loaded for the pair) and the deterministic findings."""

    listing: HealthListing
    ref: HealthListingRef
    category: str | None
    defs: CurrentDefinitions | None
    finding_set: FindingSet


def _own_composition(listing: HealthListing) -> bool:
    """The live fibre text is the one Kuinn writes from the seller's list of fibres."""
    parts, live = (listing.facts or {}).get(COMPOSITION), listing.attributes.get(COMPOSITION)
    if not isinstance(parts, list) or not isinstance(live, str):
        return False
    try:
        text = composition_text(None, parts)
    except ValueError:
        return False
    return text is not None and text.casefold() == " ".join(live.split()).casefold()


def for_engine(listing: HealthListing) -> HealthListing:
    """A live listing without the details the engine has no fact to compare with (`FACTS_NOT_SENT`),
    and without a fibre text that only words the seller's own list."""
    gone = FACTS_NOT_SENT | ({COMPOSITION} if _own_composition(listing) else frozenset())
    kept = {key: value for key, value in listing.attributes.items() if key not in gone}
    return listing.model_copy(update={"attributes": kept})


async def health_inputs(
    uow: TenantUnitOfWork, snapshot_id: uuid.UUID
) -> tuple[HealthListing, HealthListingRef] | None:
    """The builder's output for `snapshot_id`, or None when this tenant has no such row."""
    row = await uow.listing_snapshots.get(snapshot_id)
    if row is None:
        return None
    listing, ref, _, _ = await _built(uow, row)
    return for_engine(listing), ref


async def snapshot_category(uow: TenantUnitOfWork, row: Any) -> str | None:
    """The category of a stored snapshot (module docstring): its Kuinn listing's own, else the
    one category whose current template maps the read's product type (none or several: None).
    Bring into Kuinn (v2-5 W2-B) takes the same rule."""
    if row.listing_id is not None:
        kuinn = await uow.listings.get(row.listing_id)
        return kuinn.category if kuinn is not None else None
    if row.product_type:
        options = await uow.templates.categories_for_product_type(row.marketplace, row.product_type)
        return options[0] if len(options) == 1 else None
    return None


async def _built(
    uow: TenantUnitOfWork, row: Any
) -> tuple[HealthListing, HealthListingRef, str | None, Mapping[str, tuple[str, ...]]]:
    # `snapshot_category`'s rule, with the Kuinn listing read once for its category and product
    kuinn = None if row.listing_id is None else await uow.listings.get(row.listing_id)
    if row.listing_id is None:
        category = await snapshot_category(uow, row)
    else:
        category = None if kuinn is None else kuinn.category
    current = await uow.templates.current(row.marketplace, category) if category else None
    index = snapshot_index(row.marketplace, current.template if current is not None else None)
    snapshot = SnapshotRow(
        id=row.id,
        listing_id=row.listing_id,
        marketplace=row.marketplace,
        product_type=row.product_type,
        content=dict(row.content or {}),
        attributes=dict(row.attributes or {}),
        price=snapshot_price(row.marketplace, row.offers),
        fetched_at=row.fetched_at,
    )
    health, ref = build_health_listing(
        snapshot,
        attribute_index=snapshot_value_index(row.marketplace, index),
        category=category,
        pack_version=packs.pack_version(category, datetime.now(UTC)),
    )
    truth = await load_seller_truth(uow, None if kuinn is None else kuinn.product_id)
    if truth.varies_by is not None and await _main_item(uow, row) is None:
        truth = replace(truth, varies_by=None)  # one variant's own row: its title names its value
    return with_seller_truth(health, truth), ref, category, index


async def _main_item(uow: TenantUnitOfWork, row: Any) -> Any | None:
    """The item of a row that is a family's main listing, found by the row's own seller SKU."""
    if row.listing_id is None:
        return None
    items = await uow.listing_items.for_listing(row.listing_id)
    own = next((i for i in items if i.seller_sku == row.seller_sku), None)
    return own if own is not None and own.item_role == PARENT_ROLE else None


async def _family_of_row(uow: TenantUnitOfWork, row: Any) -> Mapping[str, object] | None:
    """The product (`for_rules`, as a draft's check reads it) of a row that is a family's main
    listing; None for every other row (module docstring)."""
    own = await _main_item(uow, row)
    if own is None:
        return None
    facts = await uow.product_facts.resolve(own.product_id)
    return None if facts is None else for_rules(facts)


def rules_view(
    listing: HealthListing,
    *,
    marketplace: str,
    category: str,
    rules: LoadedRules,
    family: Mapping[str, object] | None = None,
) -> ErrorReport | None:
    """The category's rules over a stored listing's content, or None when the content lacks a
    title, a bullet or a description, or the engine refuses (fail closed to `no_data`, D13).
    `family`: the product of a family's main listing (`_family_of_row`). Only its variants are
    read; the facts beside them are the live listing's own attributes, so a claim is judged on
    what the listing shows, with a family or without one."""
    if listing.title is None or not listing.bullets or listing.description is None:
        return None
    attributes = {k: v for k, v in listing.attributes.items() if _attribute_value(v)}
    try:
        view = CanonicalListing(
            product_id=VIEW_PRODUCT_ID,
            marketplace=marketplace,
            category=category,
            content=ListingContent(
                title=listing.title, bullets=listing.bullets, description=listing.description
            ),
            keywords=ListingKeywords(search_terms=list(listing.backend_terms or [])),
            attributes=attributes,
        )
        product: dict[str, object] | None = None
        if family is not None:
            product = {k: family.get(k) for k in ("level", "family")} | {"attributes": attributes}
        return evaluate(view, rules.ruleset, template=rules.template, product=product)
    except Exception as exc:  # D13: any construction or engine error -> no_data, logged
        log.info("health_scan.rules_view_failed", error=type(exc).__name__)
        return None


def _attribute_value(value: Any) -> bool:
    if isinstance(value, bool | int | float | str):
        return True
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _capability_source(uow: TenantUnitOfWork) -> CapabilitySource:
    """The platform capability matrix, read on the scan's own session (SELECT only)."""
    return CapabilityRepository(uow.session)


async def snapshot_scan_inputs(
    uow: TenantUnitOfWork, snapshot_id: uuid.UUID, *, missing: Missing | None = None
) -> ScanInputs | None:
    """Everything a scan of `snapshot_id` sends (module docstring), or None when this tenant has
    no such row. `missing`: what the scan's live read no longer found (C01 says it). A size is
    named on the row's own status only, so past the 24-hour rule, when the engine leaves that
    status and its evidence out, it is not named: the scan could not be built again. With no
    category or no loaded definitions, `defs` is None and no finding is computed (the scan fails
    `CATEGORY_NOT_MAPPED`)."""
    row = await uow.listing_snapshots.get(snapshot_id)
    if row is None:
        return None
    listing, ref, category, index = await _built(uow, row)
    defs = (
        None if category is None else await uow.evaluation_defs.current(row.marketplace, category)
    )
    if category is None or defs is None:
        return ScanInputs(for_engine(listing), ref, category, None, FindingSet(findings=()))
    try:
        loaded: LoadedRules | None = await load_rules(
            uow,
            tenant_id=uow.listing_snapshots.tenant_id,
            marketplace=row.marketplace,
            category=category,
        )
    except RuleLoadError:
        log.info("health_scan.rules_unloaded", snapshot_id=str(row.id))
        loaded = None
    view = (
        None
        if loaded is None
        else rules_view(
            listing,
            marketplace=row.marketplace,
            category=category,
            rules=loaded,
            family=await _family_of_row(uow, row),
        )
    )
    schema, _ = await current_schemas(
        uow, marketplace=row.marketplace, product_type=row.product_type, with_parent=False
    )
    items = (
        None
        if schema is None
        else snapshot_schema_items(row.marketplace, dict(row.attributes or {}), schema, index)
    )
    if (
        missing is not None
        and missing.seller_sku is not None
        and missing.at - row.fetched_at > STALE_AFTER
    ):
        missing = None
    signals = SnapshotSignals(
        statuses=tuple(str(s) for s in (row.statuses or ())),
        suppressed=bool(row.suppressed),
        issue_severities=tuple(
            str(i.get("severity"))
            for i in (row.issues or [])
            if isinstance(i, Mapping) and i.get("severity") is not None
        ),
        fetched_at=row.fetched_at,
        # Week 1 item 6 (DOC:120): C02 reads the normalised errors when the row has them
        normalised=normalised_issues(getattr(row, "normalised_errors", None)),
        missing=missing,
    )
    check_ids = {c.check_id for c in defs.checks}
    # Week 1 item 6 (DOC:335): a capability the marketplace lacks makes its checks no_data
    matrix = await read_capabilities(_capability_source(uow), row.marketplace)
    if not matrix.rows:  # fail closed, but say why every gated check is no_data
        log.warning("health_scan.capabilities_empty", marketplace=str(row.marketplace))
    found = snapshot_findings(
        signals,
        rules_view=view,
        schema_items=items,
        imported=row.listing_id is None,
        defs=check_ids,
        unsupported=unsupported_checks(matrix, check_ids),
    )
    return ScanInputs(for_engine(listing), ref, category, defs, found)


async def draft_scan_inputs(
    uow: TenantUnitOfWork, listing_id: uuid.UUID, version_id: uuid.UUID
) -> ScanInputs | None:
    """Everything a scan of one stored Kuinn version sends (module docstring), or None when this
    tenant has no such listing, version (of that listing) or product. With no loaded definitions,
    `defs` is None and no finding is computed (the scan fails `CATEGORY_NOT_MAPPED`)."""
    listing = await uow.listings.get(listing_id)
    row = None if listing is None else await uow.listing_versions.get(listing_id, version_id)
    if listing is None or row is None:
        return None
    version = SourceVersion(
        row.id, row.version, dict(row.content_json or {}), row.category_template_id
    )
    return await unsaved_draft_inputs(uow, listing, version)


async def unsaved_draft_inputs(
    uow: TenantUnitOfWork,
    listing: Any,
    version: SourceVersion,
    *,
    family: FamilyFacts | None = None,
) -> ScanInputs | None:
    """What a scan of `version` of `listing` sends, whether or not the version is stored (module
    docstring), or None when its product is gone. `family` None: the facts as stored."""
    source = await uow.listings.preview_source(listing.id, version=version)
    if source is None:
        return None
    try:
        canonical = canonical_listing(source)
    except ValueError as exc:  # a pydantic ValidationError is a ValueError
        log.info(
            "health_scan.draft_unreadable",
            listing_id=str(listing.id),
            listing_version_id=str(version.id),
            error=type(exc).__name__,
        )
        raise UnreadableDraftError(str(version.id)) from None
    health, ref = build_draft_health_listing(
        canonical,
        listing_id=listing.id,
        listing_version_id=version.id,
        category=listing.category,
        pack_version=packs.pack_version(listing.category, datetime.now(UTC)),
    )
    facts = None if family is None else family[0]
    health = with_seller_truth(
        health, await load_seller_truth(uow, listing.product_id, facts=facts)
    )
    defs = await uow.evaluation_defs.current(listing.marketplace, listing.category)
    if defs is None:
        return ScanInputs(health, ref, listing.category, None, FindingSet(findings=()))
    report: ErrorReport | None
    try:
        check = (
            await rules_check(uow, listing, canonical)
            if family is None
            else await rules_check(uow, listing, canonical, family=family)
        )
        report = check.report
    except (RuleLoadError, NotFoundError) as exc:
        log.info("health_scan.rules_unloaded", listing_id=str(listing.id), error=type(exc).__name__)
        report = None
    schema_report, schema_stored = await draft_market_report(uow, source, family=family)
    found = draft_findings(
        report,
        schema_report,
        defs={c.check_id for c in defs.checks},
        schema_stored=schema_stored,
    )
    return ScanInputs(health, ref, listing.category, defs, found)


def evaluate_request(
    inputs: ScanInputs, *, request_id: str, tenant_id: uuid.UUID, as_of: datetime
) -> EvaluateRequest:
    """The request a scan of `inputs` sends (`ValueError` when it has no definitions or the
    contract refuses it)."""
    if inputs.defs is None:
        raise ValueError("a scan needs its definitions")
    return EvaluateRequest(
        request_id=request_id,
        tenant_id=tenant_id,
        as_of=as_of,
        listing=inputs.listing,
        ref=inputs.ref,
        checks_version=inputs.defs.checks_version,
        dimensions=list(inputs.defs.dimensions),
        checks=list(inputs.defs.checks),
        deterministic_findings=list(inputs.finding_set.findings),
    )


async def stored_scan_inputs(uow: TenantUnitOfWork, scan: Any) -> ScanInputs | None:
    """What a scan of `scan`'s own target would send now: the snapshot its row names (the one it
    scored, after any fresh read) or its draft version. None when the target is gone; raises as
    `draft_scan_inputs` does."""
    if scan.snapshot_id is not None:
        missing = missing_in(rf.stored_evidence(scan.report, STATUS_CHECK))
        return await snapshot_scan_inputs(uow, scan.snapshot_id, missing=missing)
    if scan.listing_id is None or scan.listing_version_id is None:
        return None
    return await draft_scan_inputs(uow, scan.listing_id, scan.listing_version_id)


async def draft_market_report(
    uow: TenantUnitOfWork, source: PreviewSource, *, family: FamilyFacts | None = None
) -> tuple[ErrorReport | None, bool]:
    """The marketplace check of a version exactly as V1's `adapter_check` runs it (the pinned
    template's stored PTD when there is one, else none) and whether a PTD was stored. The report
    is None when the product has no family or the check itself failed (its `INTERNAL_ERROR`
    report is never a C05 fail). No PTD, or no pinned template, does not skip the check: its
    mapping rules (barcode, price, required attributes) are what V1 blocks a draft on, and
    `draft_findings` counts only their blocking items then. The draft scan and the fix re-score
    both use it, so a fix's before and after read the same check. `family`: the product's facts
    when the caller holds newer ones than the stored (the creation gate), else read here."""
    schema = parent_schema = None
    if source.template is not None:
        schema, parent_schema = await current_schemas(
            uow,
            marketplace=source.marketplace,
            product_type=source.template.product_type,
            with_parent=source.product.variation_theme is not None,
        )
    stored = schema is not None
    if family is None:
        family = await uow.product_facts.resolve_family(source.product.id)
    if family is None:
        return None, stored
    report = check_source(source, family, schema, parent_schema)
    if report is None or report.error_code is ErrorCode.INTERNAL_ERROR:
        log.info(
            "health_scan.schema_check_failed",
            listing_id=str(source.listing_id),
            ran=report is not None,
        )
        return None, stored
    return report, stored
