"""The marketplace check before approval (SI9 B4; CP-D2, CP-D5).

The same pure previewer the preview route uses (`registry.previewer`, the stored Product Type
Definition included when one is current) runs on a version's content and gives its items. It
sends nothing (invariant 1) and the Rules Engine stays the arbiter of the Rules verdict
(invariant 2): these items are synced as issues under source `schema` (full scope, D6), never
under `<marketplace>_adapter`, whose rows belong to real marketplace answers.

- `check_source(source, facts, schema, parent_schema)` is pure: None for a marketplace with no
  previewer; otherwise a
  report whose items are re-stamped `source = schema`, capped at `MAX_ERROR_ITEMS`, `failed`
  when any item is an ERROR. Item 15: the marketplace's readiness warnings
  (`registry.readiness_warnings`, Amazon's missing package) follow the preview's items; a warning
  on a field the preview already reported (a stored definition that requires the package: an
  ERROR while enforced) is left out, so it is reported once. A bug in the check fails closed (CP-D5): one `INTERNAL_ERROR` item
  on `listing`, logged as `adapter_check.failed` with ids only. A version written for another
  category, where either one is the general family (`other_clothing`), is one `CATEGORY_MISMATCH`
  item on `listing` and nothing else (`written_for_another`): it pins the old category's template,
  so the previewer would judge it by fields its own category does not have, and pass it. Between
  two other categories the publish alone refuses it (`publish._require_version_category`).
- `adapter_check(uow, listing_id, version=...)` reads the source, the family's resolved facts
  (SI2 `resolve_family`) and both current definitions (LISTING, and PRODUCT_ONLY for a parent),
  then checks, so the check sees the payload the preview shows. None when there is no listing or
  no version. A product that no longer resolves fails closed. A database error is raised, never
  turned into a report (the transaction is gone); any other failure of the reads or the check
  fails closed as above.
- `without_repeats(adapter, rules)`: the items to show beside the Rules Engine's report. Both read
  the one keyword value that is sent, so a value over both limits is the Rules Engine's item only.
- `keyword_space(uow, listing_id)` (v2-6): how many bytes of the backend keyword value the current
  version uses and the most the marketplace takes, `(used, limit)`, from the same input this check
  builds and the same definition and count it refuses on (`registry.keyword_space`). None when the
  marketplace or its stored definition has no limit, when there is no version, or when the input
  cannot be built (`adapter_check.space_failed`): a screen then shows no count.
"""

from __future__ import annotations

import uuid
from typing import Any, Final, overload

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import MAX_ERROR_ITEMS, ErrorItem, ErrorReport
from sqlalchemy.exc import DBAPIError

from app.adapters.base import AdapterListing, ProductTypeSchema
from app.adapters.registry import keyword_space as space_reader
from app.adapters.registry import previewer, readiness_warnings
from app.core.category_registry import is_general
from app.core.config import get_settings
from app.core.flags import MarketplaceNotEnabled
from app.core.logging import get_logger
from app.repositories.listings import PreviewSource, SourceVersion
from app.services.adapter_input import (
    FamilyFacts,
    build_adapter_listing,
    canonical_listing,
    colour_image_ids,
)
from app.services.product_type_schema import current_schemas
from app.services.rules_engine.text import KEYWORD_FIELDS

log = get_logger(__name__)

CHECK_FAILED_MESSAGE: Final = "The marketplace check could not run."
WRITTEN_FOR_ANOTHER: Final = (
    "The category changed after this version was written. Regenerate the listing."
)


def adapter_listing_for(
    source: PreviewSource,
    facts: FamilyFacts,
    schema: ProductTypeSchema | None,
    parent_schema: ProductTypeSchema | None,
    *,
    idempotency_key: str,
) -> AdapterListing:
    """The adapter input of a preview or a check: images as opaque `image:<id>` references."""
    body = canonical_listing(source)
    ids = {image.image_id for image in body.images} | colour_image_ids(source)
    return build_adapter_listing(
        source,
        facts=facts,
        image_refs={image_id: f"image:{image_id}" for image_id in ids},
        idempotency_key=idempotency_key,
        product_type_schema=schema,
        parent_type_schema=parent_schema,
        allow_http_images=get_settings().app_env == "local",
    )


def _one_error(listing_id: uuid.UUID, code: ErrorCode, message: str) -> ErrorReport:
    item = ErrorItem(
        field="listing",
        error_code=code,
        message=message,
        source=ErrorSource.SCHEMA,
        retryable=False,
    )
    return ErrorReport(status="failed", error_code=code, errors=[item], listing_id=listing_id)


def _failed(listing_id: uuid.UUID) -> ErrorReport:
    return _one_error(listing_id, ErrorCode.INTERNAL_ERROR, CHECK_FAILED_MESSAGE)


def written_for_another(source: PreviewSource) -> bool:
    """The version pins another category's template than its listing's, and one of the two is the
    general family: it must be written again before anyone may approve it."""
    if source.template is None:
        return False
    pinned = source.template.template.category
    return pinned != source.category and (is_general(pinned) or is_general(source.category))


def _covers(field: str, fact: str) -> bool:
    """`field` is the fact path itself or a child's (`variants[<sku>].facts.<key>`)."""
    return field == fact or field.endswith(f".{fact}")


def check_source(
    source: PreviewSource,
    facts: FamilyFacts,
    schema: ProductTypeSchema | None,
    parent_schema: ProductTypeSchema | None = None,
) -> ErrorReport | None:
    try:
        preview = previewer(source.marketplace)
    except MarketplaceNotEnabled:  # a staged marketplace: no adapter, nothing to check
        return None
    if written_for_another(source):
        return _one_error(source.listing_id, ErrorCode.CATEGORY_MISMATCH, WRITTEN_FOR_ANOTHER)
    try:
        built = adapter_listing_for(
            source,
            facts,
            schema,
            parent_schema,
            idempotency_key=f"check:{source.listing_id}",
        )
        result = preview(built)
        warner = readiness_warnings(source.marketplace)
        warnings = [] if warner is None else warner(built)
    except Exception as exc:
        log.warning(
            "adapter_check.failed",
            listing_id=str(source.listing_id),
            error_class=type(exc).__name__,
        )
        return _failed(source.listing_id)
    reported = {e.field for e in result.report.errors}
    found = [
        *result.report.errors,
        *(w for w in warnings if not any(_covers(f, w.field) for f in reported)),
    ]
    items = [
        item.model_copy(update={"source": ErrorSource.SCHEMA}) for item in found[:MAX_ERROR_ITEMS]
    ]
    blocking = [item for item in items if item.severity is Severity.ERROR]
    return ErrorReport(
        status="failed" if blocking else "passed",
        error_code=blocking[0].error_code if blocking else None,
        errors=items,
        listing_id=source.listing_id,
    )


def _full_keywords(item: ErrorItem) -> bool:
    return item.error_code is ErrorCode.BYTE_BUDGET_EXCEEDED and item.field in KEYWORD_FIELDS


@overload
def without_repeats(adapter: ErrorReport, rules: ErrorReport | None) -> ErrorReport: ...
@overload
def without_repeats(adapter: None, rules: ErrorReport | None) -> None: ...
def without_repeats(adapter: ErrorReport | None, rules: ErrorReport | None) -> ErrorReport | None:
    """`adapter` less a full keyword value that `rules` already blocks on. For the issues a
    person sees and for the check that they are up to date, never for the status move, which
    reads both reports whole."""
    if adapter is None or rules is None or not any(map(_full_keywords, rules.blocking)):
        return adapter
    items = [item for item in adapter.errors if not _full_keywords(item)]
    return adapter.model_copy(update={"errors": items})


async def _definitions(
    uow: Any, source: PreviewSource
) -> tuple[ProductTypeSchema | None, ProductTypeSchema | None]:
    """The stored definitions the source's items are checked against (LISTING, PRODUCT_ONLY)."""
    if source.template is None:
        return None, None
    return await current_schemas(
        uow,
        marketplace=source.marketplace,
        product_type=source.template.product_type,
        with_parent=source.product.variation_theme is not None,
    )


async def adapter_check(
    uow: Any, listing_id: uuid.UUID, *, version: SourceVersion | None = None
) -> ErrorReport | None:
    source = await uow.listings.preview_source(listing_id, version=version)
    if source is None or source.version is None:
        return None
    try:
        family = await uow.product_facts.resolve_family(source.product.id)
        schema, parent_schema = await _definitions(uow, source)
    except DBAPIError:
        raise
    except Exception as exc:
        log.warning(
            "adapter_check.failed", listing_id=str(listing_id), error_class=type(exc).__name__
        )
        return _failed(listing_id)
    if family is None:
        log.warning("adapter_check.failed", listing_id=str(listing_id), error_class="NoProduct")
        return _failed(listing_id)
    return check_source(source, family, schema, parent_schema)


async def keyword_space(uow: Any, listing_id: uuid.UUID) -> tuple[int, int] | None:
    source = await uow.listings.preview_source(listing_id)
    if source is None or source.version is None:
        return None
    reader = space_reader(source.marketplace)
    if reader is None:
        return None
    try:
        family = await uow.product_facts.resolve_family(source.product.id)
        if family is None:
            return None
        schema, parent_schema = await _definitions(uow, source)
        return reader(
            adapter_listing_for(
                source,
                family,
                schema,
                parent_schema,
                idempotency_key=f"check:{source.listing_id}",
            )
        )
    except DBAPIError:
        raise
    except Exception as exc:
        log.warning(
            "adapter_check.space_failed",
            listing_id=str(listing_id),
            error_class=type(exc).__name__,
        )
        return None
