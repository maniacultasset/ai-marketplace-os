"""The competitor refresh (v2-6 W3CA-25, W3CA-26; PLAN AC6, AC7, D3-D9; CODE-PLAN T23, T24, CD2;
Week 3 decisions: GET reads only, prices kept exactly as given), of a listing or (V2 Week 2, T15)
of a product that needs none.

`run_competitor_refresh(ctx)` is the `bulk_import` body for an `op: "competitor_refresh"` payload
(`app.workers.import_jobs`). It holds only the read-only `MarketReaderView`
(`app.workers.market_readers`), never a mutating adapter (`.importlinter`
`market-data-reader-only`), and runs under the one platform-wide `market_read` lock
(`app.workers.policy.lock_for`), so one refresh reads Amazon at a time across all tenants. It
never writes to a marketplace, never touches a listing row and makes no AI call.

1. The payload (`CompetitorRefreshPayload`; a bad one fails `INTERNAL_ERROR`) and the switches,
   through `v2_feature_on` for the job's tenant: `LISTING_HEALTH_ENABLED` **and**
   `COMPETITORS_ENABLED`. Off: the job succeeds with `stopped: "switch_off"` and reads nothing.
2. One short read transaction. The job row must be a `competitor_refresh` job about the payload's
   listing (else `INTERNAL_ERROR`); the listing an Amazon listing of the tenant on the payload's
   account (else `INTERNAL_ERROR`, or `NOT_FOUND` for a listing that is gone); the account an
   active Amazon account (a revoked or `needs_reconnect` one fails `AUTH_EXPIRED`). A set this job
   already stored (an earlier attempt committed, then lost its outcome) ends the job at once with
   no read. The anchor item (`comparables.anchor_item`); a listing with no item at all stores
   nothing and succeeds with `stopped: "no_item"` (`anchor_sku` is required, and a retry would
   not add an item). Then the inputs: the product's brand, price and own facts, the current
   version's title and search terms, the latest keyword set's clusters (only while
   `KEYWORDS_ENABLED` is on for the tenant; off, the search is as if the listing had no set), the
   current template's product type, the capability matrix, and the own price (the anchor SKU's
   latest snapshot offer, else the product's selling price, in the marketplace's snapshot
   currency), with where it came from and when.
   A product's job (`_load_product`) has no item, so no anchor: `anchor_sku` is the product's SKU,
   the query its own facts, else its title, the type its category's, the brand its resolved one,
   and the own ASINs those of its Amazon listings. It reads at most one search and one price call.
   A product that is gone fails `NOT_FOUND`; a category that lost its Amazon type after the request
   fails `CATEGORY_NOT_MAPPED` before any read, so the seller waits 15 minutes, not 6 hours.
3. The reads, outside any transaction, each a GET gated by the capability matrix and the outbound
   limiter, inside a time budget (`MARKET_READ_BUDGET_S` from the body's start; a read that would
   start past it is not started and a read still running at it is cancelled, so a slow reply never
   holds the platform lock for long):
   - the anchor's catalog item, when it has an ASIN. The marketplace saying the item does not
     exist (`AnchorMissing`) stores a set with no comparables and `cannot_measure:
     product_type`, and reads nothing more; a 403 for the account's role is the gate reason
     `marketplace_access_pending` (stored, never retried); any other failure is the job's retry
     (`ReadFailed` -> `MARKETPLACE_UNAVAILABLE`, then `failed` after the policy's attempts, no
     row);
   - the search: the query (`build_query`, at most 3 terms) with the anchor's browse node, one
     page; when fewer than `MAX_COMPARABLES` survive the selection by type, brand and ASIN and a
     node was used, one more page without the node (at most 2 search calls). What the product's
     own facts leave out is not counted here, unless they leave fewer than `MIN_PRICED`. No target
     product type or no query: no search. A failed search is the job's retry, as the catalog read;
   - `select_comparables` with the product's own facts (at most 10, the most similar first, by what
     the found items' titles and attributes say: the search asks for the attributes and the images
     in the same call, and each item's facts and image count are stored in its `attributes`;
     selection never uses a price, so it runs before pricing);
   - the competitive prices of the own ASIN and the comparables, in calls of at most `PRICE_BATCH`
     ASINs (one call for 11). The free places of the first call go to other sizes of the
     comparables, one of each product before a second of any; a comparable without a price in the
     listing's currency gives its row to its best placed size that has one. `pricing_role_missing`
     ends the price reads with `pricing: role_missing`; another gate reason ends them with
     `pricing: partial`; a failed read (a 429 storm or a 5xx past the client's retries) or the
     budget ends them with `pricing: partial` and the row's `partial: true`.
   A gate reason (`marketplace_unsupported`, `marketplace_access_pending`) on any read is listed
   in the set's `cannot_measure`; the budget stopping any read sets `partial: true`.
4. The price position (`price_position`, in the snapshot currency), unless the pricing role is
   missing (then no prices exist and none is computed). It is not stored: it is recomputed from
   `own` and `items` when the set is read, and only its reasons are stored. With no stored `own`
   (a draft with no ASIN, an anchor that was not read) the reasons list `price`, since no reader
   can place an own price the row does not hold. A child anchor's own price falls back to its own
   product's selling price, then the listing product's.
5. One transaction: `comparables.add` (which prunes the listing to the newest
   `KEEP_COMPARABLE_SETS`) and the job's result, fenced on this attempt (a lost fence raises
   `StaleAttempt` and the row rolls back). A replay that hits `uq_comparables_job_run_id` reads
   the stored row and succeeds; it never writes a second one.

`own` and `items` are `ComparableItem` JSON (the frozen W3CA-07 models), amounts exactly as the
marketplace gave them. `own_price` keeps the own price used and its source (`own_price.py`), also
with no stored `own`; it is never a key inside `own`. The job's result holds ids and counts only; logs carry counts only.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from itertools import zip_longest
from typing import Any, Final, Literal, get_args

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind, Marketplace
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from app.adapters.capabilities import CapabilityMatrix, read_capabilities
from app.adapters.market import (
    ASIN_PATTERN,
    CannotMeasure,
    CatalogItemRead,
    MarketAmount,
    MarketRead,
    PriceRead,
    market_amount,
)
from app.adapters.registry import snapshot_currency, snapshot_price
from app.api.v1.schemas.competitors import ComparableItem, PricingState
from app.core.config import get_settings
from app.core.errors import ConflictError
from app.core.flags import v2_feature_on
from app.core.logging import get_logger
from app.db.models.market import Comparable
from app.repositories.capabilities import CapabilityRepository
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.imports.runner import StaleAttempt
from app.services.market_data.comparables import (
    CANNOT_MEASURE_ALWAYS,
    MAX_COMPARABLES,
    MIN_PRICED,
    Selection,
    anchor_item,
    build_query,
    price_position,
    select_comparables,
    target_product_type,
)
from app.services.market_data.fact_words import fact_terms
from app.services.market_data.own_price import (
    OWN_FROM_AMAZON,
    OwnPrice,
    saved_price,
    stored_own_price,
)
from app.services.market_data.product_reads import amazon_type, own_asins, product_price
from app.services.market_data.similar import own_facts
from app.services.market_data.title_facts import TitleFacts
from app.workers.errors import JobFailed, RetryableJobError, system_report
from app.workers.market_readers import (
    AccountInactive,
    AnchorMissing,
    MarketReaderView,
    ReadFailed,
    open_market_reader,
)
from app.workers.payloads import CompetitorRefreshPayload
from app.workers.policy import COMPETITOR_REFRESH_ENTITY, POLICIES
from app.workers.registry import JobContext, Outcome
from app.workers.status_sync import auth_expired_report

__all__ = [
    "MARKET_READ_BUDGET_S",
    "OP",
    "PRICE_BATCH",
    "competitors_on",
    "run_competitor_refresh",
]

log = get_logger(__name__)

OP: Final = "competitor_refresh"
# PLAN D6: the body's read budget, well under the 1800 s `bulk_import` timeout, so one slow reply
# never holds the platform-wide `market_read` lock for long.
MARKET_READ_BUDGET_S: Final[float] = 300.0
# getCompetitivePricing takes at most 20 ASINs a call (SP-API-FACTS §2.4).
PRICE_BATCH: Final = 20
MAX_SKU: Final = 200  # ck_comparables_anchor_sku

WRONG_JOB: Final = "The competitor refresh job does not name its listing and account."
NOT_AMAZON: Final = "Competitor data is read for Amazon listings on an active Amazon account."
LISTING_GONE: Final = "The listing of this competitor refresh no longer exists."
PRODUCT_GONE: Final = "The product of this search no longer exists."
NO_AMAZON_TYPE: Final = (
    "The product's category has no Amazon type. Choose a more exact category, then search again."
)

Stopped = Literal["switch_off", "no_item"]
_REASON_ORDER: Final[tuple[str, ...]] = get_args(CannotMeasure)

_now: Callable[[], datetime] = lambda: datetime.now(UTC)  # noqa: E731 - injected in tests
_monotonic: Callable[[], float] = time.monotonic


def competitors_on(tenant_id: uuid.UUID) -> bool:
    """Both switches for one tenant (never the settings themselves: the string `off` is truthy)."""
    settings = get_settings()
    return v2_feature_on("LISTING_HEALTH_ENABLED", tenant_id, settings) and v2_feature_on(
        "COMPETITORS_ENABLED", tenant_id, settings
    )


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


def _reasons(values: Iterable[str]) -> list[CannotMeasure]:
    """Each reason once, in the closed list's order."""
    found = set(values)
    return [r for r in _REASON_ORDER if r in found]  # type: ignore[misc]


@dataclass(frozen=True)
class Plan:
    """Everything the reads and the row need, read in step 2."""

    listing_id: uuid.UUID | None
    account_id: uuid.UUID
    anchor_sku: str
    anchor_asin: str | None
    own_asins: tuple[str, ...]
    own_brand: str | None
    own_price: OwnPrice | None
    currency: str
    title: str | None
    search_terms: tuple[object, ...]
    clusters: tuple[Any, ...]
    template_type: str | None
    capabilities: CapabilityMatrix
    # the search terms the product's own facts give (T11), read before the job's first call
    fact_terms: tuple[str, ...] = ()
    # what the product is, as far as the seller has said it (T12): the most similar come first
    own_facts: TitleFacts | None = None
    # the product a research with no listing is stored for (T15): exactly one of the two is set
    product_id: uuid.UUID | None = None


@dataclass
class Gathered:
    """What the reads found (step 3)."""

    reasons: list[str] = field(default_factory=lambda: list(CANNOT_MEASURE_ALWAYS))
    anchor: CatalogItemRead | None = None
    query: tuple[str, ...] = ()
    items: tuple[CatalogItemRead, ...] = ()
    # the other sizes of each item, in the order of `items`: never rows of their own
    spares: tuple[tuple[CatalogItemRead, ...], ...] = ()
    prices: dict[str, PriceRead] = field(default_factory=dict)
    pricing: PricingState = "ok"
    partial: bool = False


class _BudgetStop(Exception):  # noqa: N818 - control flow inside the body
    """The read budget ran out before or during a read."""


def _asin(value: object) -> str | None:
    return value if isinstance(value, str) and ASIN_PATTERN.fullmatch(value) else None


def _content(version: Any) -> tuple[str | None, tuple[object, ...]]:
    content = dict(getattr(version, "content_json", None) or {}) if version is not None else {}
    body = content.get("content")
    keywords = content.get("keywords")
    title = body.get("title") if isinstance(body, dict) else None
    terms = keywords.get("search_terms") if isinstance(keywords, dict) else None
    return (
        title if isinstance(title, str) else None,
        tuple(terms) if isinstance(terms, list) else (),
    )


async def _load(ctx: JobContext, payload: CompetitorRefreshPayload) -> Plan | Outcome:
    """Step 2: the job row, the listing, the account and the inputs (one read transaction)."""
    async with tenant_uow(ctx.tenant_id) as uow:
        job = await uow.job_runs.get_by_id(ctx.job_run_id)
        if (
            job is None
            or job.entity_type != COMPETITOR_REFRESH_ENTITY
            or job.entity_id != (payload.listing_id or payload.product_id)
        ):
            raise _failure(ErrorCode.INTERNAL_ERROR, WRONG_JOB, ctx)
        stored = await uow.comparables.for_job(ctx.job_run_id)
        if stored is not None:
            return _done(stored, replay=True)
        if payload.product_id is not None:
            return await _load_product(uow, ctx, payload.product_id, payload.marketplace_account_id)
        listing = None if payload.listing_id is None else await uow.listings.get(payload.listing_id)
        if listing is None:
            raise _failure(ErrorCode.NOT_FOUND, LISTING_GONE, ctx)
        account = await uow.marketplace_accounts.active_by_id(payload.marketplace_account_id)
        if (
            listing.marketplace != Marketplace.AMAZON.value
            or account is None
            or account.marketplace != Marketplace.AMAZON.value
            or listing.marketplace_account_id not in (None, payload.marketplace_account_id)
        ):
            raise _failure(ErrorCode.INTERNAL_ERROR, NOT_AMAZON, ctx)
        if account.status != "active":
            raise JobFailed(auth_expired_report())
        items = await uow.listing_items.for_listing(listing.id)
        anchor = anchor_item(items)
        if anchor is None or not 1 <= len(anchor.seller_sku) <= MAX_SKU:
            return _stop("no_item")
        product = await uow.products.get_by_id(listing.product_id)
        # a child anchor is its own product (its own price); the brand is the listing's
        sold = (
            product
            if anchor.product_id == listing.product_id
            else await uow.products.get_by_id(anchor.product_id)
        )
        # the anchor's own product: a size takes its fit, fabric and gender from its style
        facts = await uow.product_facts.resolve(anchor.product_id)
        version = await uow.listing_versions.current(listing)
        # a rollback of keywords is a full one: a set stored while they were on is not read
        keyword_set = (
            await uow.keyword_sets.latest(listing.id)
            if v2_feature_on("KEYWORDS_ENABLED", ctx.tenant_id, get_settings())
            else None
        )
        template_type = await uow.templates.product_type(listing.marketplace, listing.category)
        capabilities = await read_capabilities(
            CapabilityRepository(uow.session), listing.marketplace
        )
        snapshots = await uow.listing_snapshots.latest_for_skus(
            payload.marketplace_account_id,
            [anchor.seller_sku],
            price_of=partial(snapshot_price, listing.marketplace),
        )
    currency = snapshot_currency(listing.marketplace) or "INR"
    latest = snapshots.get(anchor.seller_sku)
    offer = market_amount(latest.price, currency) if latest is not None else None
    own_price = (
        OwnPrice(offer, OWN_FROM_AMAZON, latest.fetched_at)
        if latest is not None and offer is not None
        else saved_price(sold, currency) or saved_price(product, currency)
    )
    title, terms = _content(version)
    clusters = getattr(keyword_set, "clusters", None) if keyword_set is not None else None
    listed = tuple(sorted({a for a in (_asin(i.external_id) for i in items) if a}))
    return Plan(
        listing_id=listing.id,
        account_id=payload.marketplace_account_id,
        anchor_sku=anchor.seller_sku,
        anchor_asin=_asin(anchor.external_id),
        own_asins=listed,
        own_brand=getattr(product, "brand_name", None),
        own_price=own_price,
        currency=currency,
        title=title,
        search_terms=terms,
        clusters=tuple(clusters) if isinstance(clusters, list) else (),
        template_type=template_type,
        capabilities=capabilities,
        fact_terms=fact_terms(facts),
        own_facts=own_facts(facts),
    )


async def _load_product(
    uow: TenantUnitOfWork, ctx: JobContext, product_id: uuid.UUID, account_id: uuid.UUID
) -> Plan:
    """Step 2 for a product with no listing (module docstring)."""
    product = await uow.products.get_by_id(product_id)
    facts = None if product is None else await uow.product_facts.resolve(product_id)
    if product is None or facts is None:
        raise _failure(ErrorCode.NOT_FOUND, PRODUCT_GONE, ctx)
    account = await uow.marketplace_accounts.active_by_id(account_id)
    if account is None or account.marketplace != Marketplace.AMAZON.value:
        raise _failure(ErrorCode.INTERNAL_ERROR, NOT_AMAZON, ctx)
    if account.status != "active":
        raise JobFailed(auth_expired_report())
    template_type = await amazon_type(uow, product)
    if template_type is None:
        raise _failure(ErrorCode.CATEGORY_NOT_MAPPED, NO_AMAZON_TYPE, ctx)
    return Plan(
        listing_id=None,
        product_id=product.id,
        account_id=account_id,
        anchor_sku=product.sku,
        anchor_asin=None,
        own_asins=await own_asins(uow, product),
        own_brand=facts.identity.brand_name,
        own_price=await product_price(uow, product),
        currency=snapshot_currency(Marketplace.AMAZON) or "INR",
        title=product.title,
        search_terms=(),
        clusters=(),
        template_type=template_type,
        capabilities=await read_capabilities(
            CapabilityRepository(uow.session), Marketplace.AMAZON.value
        ),
        fact_terms=fact_terms(facts),
        own_facts=own_facts(facts),
    )


async def _timed[T](read: Awaitable[T], deadline: float) -> T:
    """`read` inside what is left of the budget, else `_BudgetStop` (a read never starts late)."""
    left = deadline - _monotonic()
    if left <= 0:
        if asyncio.iscoroutine(read):
            read.close()
        raise _BudgetStop
    try:
        return await asyncio.wait_for(read, timeout=left)
    except TimeoutError:
        raise _BudgetStop from None


def _value[T](read: MarketRead[T], found: Gathered) -> T | None:
    if read.reason is not None:
        found.reasons.append(read.reason)
    return read.value


async def _search(
    reader: MarketReaderView, plan: Plan, found: Gathered, product_type: str, deadline: float
) -> None:
    node = found.anchor.browse_node if found.anchor is not None else None
    candidates: list[CatalogItemRead] = []

    def selected(own: TitleFacts | None) -> Selection:
        return select_comparables(
            candidates,
            own_asins=plan.own_asins,
            own_brand=plan.own_brand,
            product_type=product_type,
            own_facts=own,
        )

    def keep() -> None:
        chosen = selected(plan.own_facts)
        found.items, found.spares = chosen.items, chosen.spares

    first = _value(
        await _timed(
            reader.search_comparables(
                found.query,
                capabilities=plan.capabilities,
                classification_id=node,
                rank_node=node,
            ),
            deadline,
        ),
        found,
    )
    candidates += first or ()
    keep()
    # counted without the product's facts, unless they leave too few for a price range
    enough = len(selected(None).items) >= MAX_COMPARABLES and len(found.items) >= MIN_PRICED
    if first is None or node is None or enough:
        return
    second = _value(
        await _timed(
            reader.search_comparables(found.query, capabilities=plan.capabilities, rank_node=node),
            deadline,
        ),
        found,
    )
    candidates += second or ()
    keep()


def _priced_sizes(plan: Plan, found: Gathered) -> tuple[CatalogItemRead, ...]:
    """The items, each one without a price in the listing's currency replaced by its best placed
    other size that has one. The whole item is replaced: a price is shown for its own ASIN only."""

    def priced(item: CatalogItemRead) -> bool:
        read = found.prices.get(item.asin)
        return read is not None and read.price is not None and read.price.currency == plan.currency

    return tuple(
        next((size for size in (item, *spares) if priced(size)), item)
        for item, spares in zip(found.items, found.spares or [()] * len(found.items), strict=True)
    )


async def _price(reader: MarketReaderView, plan: Plan, found: Gathered, deadline: float) -> None:
    own = [found.anchor.asin] if found.anchor is not None else []
    asins = list(dict.fromkeys([*own, *(i.asin for i in found.items)]))
    # one more size of each product, then the next: only the free places of the first call
    sizes = [s.asin for turn in zip_longest(*found.spares) for s in turn if s is not None]
    asins += [a for a in sizes if a not in asins][: max(0, PRICE_BATCH - len(asins))]
    for start in range(0, len(asins), PRICE_BATCH):
        chunk = asins[start : start + PRICE_BATCH]
        try:
            read = await _timed(
                reader.read_competitive_pricing(chunk, capabilities=plan.capabilities), deadline
            )
        except ReadFailed:
            log.info("market_read.pricing_failed", asins=len(chunk))
            found.pricing, found.partial = "partial", True
            return
        if read.reason is not None:
            found.reasons.append(read.reason)
            found.pricing = "role_missing" if read.reason == "pricing_role_missing" else "partial"
            return
        found.prices.update(read.value or {})
    found.items = _priced_sizes(plan, found)


async def _read(reader: MarketReaderView, plan: Plan, deadline: float) -> Gathered | None:
    """Step 3. None when the anchor is gone (`AnchorMissing`)."""
    found = Gathered()
    try:
        if plan.anchor_asin is not None:
            try:
                found.anchor = _value(
                    await _timed(
                        reader.read_catalog_item(plan.anchor_asin, capabilities=plan.capabilities),
                        deadline,
                    ),
                    found,
                )
            except AnchorMissing:
                return None
        product_type = target_product_type(
            found.anchor.product_type if found.anchor is not None else None, plan.template_type
        )
        found.query = build_query(
            list(plan.clusters), list(plan.search_terms), plan.title, facts=plan.fact_terms
        )
        if product_type is None:
            found.reasons.append("product_type")
        elif found.query:
            await _search(reader, plan, found, product_type, deadline)
        await _price(reader, plan, found, deadline)
    except _BudgetStop:
        log.info("market_read.budget_stop", budget_s=MARKET_READ_BUDGET_S)
        found.partial = True
        if found.pricing == "ok":
            found.pricing = "partial"
    return found


def _item(
    read: CatalogItemRead,
    price: PriceRead | None,
    *,
    own: MarketAmount | None = None,
    is_own: bool = False,
) -> dict[str, Any]:
    """One `ComparableItem` as stored JSON. A comparable's price is its competitive price; the
    own item's is the seller's own price (the Buy Box may be another seller's)."""
    reasons: list[str] = list(read.cannot_measure)
    amount: MarketAmount | None
    if is_own:
        amount = own
        if own is None:
            reasons.append("price")
    else:
        amount = price.price if price is not None else None
        if price is not None:
            reasons += price.cannot_measure
    model = ComparableItem.model_validate(
        {
            "asin": read.asin,
            "title": read.title,
            "brand": read.brand,
            "product_type": read.product_type,
            "sales_rank": read.sales_rank,
            "browse_node": read.browse_node,
            "price": (
                None if amount is None else {"amount": amount.amount, "currency": amount.currency}
            ),
            "attributes": [{"name": n, "value": v} for n, v in read.attributes],
            "cannot_measure": _reasons(reasons),
        }
    )
    return model.model_dump(mode="json", exclude_none=True)


def _row(ctx: JobContext, plan: Plan, found: Gathered | None) -> Comparable:
    own_price = plan.own_price.price if plan.own_price is not None else None
    if found is None:  # the anchor is gone: nothing else was read
        return Comparable(
            tenant_id=ctx.tenant_id,
            listing_id=plan.listing_id,
            product_id=plan.product_id,
            marketplace_account_id=plan.account_id,
            job_run_id=ctx.job_run_id,
            anchor_sku=plan.anchor_sku,
            anchor_asin=plan.anchor_asin,
            query=[],
            own=None,
            own_price=stored_own_price(plan.own_price),
            items=[],
            pricing="ok",
            cannot_measure=_reasons([*CANNOT_MEASURE_ALWAYS, "product_type"]),
            partial=False,
            fetched_at=_now(),
        )
    reasons = list(found.reasons)
    items = found.items
    own = (
        _item(found.anchor, None, own=own_price, is_own=True)
        if found.anchor is not None and found.anchor.title is not None
        else None
    )
    if found.pricing != "role_missing":
        # the reasons describe the stored row: with no stored `own` (a draft with no ASIN, an
        # unread anchor) no reader can place the own price, so `price` is listed
        _, position = price_position(
            own_price if own is not None else None,
            [found.prices[i.asin].price if i.asin in found.prices else None for i in items],
            currency=plan.currency,
        )
        reasons += position
    return Comparable(
        tenant_id=ctx.tenant_id,
        listing_id=plan.listing_id,
        product_id=plan.product_id,
        marketplace_account_id=plan.account_id,
        job_run_id=ctx.job_run_id,
        anchor_sku=plan.anchor_sku,
        anchor_asin=plan.anchor_asin,
        query=list(found.query),
        own=own,
        own_price=stored_own_price(plan.own_price),
        items=[_item(i, found.prices.get(i.asin)) for i in items],
        pricing=found.pricing,
        cannot_measure=_reasons(reasons),
        partial=found.partial,
        fetched_at=_now(),
    )


def _stop(why: Stopped) -> Outcome:
    log.info("competitor_refresh.stopped", stopped=why)
    return Outcome("succeeded", {"op": OP, "stopped": why})


def _result(row: Comparable) -> dict[str, Any]:
    return {
        "op": OP,
        "comparables_id": str(row.id),
        "items": len(row.items or []),
        "pricing": row.pricing,
        "partial": bool(row.partial),
    }


def _done(row: Comparable, *, replay: bool = False) -> Outcome:
    log.info(
        "competitor_refresh.done",
        items=len(row.items or []),
        pricing=row.pricing,
        partial=bool(row.partial),
        replay=replay,
    )
    return Outcome("succeeded", _result(row))


async def _store(ctx: JobContext, row: Comparable) -> Outcome:
    """Step 5: the row (and its prune) and the fenced result, in one transaction."""
    try:
        async with tenant_uow(ctx.tenant_id) as uow:
            added = await uow.comparables.add(row)
            if not await uow.job_runs.set_result(ctx.job_run_id, ctx.attempt, _result(added)):
                raise StaleAttempt("a newer attempt owns the job")
    except (IntegrityError, ConflictError):  # the repository maps the unique key to a 409
        async with tenant_uow(ctx.tenant_id) as uow:
            stored = await uow.comparables.for_job(ctx.job_run_id)
        if stored is None:
            raise
        return _done(stored, replay=True)
    return _done(added)


async def run_competitor_refresh(ctx: JobContext) -> Outcome:
    """The competitor refresh body (module docstring)."""
    deadline = _monotonic() + MARKET_READ_BUDGET_S
    try:
        payload = CompetitorRefreshPayload.model_validate(ctx.payload)
    except ValidationError:
        raise _failure(ErrorCode.INTERNAL_ERROR, WRONG_JOB, ctx) from None
    if not competitors_on(ctx.tenant_id):
        return _stop("switch_off")
    plan = await _load(ctx, payload)
    if isinstance(plan, Outcome):
        return plan
    try:
        reader = await open_market_reader(ctx.tenant_id, plan.account_id)
    except AccountInactive:
        raise JobFailed(auth_expired_report()) from None
    except ReadFailed:
        raise RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE) from None
    try:
        found = await _read(reader, plan, deadline)
    except AccountInactive:
        raise JobFailed(auth_expired_report()) from None
    except ReadFailed:
        raise RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE) from None
    finally:
        await reader.aclose()
    return await _store(ctx, _row(ctx, plan, found))
