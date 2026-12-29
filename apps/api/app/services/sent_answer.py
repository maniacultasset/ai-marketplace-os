"""What both answers to a difference share (v2 week 2 T66: `sent_keep`, `sent_resend`).

The comparison needs the record of the send from the object store, so it is worked out before the
transaction (`compare`) and checked again under the listing's lock (`hold`): another send or another
read since is 409 `STALE_VERSION`, and nothing is written. The seller names the differences by their
ids (`sent_check.difference_id`): an id that is no difference (any more) is stale in the same way.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.codes import ErrorCode

from app.adapters.snapshots import SentField
from app.core.errors import ConflictError, NotFoundError
from app.repositories.uow import tenant_uow
from app.services.sent_check import (
    COMPARED,
    LISTING_ID,
    PROBLEMS,
    Gathered,
    Items,
    difference_id,
    fields_of,
    gather,
    settle_items,
)

if TYPE_CHECKING:
    from app.core.rbac import Principal
    from app.db.models.listings import Listing
    from app.repositories.uow import TenantUnitOfWork

__all__ = ["Compared", "Difference", "SentRefusedError", "compare", "hold", "pick"]

NOT_COMPARED: Final = (
    "Kuinn has no finished comparison of this listing now. Wait for the next daily read, then open"
    " this page again."
)


class SentRefusedError(ConflictError):
    """An answer that cannot be taken: 409 `INVALID_STATUS_TRANSITION` with `message`, and `loc`
    naming the cause, since the code has others."""

    def __init__(self, cause: str, message: str) -> None:
        super().__init__(ErrorCode.INVALID_STATUS_TRANSITION, f"sent_{cause}")
        self.cause = cause
        self.message = message
        self.loc = ("listing", cause)


@dataclass(frozen=True, slots=True)
class Difference:
    sku: str
    field: SentField


@dataclass(frozen=True, slots=True)
class Compared:
    found: Gathered
    state: str
    items: Items
    by_id: dict[str, Difference]


async def compare(principal: Principal, listing_id: uuid.UUID) -> Compared:
    """The comparison as the screen shows it, with each difference by its id. 404 for a listing
    that is not the caller's."""
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        listing = await uow.listings.get(listing_id)
        if listing is None:
            raise NotFoundError(LISTING_ID)
        found = await gather(uow, listing)
    state, items = await settle_items(found)
    by_id = {
        difference_id(found.last, sku, one): Difference(sku, one)
        for sku, fields in fields_of(found, items).items()
        for one in fields
        if one.result in PROBLEMS
    }
    return Compared(found, state, items, by_id)


def _stands_on(found: Gathered) -> tuple[Any, ...]:
    sends = tuple(s.id for s in found.last.used)
    return found.last.state, sends, {sku: read.id for sku, read in found.reads.items()}


async def lock(uow: TenantUnitOfWork, listing_id: uuid.UUID) -> Listing:
    listing = await uow.listings.get_for_update(listing_id)
    if listing is None:
        raise NotFoundError(LISTING_ID)
    if listing.archived_at is not None:
        raise ConflictError(ErrorCode.LISTING_ARCHIVED, "listings")
    return listing


async def hold(uow: TenantUnitOfWork, listing: Listing, seen: Compared) -> Gathered:
    """What `seen` stands on, read again under the lock of `listing`."""
    now = await gather(uow, listing)
    if _stands_on(now) != _stands_on(seen.found):
        raise ConflictError(ErrorCode.STALE_VERSION, "listing_submissions")
    if seen.state != COMPARED or now.state != COMPARED:
        raise SentRefusedError("not_compared", NOT_COMPARED)
    return now


def pick(seen: Compared, ids: Sequence[str]) -> dict[str, Difference]:
    """The differences `ids` name, in their order."""
    try:
        return {one: seen.by_id[one] for one in ids}
    except KeyError:
        raise ConflictError(ErrorCode.STALE_VERSION, "listing_submissions") from None
