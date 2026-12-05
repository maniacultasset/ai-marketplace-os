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

`snapshot_scan_inputs(uow, snapshot_id)` (v2-3 T17a; AC2, AC3) adds what a scan sends with that
listing: the current check definitions of its marketplace and category, and the deterministic
findings (`findings.snapshot_findings`) from the row's statuses and issues, the rules view of its
stored content (the category's rules run on a placeholder listing that is never stored; None when
the content is not complete enough or the rules cannot run, so those checks are `no_data`, D13)
and the product type schema check of its raw attributes (None when no PTD is stored).

The draft half (`draft_scan_inputs`) waits for the 3.1.0 contract mapper
`health_listing_from_canonical`, which is not in the contracts package yet.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.errors import ErrorReport
from mkos_schemas.health import HealthListing, HealthListingRef
from mkos_schemas.listing import CanonicalListing, ListingContent, ListingKeywords

from app.adapters.registry import snapshot_index, snapshot_price, snapshot_schema_items
from app.adapters.snapshots import SnapshotRow
from app.core.logging import get_logger
from app.repositories.evaluation_defs import CurrentDefinitions
from app.services.listing_health.builder import build_health_listing
from app.services.listing_health.findings import FindingSet, SnapshotSignals, snapshot_findings
from app.services.product_type_schema import current_schemas
from app.services.rules_engine.evaluators import evaluate
from app.services.rules_loader import LoadedRules, RuleLoadError, load_rules

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = ["ScanInputs", "health_inputs", "rules_view", "snapshot_scan_inputs"]

log = get_logger(__name__)

# the placeholder product of the rules view: never stored, never sent
VIEW_PRODUCT_ID: Final = uuid.UUID(int=0)


@dataclass(frozen=True, slots=True)
class ScanInputs:
    """One scan target, ready to send: the engine input and its ref, the category, the current
    definitions (None when none are loaded for the pair) and the deterministic findings."""

    listing: HealthListing
    ref: HealthListingRef
    category: str | None
    defs: CurrentDefinitions | None
    finding_set: FindingSet


async def health_inputs(
    uow: TenantUnitOfWork, snapshot_id: uuid.UUID
) -> tuple[HealthListing, HealthListingRef] | None:
    """The builder's output for `snapshot_id`, or None when this tenant has no such row."""
    row = await uow.listing_snapshots.get(snapshot_id)
    if row is None:
        return None
    listing, ref, _, _ = await _built(uow, row)
    return listing, ref


async def _built(
    uow: TenantUnitOfWork, row: Any
) -> tuple[HealthListing, HealthListingRef, str | None, Mapping[str, tuple[str, ...]]]:
    category: str | None = None
    if row.listing_id is not None:
        kuinn = await uow.listings.get(row.listing_id)
        category = kuinn.category if kuinn is not None else None
    elif row.product_type:
        options = await uow.templates.categories_for_product_type(row.marketplace, row.product_type)
        category = options[0] if len(options) == 1 else None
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
    health, ref = build_health_listing(snapshot, attribute_index=index, category=category)
    return health, ref, category, index


def rules_view(
    listing: HealthListing, *, marketplace: str, category: str, rules: LoadedRules
) -> ErrorReport | None:
    """The category's rules over a stored listing's content, or None when the content lacks a
    title, a bullet or a description, or the engine refuses (fail closed to `no_data`, D13)."""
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
        return evaluate(view, rules.ruleset, template=rules.template)
    except Exception as exc:  # D13: any construction or engine error -> no_data, logged
        log.info("health_scan.rules_view_failed", error=type(exc).__name__)
        return None


def _attribute_value(value: Any) -> bool:
    if isinstance(value, bool | int | float | str):
        return True
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


async def snapshot_scan_inputs(uow: TenantUnitOfWork, snapshot_id: uuid.UUID) -> ScanInputs | None:
    """Everything a scan of `snapshot_id` sends (module docstring), or None when this tenant has
    no such row. With no category or no loaded definitions, `defs` is None and no finding is
    computed (the scan fails `CATEGORY_NOT_MAPPED`)."""
    row = await uow.listing_snapshots.get(snapshot_id)
    if row is None:
        return None
    listing, ref, category, index = await _built(uow, row)
    defs = (
        None if category is None else await uow.evaluation_defs.current(row.marketplace, category)
    )
    if category is None or defs is None:
        return ScanInputs(listing, ref, category, None, FindingSet(findings=()))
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
        else rules_view(listing, marketplace=row.marketplace, category=category, rules=loaded)
    )
    schema, _ = await current_schemas(
        uow, marketplace=row.marketplace, product_type=row.product_type, with_parent=False
    )
    items = (
        None
        if schema is None
        else snapshot_schema_items(row.marketplace, dict(row.attributes or {}), schema, index)
    )
    signals = SnapshotSignals(
        statuses=tuple(str(s) for s in (row.statuses or ())),
        suppressed=bool(row.suppressed),
        issue_severities=tuple(
            str(i.get("severity"))
            for i in (row.issues or [])
            if isinstance(i, Mapping) and i.get("severity") is not None
        ),
        fetched_at=row.fetched_at,
    )
    found = snapshot_findings(
        signals,
        rules_view=view,
        schema_items=items,
        imported=row.listing_id is None,
        defs={c.check_id for c in defs.checks},
    )
    return ScanInputs(listing, ref, category, defs, found)
