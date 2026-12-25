"""Step 2 of a fix's safety checks: marketplace validation (tech-lead doc v1.1 2.13; design 0046
section 6, `validate()`).

`marketplace_validate(tenant_id, listing, version, base)` gives the `marketplace` `FixCheck` of
an unsaved fix version:

1. the local marketplace check the generation persist already runs (`adapter_check`: the
   mapping and the stored product type definition, no network), on the fix version and on the
   version the fix is built on (`base`, given as an unsaved version with the same template, so
   only the content differs; None reads the listing's current version). Only a blocking item
   the fix adds fails the check: an item is the same when its field, code and message match. A
   blocking item already on the base (say, a missing barcode while the fix rewrites the bullets)
   is not the fix's doing, so it does not fail the round; the check is `not_validated` with each
   such item in its reasons (`PRE_EXISTING`), and the dry run is skipped (it would refuse the
   same item). Either check that could not run (None, or the check's own failure item) fails
   the check with `COULD_NOT_RUN` (fail closed, never matched away);
2. the marketplace's own dry run through the adapter contract's `validate(item, *,
   capabilities)` (lane `v2-w1-adapter`), when the adapter has one and the listing is on a
   seller account: its `check` is the result. Any error opening the adapter, reading the
   capability matrix or running the dry run fails the check (`validate()` itself never raises
   for a marketplace failure). A result marked `applied` (the marketplace answered as if it
   stored the item) opens the account breaker (CP-D24, as the preview does) and fails the check;
   one marked `could_not_run` (an outage, a throttle) fails it with `COULD_NOT_RUN`, which ends
   the fix's rounds (`could_not_run`) instead of paying for another proposal. On Amazon it obeys
   the three stops the check before approval obeys (`services.remote_preview.request_preview`):
   not asked while `AMAZON_VALIDATION_PREVIEW_ENABLED` is off, while publishing to the marketplace
   is paused (the client refuses the call), nor while the account breaker is open;
3. otherwise the version is `not_validated` ("not marketplace-validated"): the fix may go on,
   labelled so. Its reason is `NO_ACCOUNT` when the marketplace has a dry run and only the
   listing's seller account is missing (it is set at the first publish), `DRY_RUN_OFF`,
   `PUBLISH_PAUSED` or `DRY_RUN_STOPPED` for the three stops of step 2, else `NO_DRY_RUN`.

Sends nothing that stores a listing (invariant 1): the previewer is pure and `validate()` is a
dry run.
"""

from __future__ import annotations

import contextlib
import uuid
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.health import FixCheck

from app.adapters.base import MarketplaceAdapter
from app.core.config import get_settings
from app.core.flags import publish_enabled
from app.core.logging import get_logger
from app.repositories.listings import SourceVersion
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.adapter_check import CHECK_FAILED_MESSAGE, adapter_check, adapter_listing_for
from app.services.product_type_schema import current_schemas

log = get_logger(__name__)

__all__ = [
    "COULD_NOT_RUN",
    "DRY_RUN_OFF",
    "DRY_RUN_STOPPED",
    "NO_ACCOUNT",
    "NO_DRY_RUN",
    "PRE_EXISTING",
    "PUBLISH_PAUSED",
    "could_not_run",
    "has_dry_run",
    "marketplace_validate",
]

NO_DRY_RUN: Final = (
    "This marketplace has no validation dry run; the version is not marketplace-validated."
)
NO_ACCOUNT: Final = "This listing is not linked to a seller account yet."
DRY_RUN_OFF: Final = "The marketplace's own check is not switched on yet."
PUBLISH_PAUSED: Final = "Publishing to this marketplace is paused, so its own check is not asked."
DRY_RUN_STOPPED: Final = (
    "The marketplace's own check is paused for this seller account until our team has looked at it."
)
COULD_NOT_RUN: Final = "The marketplace check could not run."
PRE_EXISTING: Final = "Already on the listing, not changed by this fix"
MAX_REASONS: Final = 20
REASON_MAX: Final = 300


def has_dry_run() -> bool:
    """Whether the adapter contract has `validate()` (it lands with lane `v2-w1-adapter`)."""
    return callable(getattr(MarketplaceAdapter, "validate", None))


async def _not_asked(uow: TenantUnitOfWork, listing: Any) -> str:
    """Why the marketplace's dry run was not asked (module docstring, step 3)."""
    from app.adapters.capabilities import read_capabilities
    from app.repositories.capabilities import CapabilityRepository

    if not has_dry_run() or getattr(listing, "marketplace_account_id", None) is not None:
        return NO_DRY_RUN
    matrix = await read_capabilities(CapabilityRepository(uow.session), listing.marketplace)
    return NO_ACCOUNT if matrix.usable("validate_dry_run") else NO_DRY_RUN


async def _stopped(uow: TenantUnitOfWork, listing: Any) -> str | None:
    """Why the dry run must not be asked now, or None (module docstring, step 2)."""
    if listing.marketplace != "amazon":
        return None
    settings = get_settings()
    if not settings.amazon_validation_preview_enabled:
        return DRY_RUN_OFF
    if not publish_enabled(listing.marketplace, settings):
        return PUBLISH_PAUSED
    if await uow.resolution.preview_breaker_open(listing.marketplace_account_id):
        log.info("preview.breaker_open", listing_id=str(listing.id))
        return DRY_RUN_STOPPED
    return None


def _check(outcome: Any, reasons: list[str]) -> FixCheck:
    kept: list[str] = []
    for text in reasons:
        one = " ".join(str(text).split())[:REASON_MAX]
        if one and one not in kept:
            kept.append(one)
    if outcome == "failed" and not kept:
        kept = [COULD_NOT_RUN]
    return FixCheck(check="marketplace", outcome=outcome, reasons=kept[:MAX_REASONS])


async def _item(uow: TenantUnitOfWork, listing_id: uuid.UUID, version: SourceVersion) -> Any:
    """The adapter input of the unsaved version (as `adapter_check` builds it)."""
    source = await uow.listings.preview_source(listing_id, version=version)
    if source is None or source.version is None:
        return None
    family = await uow.product_facts.resolve_family(source.product.id)
    if family is None:
        return None
    schema = parent_schema = None
    if source.template is not None:
        schema, parent_schema = await current_schemas(
            uow,
            marketplace=source.marketplace,
            product_type=source.template.product_type,
            with_parent=source.product.variation_theme is not None,
        )
    return adapter_listing_for(
        source, family, schema, parent_schema, idempotency_key=f"fix-check:{listing_id}"
    )


async def _dry_run(tenant_id: uuid.UUID, listing: Any, item: Any) -> FixCheck:
    from app.repositories.capabilities import CapabilityRepository
    from app.workers.adapters import open_adapter

    adapter = await open_adapter(tenant_id, listing.marketplace_account_id)
    try:
        async with tenant_uow(tenant_id) as uow:
            capabilities = await adapter.capabilities(CapabilityRepository(uow.session))
        validate = getattr(adapter, "validate")  # noqa: B009 - not on the contract before the merge
        result = await validate(item, capabilities=capabilities)
    finally:  # the adapter owns an HTTP client: close it, as the publish job does
        close = getattr(adapter, "aclose", None)
        if close is not None:
            with contextlib.suppress(Exception):
                await close()
    if getattr(result, "applied", False):  # invariant 1's alarm: the dry run looked stored
        log.error("health_fix.market_applied", listing_id=str(listing.id))
        from app.services.remote_preview import open_breaker

        async with tenant_uow(tenant_id) as uow:
            await open_breaker(uow, listing.marketplace_account_id)
        return _check("failed", [COULD_NOT_RUN])
    if getattr(result, "could_not_run", False):  # an outage or a throttle: no verdict
        return _check("failed", [COULD_NOT_RUN, *result.check.reasons])
    return FixCheck.model_validate(result.check.model_dump(mode="json"))


def could_not_run(check: FixCheck) -> bool:
    """The marketplace check failed because it could not run (a read, the adapter, an outage),
    not on the version: the job ends the rounds instead of paying for another proposal."""
    return check.outcome == "failed" and COULD_NOT_RUN in check.reasons


def _key(item: ErrorItem) -> tuple[str, ErrorCode, str]:
    """One blocking item by its field, code and message (the fields `findings._sort_key` reads)."""
    return (item.field, item.error_code, item.message)


def _ran(report: ErrorReport | None) -> bool:
    """The check ran: a report, and not the check's own failure item (`adapter_check._failed`)."""
    return report is not None and not any(
        e.error_code is ErrorCode.INTERNAL_ERROR and e.message == CHECK_FAILED_MESSAGE
        for e in report.blocking
    )


async def marketplace_validate(
    tenant_id: uuid.UUID,
    listing: Any,
    version: SourceVersion,
    base: SourceVersion | None = None,
) -> FixCheck:
    """The `marketplace` check of one unsaved version (module docstring). Never raises."""
    try:
        async with tenant_uow(tenant_id) as uow:
            local = await adapter_check(uow, listing.id, version=version)
            before = await adapter_check(uow, listing.id, version=base)
            dry = has_dry_run() and getattr(listing, "marketplace_account_id", None) is not None
            stopped = await _stopped(uow, listing) if dry else None
            item = await _item(uow, listing.id, version) if dry and stopped is None else None
            not_asked = stopped or (NO_DRY_RUN if dry else await _not_asked(uow, listing))
    except Exception as exc:  # a read failed: nothing was checked
        log.info("health_fix.market_failed", listing_id=str(listing.id), error=type(exc).__name__)
        return _check("failed", [COULD_NOT_RUN])
    if local is None or before is None or not _ran(local) or not _ran(before):
        return _check("failed", [COULD_NOT_RUN])
    had = {_key(e) for e in before.blocking}
    added = [e for e in local.blocking if _key(e) not in had]
    if added:
        return _check("failed", [f"{e.field}: {e.message}" for e in added])
    if local.blocking:  # all already on the base: noted, not the fix's fault
        log.info("health_fix.market_pre_existing", listing_id=str(listing.id))
        notes = [f"{PRE_EXISTING}: {e.field}: {e.message}" for e in local.blocking]
        return _check("not_validated", notes)
    if item is None:
        return _check("not_validated", [not_asked])
    try:
        return await _dry_run(tenant_id, listing, item)
    except Exception as exc:  # fail closed: an adapter that could not open or answer
        log.info("health_fix.market_failed", listing_id=str(listing.id), error=type(exc).__name__)
        return _check("failed", [COULD_NOT_RUN])
