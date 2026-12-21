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
  (`REFRESH_STOPS`: the switch was off, or the listing had no item) does not start it;
- the failure cooldown: a refresh that failed, or stopped before reading, within
  `COMPETITOR_REFRESH_FAIL_COOLDOWN_S` is 429 with the seconds left;
- the tenant cap: `MARKET_JOBS_LIVE_PER_TENANT` live refreshes across the tenant's listings is
  429 with the default `Retry-After`;
- else one `bulk_import` job about the `competitor_refresh` (entity = the listing; the job's
  `listing_id` stays NULL, D5) under the platform-wide `market_read` lock (`lock_for`, through
  the repository's default), and an audit row.

`competitors_get(principal, listing_id)`: the listing's newest stored set (`CompetitorsOut`), or
`comparables: null` before the first refresh. A listing not on Amazon reads `comparables: null`
with `cannot_measure: [marketplace_unsupported]`. The price position is never stored: it is
recomputed here from the stored `own` and `items`, as the refresh did (none when the pricing role
is missing).

The values are the Q13 defaults (owner delegation 18 Dec), held as named constants. Q13 must be
signed off before `COMPETITORS_ENABLED` leaves false. The switches (`LISTING_HEALTH_ENABLED` and
`COMPETITORS_ENABLED` for the caller's tenant) are checked by the router through `v2_feature_on`
before this runs: off is 501 with no job and no audit. Nothing here reads a marketplace.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind, Marketplace
from mkos_schemas.jobs import JobAccepted

from app.adapters.market import MarketAmount
from app.core.errors import ConflictError, InputError, LimitError, NotFoundError
from app.core.rbac import Principal
from app.repositories.identity import AuditRepository
from app.repositories.jobs import EnqueueSpec
from app.repositories.uow import TenantUnitOfWork, repositories_on, tenant_uow
from app.services.idempotency import idempotent
from app.services.market_data.comparables import price_position

__all__ = [
    "COMPETITOR_REFRESH_COOLDOWN_S",
    "COMPETITOR_REFRESH_ENTITY",
    "COMPETITOR_REFRESH_FAIL_COOLDOWN_S",
    "COOLDOWN_LIMIT",
    "FAIL_COOLDOWN_LIMIT",
    "MARKET_JOBS_LIMIT",
    "MARKET_JOBS_LIVE_PER_TENANT",
    "REFRESH_STOPS",
    "competitors_get",
    "competitors_view",
    "request_refresh",
]

METHOD: Final = "POST"
FIELD: Final = "listing_id"
# the 0042 entity type of the refresh job (pinned equal to app.workers.policy's by test)
COMPETITOR_REFRESH_ENTITY: Final = "competitor_refresh"
OP: Final = "competitor_refresh"

# Q13 defaults (owner delegation 18 Dec; old v2-6 drafts). Pending Q13 sign-off before
# COMPETITORS_ENABLED leaves false.
COMPETITOR_REFRESH_COOLDOWN_S: Final = 6 * 3600  # after a refresh that succeeded
COMPETITOR_REFRESH_FAIL_COOLDOWN_S: Final = 15 * 60  # after one that failed or stopped
MARKET_JOBS_LIVE_PER_TENANT: Final = 3  # live refreshes across one tenant's listings

# the `stopped` reasons of the refresh body (`app.workers.market_data.Stopped`, pinned by test):
# it read nothing, so they never start the 6 h cooldown, only the short one
REFRESH_STOPS: Final = ("no_item", "switch_off")

COOLDOWN_LIMIT: Final = "competitor_refresh_cooldown"
FAIL_COOLDOWN_LIMIT: Final = "competitor_refresh_fail_cooldown"
MARKET_JOBS_LIMIT: Final = "market_jobs_live_per_tenant"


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
    await uow.job_runs.lock_entity(f"market_jobs:{principal.tenant_id}")
    await uow.job_runs.lock_entity(f"{COMPETITOR_REFRESH_ENTITY}:{listing_id}")
    kind = JobKind.BULK_IMPORT
    live = await uow.job_runs.live_for_entity(kind, COMPETITOR_REFRESH_ENTITY, listing_id)
    if live is not None:
        return 202, _accepted(live.id, live.status)
    at = now or datetime.now(UTC)
    succeeded = await uow.job_runs.last_succeeded_at(
        kind, COMPETITOR_REFRESH_ENTITY, listing_id, free_stops=REFRESH_STOPS
    )
    left = _left(succeeded, COMPETITOR_REFRESH_COOLDOWN_S, at)
    if left is not None:
        raise LimitError(COOLDOWN_LIMIT, retry_after_s=left)
    ended = await uow.job_runs.last_unsuccessful_at(
        kind, COMPETITOR_REFRESH_ENTITY, listing_id, stops=REFRESH_STOPS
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
            entity_id=listing_id,
            created_by=principal.user_id,
            http_key=key,
            payload={
                "op": OP,
                "listing_id": str(listing_id),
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
            entity_type="listing",
            entity_id=listing_id,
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


def _amount(value: object) -> MarketAmount | None:
    if not isinstance(value, Mapping):
        return None
    try:
        return MarketAmount(value.get("amount"), value.get("currency"))  # type: ignore[arg-type]
    except ValueError:
        return None


def _position(row: Any) -> dict[str, Any] | None:
    """The stored set's price position, recomputed as the refresh computed it (module
    docstring): none when the pricing role is missing or no own price is stored."""
    if row.pricing == "role_missing" or not isinstance(row.own, Mapping):
        return None
    own = _amount(row.own.get("price"))
    if own is None:
        return None
    items = [i for i in (row.items or []) if isinstance(i, Mapping)]
    found, _ = price_position(own, [_amount(i.get("price")) for i in items], currency=own.currency)
    if found is None:
        return None
    return {
        "min": {"amount": found.min.amount, "currency": found.min.currency},
        "median": {"amount": found.median.amount, "currency": found.median.currency},
        "max": {"amount": found.max.amount, "currency": found.max.currency},
        "own": found.own,
    }


def _set(row: Any) -> dict[str, Any]:
    return {
        "id": row.id,
        "fetched_at": row.fetched_at,
        "anchor_asin": row.anchor_asin,
        "query": list(row.query or []),
        "own": row.own,
        "items": list(row.items or []),
        "pricing": row.pricing,
        "partial": bool(row.partial),
        "price_position": _position(row),
        "cannot_measure": list(row.cannot_measure or []),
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
    return {
        "listing_id": listing.id,
        "comparables": None if found is None else _set(found),
        "cannot_measure": [],
    }


async def competitors_get(principal: Principal, listing_id: uuid.UUID) -> dict[str, Any]:
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        return await competitors_view(uow, listing_id)
