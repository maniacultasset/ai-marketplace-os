"""Step 2 of a fix's safety checks: marketplace validation (tech-lead doc v1.1 2.13; design 0046
section 6, `validate()`).

`marketplace_validate(tenant_id, listing, version)` gives the `marketplace` `FixCheck` of an
unsaved fix version:

1. the local marketplace check the generation persist already runs (`adapter_check`: the
   mapping and the stored product type definition, no network). A blocking item fails the check;
   a check that could not run fails it too (fail closed);
2. the marketplace's own dry run through the adapter contract's `validate(item, *,
   capabilities)` (lane `v2-w1-adapter`), when the adapter has one and the listing is on a
   seller account: its `check` is the result. Any error opening the adapter, reading the
   capability matrix or running the dry run fails the check (`validate()` itself never raises
   for a marketplace failure). A result marked `applied` (the marketplace answered as if it
   stored the item) opens the account breaker (CP-D24, as the preview does) and fails the check;
   one marked `could_not_run` (an outage, a throttle) fails it with `COULD_NOT_RUN`, which ends
   the fix's rounds (`could_not_run`) instead of paying for another proposal;
3. otherwise the version is `not_validated` ("not marketplace-validated"): the fix may go on,
   labelled so.

Sends nothing that stores a listing (invariant 1): the previewer is pure and `validate()` is a
dry run.
"""

from __future__ import annotations

import contextlib
import uuid
from typing import Any, Final

from mkos_schemas.health import FixCheck

from app.adapters.base import MarketplaceAdapter
from app.core.logging import get_logger
from app.repositories.listings import SourceVersion
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.adapter_check import adapter_check, adapter_listing_for
from app.services.product_type_schema import current_schemas

log = get_logger(__name__)

__all__ = [
    "COULD_NOT_RUN",
    "NO_DRY_RUN",
    "could_not_run",
    "has_dry_run",
    "marketplace_validate",
]

NO_DRY_RUN: Final = (
    "This marketplace has no validation dry run; the version is not marketplace-validated."
)
COULD_NOT_RUN: Final = "The marketplace check could not run."
MAX_REASONS: Final = 20
REASON_MAX: Final = 300


def has_dry_run() -> bool:
    """Whether the adapter contract has `validate()` (it lands with lane `v2-w1-adapter`)."""
    return callable(getattr(MarketplaceAdapter, "validate", None))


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


async def marketplace_validate(
    tenant_id: uuid.UUID, listing: Any, version: SourceVersion
) -> FixCheck:
    """The `marketplace` check of one unsaved version (module docstring). Never raises."""
    try:
        async with tenant_uow(tenant_id) as uow:
            local = await adapter_check(uow, listing.id, version=version)
            dry = has_dry_run() and getattr(listing, "marketplace_account_id", None) is not None
            item = await _item(uow, listing.id, version) if dry else None
    except Exception as exc:  # a read failed: nothing was checked
        log.info("health_fix.market_failed", listing_id=str(listing.id), error=type(exc).__name__)
        return _check("failed", [COULD_NOT_RUN])
    if local is None:
        return _check("failed", [COULD_NOT_RUN])
    if local.blocking:
        return _check("failed", [f"{e.field}: {e.message}" for e in local.blocking])
    if item is None:
        return _check("not_validated", [NO_DRY_RUN])
    try:
        return await _dry_run(tenant_id, listing, item)
    except Exception as exc:  # fail closed: an adapter that could not open or answer
        log.info("health_fix.market_failed", listing_id=str(listing.id), error=type(exc).__name__)
        return _check("failed", [COULD_NOT_RUN])
