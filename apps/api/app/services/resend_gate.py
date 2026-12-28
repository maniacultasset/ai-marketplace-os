"""May the last sent version be sent again now? (V2 week 2 T66)

One rule for both moments: `services.sent_resend` asks it before it makes the copy, `services.publish`
asks it again before the approved copy goes out, since days can pass between the two. It reads
stored rows only. Each refusal is `sent_answer.SentRefusedError`: its own sentence with the next
step, and its cause in `loc`. In order:

1. `unsent_change`: the version the marketplace took last is not the published one, so another
   version is on its way or was changed;
2. `in_review`: the marketplace still works on the last send;
3. `not_read`: Kuinn has not read the item since;
4. `stopped`: the newest read, or a newer answer, says that the item is gone, hidden or cannot be
   bought. Text does not solve that. An item that is only out of stock cannot be bought either: the
   person looks first;
5. `product_changed`: a detail of the product changed since any of the sends that count, so the same
   text could carry it. A brought-in listing whose fields are all text carries none.

Once the copy itself was tried, 1 to 3 speak of that try and are left to the publish rules (attempts
and their reason); 4 and 5 are asked again.
"""

from __future__ import annotations

import uuid
from collections.abc import Collection
from typing import TYPE_CHECKING, Final

from app.adapters.registry import snapshot_enforced, snapshot_stock
from app.core.resolved_facts import listing_facts_digest
from app.services.issue_kind import GONE, HIDDEN, NOT_FOR_SALE, row_kind
from app.services.listing_answer import PUT_AWAY_CODES
from app.services.listing_health.adopt import is_adopted
from app.services.monitoring.events import BUYABLE, hidden
from app.services.monitoring.inbox import MONITOR_SOURCE, STOPS, sku_from_key
from app.services.sent_answer import SentRefusedError
from app.services.sent_check import COMPARED, LastSend, last_send, settling

if TYPE_CHECKING:
    from app.db.models.listings import Listing
    from app.repositories.uow import TenantUnitOfWork

__all__ = ["require_sendable"]

UNSENT: Final = "You have a change that is not sent. Approve and publish it, or edit it."
IN_REVIEW: Final = (
    "The marketplace is still checking what was sent. Wait until it is done, then open this page"
    " again."
)
NOT_READ: Final = (
    "Kuinn has not read this listing since it was last sent. Wait for the next daily read, then"
    " open this page again."
)
STOPPED: Final = (
    "The marketplace does not show or sell this item now. Solve that in your seller account first,"
    " then send your version again."
)
PRODUCT_CHANGED: Final = (
    "The product details changed since this listing was last sent. Edit the listing, then approve"
    " and publish it."
)
_STOP_KINDS: Final = frozenset({GONE, HIDDEN, NOT_FOR_SALE})
_GONE_STATES: Final = frozenset({"removed", "rejected", "inactive"})
_TEXT: Final = ("content.", "keywords.")


async def _stopped(
    uow: TenantUnitOfWork, listing: Listing, skus: Collection[str], *, tried: bool
) -> bool:
    if not tried and listing.marketplace_state in _GONE_STATES:
        return True
    account = listing.marketplace_account_id
    items = await uow.listing_items.for_listing(listing.id)
    if account is None or any(
        i.marketplace_state == "removed" for i in items if i.seller_sku in skus
    ):
        return True
    sides = await uow.listing_snapshots.latest_sides_of(
        [account], sorted(skus), stock_of=snapshot_stock, enforced_of=snapshot_enforced
    )
    for sku in skus:
        side = sides.get((account, sku))
        if (
            side is None
            or hidden(side)
            or BUYABLE not in side.statuses
            or any(action in (side.enforced or {}) for action in STOPS)
        ):
            return True
    for row in await uow.listing_issues.newest_of_codes(
        [listing.id], MONITOR_SOURCE, [code.value for code in PUT_AWAY_CODES]
    ):
        about = sku_from_key(row.dedupe_key)
        if row_kind(row) not in _STOP_KINDS or (about is not None and about not in skus):
            continue
        read = None if about is None else sides.get((account, about))
        # put away by the seller: it counts while no newer read showed the item
        if row.status == "open" or (
            row.status == "dismissed" and (read is None or row.last_seen_at >= read.created_at)
        ):
            return True
    return False


async def _product_changed(
    uow: TenantUnitOfWork, listing: Listing, last: LastSend, paths: Collection[str]
) -> bool:
    if all(p.startswith(_TEXT) for p in paths) and await is_adopted(uow, listing.id):
        return False
    family = await uow.product_facts.resolve_family(listing.product_id)
    if family is None:
        return True
    today = listing_facts_digest(*family)
    sent = await uow.submissions.facts_digests([s.id for s in last.used])
    return any(sent.get(s.id) != today for s in last.used)


async def require_sendable(
    uow: TenantUnitOfWork,
    listing: Listing,
    only: dict[str, tuple[str, ...]],
    *,
    copy_id: uuid.UUID | None = None,
) -> None:
    """Refuse a send again of `only` (seller SKU -> field paths) that must not go out now.
    `copy_id`: the copy that is about to be sent."""
    sends = (await uow.submissions.sends_of([listing.id])).get(listing.id, [])
    tried = any(s.version_id == copy_id for s in sends)
    before = [s for s in sends if s.version_id != copy_id]
    last = last_send(before)
    newest = last.used[-1] if last.used else None
    # a try the marketplace took in part makes the copy the published version
    published = {None if newest is None else newest.version_id, copy_id if tried else None}
    if (
        last.state != COMPARED
        or listing.published_version_id is None
        or listing.published_version_id not in published
    ):
        raise SentRefusedError("unsent_change", UNSENT)
    if not tried:
        if settling(listing):
            raise SentRefusedError("in_review", IN_REVIEW)
        account = listing.marketplace_account_id
        reads = (
            {}
            if account is None or last.at is None
            else await uow.listing_snapshots.reads_after(account, sorted(only), after=last.at)
        )
        if set(only) - reads.keys():
            raise SentRefusedError("not_read", NOT_READ)
    if await _stopped(uow, listing, set(only), tried=tried):
        raise SentRefusedError("stopped", STOPPED)
    if await _product_changed(uow, listing, last, {p for paths in only.values() for p in paths}):
        raise SentRefusedError("product_changed", PRODUCT_CHANGED)
