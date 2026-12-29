"""The competitor routes' services (v2-6 W3CA-28, W3CA-29; CODE-PLAN T27, T32; Q13).

`request_refresh(principal, listing_id, key, path, payload)`, inside `idempotent(...)` (the same
key and body answer the stored 202; the same key with another body is 409
`IDEMPOTENCY_KEY_REUSED`):

- the listing, under the caller's tenant: unknown or another tenant's is 404 `NOT_FOUND`; a
  listing that is not on Amazon is 422 `VALIDATION_FAILED` at `listing_id`;
- the account: the listing's own once set, else the tenant's active Amazon account. None, or one
  that is not `active`, is 409 `AUTH_EXPIRED` (the code the status sync gives an account that is
  not active). So the job never starts on an account its body would refuse;
- `lock_entity("market_jobs:<tenant>")` first, then `lock_entity("competitor_refresh:<listing>")`
  (T27 lock order), so concurrent requests count and enqueue one at a time;
- a live (`queued`/`running`) refresh of the listing is returned as it is (202), never a second;
- the success cooldown: a refresh that succeeded within `COMPETITOR_REFRESH_COOLDOWN_S` is 429
  `RATE_LIMITED` with `Retry-After` the seconds left. A refresh that stopped before reading
  (`REFRESH_STOPS`: the switch was off, or the listing had no item) or that did not get the whole
  answer (`INCOMPLETE_RESULTS`: some reads were cut short, or Amazon refused the price read) does
  not start it, so a seller who reconnects the account is not held for 6 hours;
- the failure cooldown: a refresh that failed, stopped before reading or came back incomplete
  within `COMPETITOR_REFRESH_FAIL_COOLDOWN_S` is 429 with the seconds left. A cancelled refresh
  starts neither: only a queued job can be cancelled, so it read nothing;
- the tenant cap: `MARKET_JOBS_LIVE_PER_TENANT` live refreshes across the tenant's listings is
  429 with the default `Retry-After`;
- else one `bulk_import` job about the `competitor_refresh` (entity = the listing; the job's
  `listing_id` stays NULL, D5) under the platform-wide `market_read` lock (`lock_for`, through
  the repository's default), and an audit row.

`competitors_get(principal, listing_id)`: the listing's newest stored set (`CompetitorsOut`), or
`comparables: null` before the first refresh. A listing not on Amazon reads `comparables: null`
with `cannot_measure: [marketplace_unsupported]`. The price position is never stored: it is
recomputed here from the stored `own` and `items`, as the refresh did (none when the pricing role
is missing). A set with no stored `own` (an item with no ASIN yet) is placed by the product's
selling price as it is now: the product of the item the set was made for, else the listing's.
`price` then leaves the answer's reasons; `own` stays null and the stored row is not changed. An
item that has an ASIN but was not returned has no place: its price there can differ. The answer
names the source and the time of each fact (T14): an item's facts and price by the read of the set
(`amazon_catalog`, `amazon_price`), the own price as the refresh kept it (`own_price.py`) or, when
the product's is placed, as it is saved now. They are added to the answer, never to a stored item.
A set from before the source was kept has none for its own price: null, never a guess.
`price_range` is the range alone, also with no own price. `insights` (`insights.py`) is what the
products show, the gaps, the advice and the brief, worked out here from the stored items and the
seller's product as it is now (`own_side.py`); it is null with no item. `last_refresh`
is the listing's newest refresh job (its status, and why it stopped when it read nothing), so a
cancelled, failed or stopped refresh never reads as a new set.

A product with no listing (V2 Week 2, T15) has the same two: `request_product_refresh` and
`product_research_get`. They use the same locks, waits, cap and queue (`_admit`), with the product
as the job's entity and in its payload.
- A size or a colour is its style (`product_reads.research_owner`), resolved before the lock, so a
  press on a size and one on its style are one job. Unknown, deleted or foreign is 404.
- Before any lock or job: no category is 422 `VALIDATION_FAILED` at `category`, a category with no
  Amazon type 422 `CATEGORY_NOT_MAPPED` there, and no active Amazon account 409 `AUTH_EXPIRED`
  (`AccountNeededError`: never connected, or connect again, each with its next step). So a job that
  could find nothing never starts the 6 hour wait.
- The answer places the product's price as it is saved now (`product_reads.product_price`: a style
  by the one price its sizes sell at, else no place); the stored row says which price the job saw.
  A product with a price to place never reads `price` among the reasons. Its top `cannot_measure`
  says `product_type` while the product has no Amazon type.

The values are the Q13 defaults, decided 18 Dec 2026 under the owner's delegation and held as
named constants. The switches (`LISTING_HEALTH_ENABLED` and
`COMPETITORS_ENABLED` for the caller's tenant) are checked by the router through `v2_feature_on`
before this runs: off is 501 with no job and no audit. Nothing here reads a marketplace.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Final, Literal

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind, Marketplace
from mkos_schemas.jobs import JobAccepted

from app.adapters.market import MarketAmount
from app.adapters.registry import snapshot_currency
from app.core.errors import ConflictError, InputError, LimitError, NotFoundError
from app.core.rbac import Principal
from app.repositories.identity import AuditRepository
from app.repositories.jobs import EnqueueSpec
from app.repositories.uow import TenantUnitOfWork, repositories_on, tenant_uow
from app.services.idempotency import idempotent
from app.services.market_data.comparables import PriceRange, price_position, price_range
from app.services.market_data.insights import (
    FROM_CATALOG,
    FROM_PRICE_READ,
    OwnSide,
    Prices,
    insights,
)
from app.services.market_data.own_price import OwnPrice, read_own_price, saved_price
from app.services.market_data.own_side import listing_side, product_side
from app.services.market_data.product_reads import amazon_type, product_price, research_owner
from app.services.market_data.shown_facts import found_items

__all__ = [
    "COMPETITOR_REFRESH_COOLDOWN_S",
    "COMPETITOR_REFRESH_ENTITY",
    "COMPETITOR_REFRESH_FAIL_COOLDOWN_S",
    "COOLDOWN_LIMIT",
    "FAIL_COOLDOWN_LIMIT",
    "INCOMPLETE_RESULTS",
    "MARKET_JOBS_LIMIT",
    "MARKET_JOBS_LIVE_PER_TENANT",
    "REFRESH_STOPS",
    "AccountNeededError",
    "competitors_get",
    "competitors_view",
    "product_research_get",
    "product_research_view",
    "request_product_refresh",
    "request_refresh",
]

METHOD: Final = "POST"
FIELD: Final = "listing_id"
PRODUCT_FIELD: Final = "product_id"
CATEGORY_FIELD: Final = "category"
# the 0042 entity type of the refresh job (pinned equal to app.workers.policy's by test)
COMPETITOR_REFRESH_ENTITY: Final = "competitor_refresh"
OP: Final = "competitor_refresh"

# Q13 defaults, decided 18 Dec 2026 under the owner's delegation.
COMPETITOR_REFRESH_COOLDOWN_S: Final = 6 * 3600  # after a refresh that succeeded
COMPETITOR_REFRESH_FAIL_COOLDOWN_S: Final = 15 * 60  # after one that failed or stopped
MARKET_JOBS_LIVE_PER_TENANT: Final = 3  # live refreshes across one tenant's listings

# the `stopped` reasons of the refresh body (`app.workers.market_data.Stopped`, pinned by test):
# it read nothing, so they never start the 6 h cooldown, only the short one
REFRESH_STOPS: Final = ("no_item", "switch_off")
# the result values (as text) of a refresh that stored a set without the whole answer: the budget
# or a failed price read cut it short, or Amazon refused the price read for the account's role
INCOMPLETE_RESULTS: Final[Mapping[str, Sequence[str]]] = MappingProxyType(
    {"partial": ("true",), "pricing": ("role_missing",)}
)

COOLDOWN_LIMIT: Final = "competitor_refresh_cooldown"
FAIL_COOLDOWN_LIMIT: Final = "competitor_refresh_fail_cooldown"
MARKET_JOBS_LIMIT: Final = "market_jobs_live_per_tenant"

NO_CATEGORY: Final = "Choose a category for this product first, then look for similar products."
NO_AMAZON_TYPE: Final = (
    "Kuinn cannot match this category to an Amazon type yet. Choose a more exact category for this"
    " product, then try again."
)
NOT_CONNECTED: Final = (
    "Similar products are read through your Amazon account, and none is connected. Connect Amazon"
    " first, then try again."
)
RECONNECT: Final = (
    "Amazon no longer lets Kuinn read your account. Connect Amazon again, then try again."
)


class AccountNeededError(ConflictError):
    """No Amazon account can be read: 409 `AUTH_EXPIRED` with `message`, and `loc` naming which of
    the two causes it is, since the code has both."""

    def __init__(self, cause: str, message: str) -> None:
        super().__init__(ErrorCode.AUTH_EXPIRED, "marketplace_accounts")
        self.message = message
        self.loc = ("marketplace_account", cause)


def _accepted(job_id: uuid.UUID, status: str) -> dict[str, Any]:
    body = JobAccepted(job_id=job_id, status=status, poll_url=f"/api/v1/jobs/{job_id}")
    return body.model_dump(mode="json")


def _left(since: datetime | None, window_s: int, now: datetime) -> int | None:
    """The whole seconds left in `window_s` after `since` (at least 1), or None once past."""
    if since is None:
        return None
    elapsed = (now - since).total_seconds()
    if elapsed >= window_s:
        return None
    return int(window_s - elapsed) + 1


async def _account(uow: TenantUnitOfWork, listing: Any) -> uuid.UUID:
    own = getattr(listing, "marketplace_account_id", None)
    if own is None:
        found = await uow.marketplace_accounts.active_for_publish(Marketplace.AMAZON.value)
        if found is None:
            raise ConflictError(ErrorCode.AUTH_EXPIRED, "marketplace_accounts")
        return found
    account = await uow.marketplace_accounts.active_by_id(own)
    if (
        account is None
        or account.marketplace != Marketplace.AMAZON.value
        or account.status != "active"
    ):
        raise ConflictError(ErrorCode.AUTH_EXPIRED, "marketplace_accounts")
    return account.id


async def admit_refresh(
    uow: TenantUnitOfWork,
    principal: Principal,
    listing_id: uuid.UUID,
    key: str,
    *,
    now: datetime | None = None,
) -> tuple[int, dict[str, Any]]:
    """The checks and the enqueue of one refresh request (module docstring), in the caller's
    transaction."""
    listing = await uow.listings.get(listing_id)
    if listing is None:
        raise NotFoundError(FIELD)
    if listing.marketplace != Marketplace.AMAZON.value:
        raise InputError(
            ErrorCode.VALIDATION_FAILED, FIELD, "Competitor data is read for Amazon listings."
        )
    account_id = await _account(uow, listing)
    return await _admit(uow, principal, "listing", listing_id, account_id, key, now=now)


async def admit_product_refresh(
    uow: TenantUnitOfWork,
    principal: Principal,
    product_id: uuid.UUID,
    key: str,
    *,
    now: datetime | None = None,
) -> tuple[int, dict[str, Any]]:
    """`admit_refresh` for a product with no listing (module docstring)."""
    product = await research_owner(uow, product_id)
    if product is None:
        raise NotFoundError(PRODUCT_FIELD)
    if not product.category:
        raise InputError(ErrorCode.VALIDATION_FAILED, CATEGORY_FIELD, NO_CATEGORY)
    if await amazon_type(uow, product) is None:
        raise InputError(ErrorCode.CATEGORY_NOT_MAPPED, CATEGORY_FIELD, NO_AMAZON_TYPE)
    account_id = await uow.marketplace_accounts.active_for_publish(Marketplace.AMAZON.value)
    if account_id is None:
        if await uow.marketplace_accounts.any_live(Marketplace.AMAZON.value):
            raise AccountNeededError("reconnect", RECONNECT)
        raise AccountNeededError("not_connected", NOT_CONNECTED)
    return await _admit(uow, principal, "product", product.id, account_id, key, now=now)


async def _admit(
    uow: TenantUnitOfWork,
    principal: Principal,
    owner: Literal["listing", "product"],
    owner_id: uuid.UUID,
    account_id: uuid.UUID,
    key: str,
    *,
    now: datetime | None,
) -> tuple[int, dict[str, Any]]:
    """The locks, the live job, the waits, the cap and the enqueue, the same for both owners."""
    await uow.job_runs.lock_entity(f"market_jobs:{principal.tenant_id}")
    await uow.job_runs.lock_entity(f"{COMPETITOR_REFRESH_ENTITY}:{owner_id}")
    kind = JobKind.BULK_IMPORT
    live = await uow.job_runs.live_for_entity(kind, COMPETITOR_REFRESH_ENTITY, owner_id)
    if live is not None:
        return 202, _accepted(live.id, live.status)
    at = now or datetime.now(UTC)
    succeeded = await uow.job_runs.last_succeeded_at(
        kind,
        COMPETITOR_REFRESH_ENTITY,
        owner_id,
        free_stops=REFRESH_STOPS,
        free_results=INCOMPLETE_RESULTS,
    )
    left = _left(succeeded, COMPETITOR_REFRESH_COOLDOWN_S, at)
    if left is not None:
        raise LimitError(COOLDOWN_LIMIT, retry_after_s=left)
    ended = await uow.job_runs.last_unsuccessful_at(
        kind,
        COMPETITOR_REFRESH_ENTITY,
        owner_id,
        stops=REFRESH_STOPS,
        results=INCOMPLETE_RESULTS,
    )
    left = _left(ended, COMPETITOR_REFRESH_FAIL_COOLDOWN_S, at)
    if left is not None:
        raise LimitError(FAIL_COOLDOWN_LIMIT, retry_after_s=left)
    if (
        await uow.job_runs.count_live_entity_type(kind, COMPETITOR_REFRESH_ENTITY)
        >= MARKET_JOBS_LIVE_PER_TENANT
    ):
        raise LimitError(MARKET_JOBS_LIMIT)
    enqueued = await uow.job_runs.enqueue(
        EnqueueSpec(
            kind=kind,
            entity_type=COMPETITOR_REFRESH_ENTITY,
            entity_id=owner_id,
            created_by=principal.user_id,
            http_key=key,
            payload={
                "op": OP,
                f"{owner}_id": str(owner_id),
                "marketplace_account_id": str(account_id),
            },
        )
    )
    if enqueued.created:
        await AuditRepository(uow.session).write(
            tenant_id=principal.tenant_id,
            actor_type="user",
            actor_user_id=principal.user_id,
            action="competitor_refresh.requested",
            entity_type=owner,
            entity_id=owner_id,
        )
    return 202, _accepted(enqueued.job.id, enqueued.job.status)


async def request_refresh(
    principal: Principal,
    listing_id: uuid.UUID,
    key: str,
    path: str,
    payload: bytes,
) -> tuple[int, dict[str, Any]]:
    """The 202 body of a competitor refresh request (module docstring)."""

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        return await admit_refresh(uow, principal, listing_id, key)

    return await idempotent(principal, key, METHOD, path, payload, handler)


async def request_product_refresh(
    principal: Principal,
    product_id: uuid.UUID,
    key: str,
    path: str,
    payload: bytes,
) -> tuple[int, dict[str, Any]]:
    """The 202 body of a request to look for products like this one (module docstring)."""

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        return await admit_product_refresh(uow, principal, product_id, key)

    return await idempotent(principal, key, METHOD, path, payload, handler)


def _currency() -> str:
    """The currency the refresh compared in (a price in another one is never compared)."""
    return snapshot_currency(Marketplace.AMAZON.value) or "INR"


def _amount(value: object) -> MarketAmount | None:
    if not isinstance(value, Mapping):
        return None
    try:
        return MarketAmount(value.get("amount"), value.get("currency"))  # type: ignore[arg-type]
    except ValueError:
        return None


async def _product_price(uow: TenantUnitOfWork, listing: Any, sku: str) -> OwnPrice | None:
    """The selling price of the product of the item the set was made for (`sku`), else of the
    listing's product, in the marketplace's snapshot currency; None with no such item or price."""
    entries = await uow.listing_items.for_listing(listing.id)
    anchor = next((entry for entry in entries if entry.seller_sku == sku), None)
    if anchor is None:
        return None
    for product_id in dict.fromkeys((anchor.product_id, listing.product_id)):
        found = saved_price(
            await uow.products.get_by_id(product_id), snapshot_currency(listing.marketplace)
        )
        if found is not None:
            return found
    return None


def _source(source: str, at: datetime) -> dict[str, Any]:
    return {"source": source, "at": at}


def _own(row: Any, saved: OwnPrice | None) -> tuple[MarketAmount | None, dict[str, Any] | None]:
    """The own price of the set and its source: the stored own item's, else `saved` (the
    product's price now). The kept source counts only for the very price it was kept with."""
    if not isinstance(row.own, Mapping):
        return (None, None) if saved is None else (saved.price, _source(saved.source, saved.at))
    price, kept = _amount(row.own.get("price")), read_own_price(row.own_price)
    if price is None or kept is None or kept.price != price:
        return price, None
    return price, _source(kept.source, kept.at)


def _money(value: MarketAmount) -> dict[str, str]:
    return {"amount": value.amount, "currency": value.currency}


def _range(found: PriceRange) -> dict[str, Any]:
    return {"min": _money(found.min), "median": _money(found.median), "max": _money(found.max)}


def _set(row: Any, saved: OwnPrice | None, currency: str, side: OwnSide | None) -> dict[str, Any]:
    """The answer of a stored set, its range and price position recomputed as the refresh
    computed them (module docstring): none when the pricing role is missing, and no position with
    no own price. `saved` is the own price of a set with no stored `own`, `side` the seller's product
    for the insights. Never changes the row."""
    own, own_source = _own(row, saved)
    items = [i for i in (row.items or []) if isinstance(i, Mapping)]
    prices = [_amount(i.get("price")) for i in items]
    spread = position = None
    if row.pricing != "role_missing":
        spread = price_range(prices, currency=currency)
        position = price_position(own, prices, currency=currency)[0]
    reasons = list(row.cannot_measure or [])
    if position is not None and row.own is None:
        # the refresh listed `price` because it stored no own item; the product's price is placed
        reasons = [reason for reason in reasons if reason != "price"]
    facts = _source(FROM_CATALOG, row.fetched_at)
    read = _source(FROM_PRICE_READ, row.fetched_at)
    return {
        "id": row.id,
        "fetched_at": row.fetched_at,
        "anchor_asin": row.anchor_asin,
        "query": list(row.query or []),
        "own": (
            {**row.own, "facts_source": facts, "price_source": own_source}
            if isinstance(row.own, Mapping)
            else None
        ),
        "items": [
            {**i, "facts_source": facts, "price_source": read if i.get("price") else None}
            for i in items
        ],
        "pricing": row.pricing,
        "partial": bool(row.partial),
        "price_range": None if spread is None else _range(spread),
        "price_position": (
            None
            if position is None or own is None
            else {
                **_range(position),
                "own": position.own,
                "own_price": _money(own),
                "own_source": own_source,
            }
        ),
        "cannot_measure": reasons,
        "insights": (
            None
            if side is None
            else insights(
                found_items(items),
                side,
                Prices(
                    each={i["asin"]: p for i, p in zip(items, prices, strict=True) if p},
                    spread=spread,
                    own=own,
                    own_source=own_source,
                ),
                read_at=row.fetched_at,
            )
        ),
    }


def _last_refresh(job: Any) -> dict[str, Any] | None:
    if job is None:
        return None
    stopped = (job.result_json or {}).get("stopped") if job.status == "succeeded" else None
    return {
        "job_id": job.id,
        "status": job.status,
        "stopped": stopped if stopped in REFRESH_STOPS else None,
        "finished_at": job.finished_at,
    }


async def competitors_view(uow: TenantUnitOfWork, listing_id: uuid.UUID) -> dict[str, Any]:
    listing = await uow.listings.get(listing_id)
    if listing is None:
        raise NotFoundError(FIELD)
    if listing.marketplace != Marketplace.AMAZON.value:
        return {
            "listing_id": listing.id,
            "comparables": None,
            "cannot_measure": ["marketplace_unsupported"],
        }
    found = await uow.comparables.latest(listing.id)
    newest = await uow.job_runs.newest_for_entity(
        JobKind.BULK_IMPORT, COMPETITOR_REFRESH_ENTITY, listing.id
    )
    saved = (
        await _product_price(uow, listing, found.anchor_sku)
        if found is not None
        and found.own is None
        and found.anchor_asin is None  # on Amazon its price can differ from the product's
        and found.pricing != "role_missing"
        else None
    )
    side = await listing_side(uow, listing) if found is not None and found.items else None
    return {
        "listing_id": listing.id,
        "comparables": None if found is None else _set(found, saved, _currency(), side),
        "cannot_measure": [],
        "last_refresh": _last_refresh(newest),
    }


async def product_research_view(uow: TenantUnitOfWork, product_id: uuid.UUID) -> dict[str, Any]:
    product = await research_owner(uow, product_id)
    if product is None:
        raise NotFoundError(PRODUCT_FIELD)
    found = await uow.comparables.latest_for_product(product.id)
    newest = await uow.job_runs.newest_for_entity(
        JobKind.BULK_IMPORT, COMPETITOR_REFRESH_ENTITY, product.id
    )
    comparables = None
    if found is not None:
        saved = await product_price(uow, product)
        side = await product_side(uow, product.id) if found.items else None
        comparables = _set(found, saved, _currency(), side)
        if saved is not None:
            # the job always lists `price` (it stores no own item); the product has one now
            comparables["cannot_measure"] = [
                reason for reason in comparables["cannot_measure"] if reason != "price"
            ]
    return {
        "product_id": product.id,
        "comparables": comparables,
        "cannot_measure": [] if await amazon_type(uow, product) else ["product_type"],
        "last_refresh": _last_refresh(newest),
    }


async def product_research_get(principal: Principal, product_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        return await product_research_view(uow, product_id)


async def competitors_get(principal: Principal, listing_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        return await competitors_view(uow, listing_id)
