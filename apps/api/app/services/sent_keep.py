"""Keep the marketplace's version (v2 week 2 T66).

The seller accepts chosen differences between what was sent and what the marketplace shows. Nothing
is sent, no version is written and the seller's own text stays as it is. In one transaction, under
the listing's lock (`services.sent_answer`):

1. each difference is recorded (`services.sent_kept`) and audited as `listing_issue.kept`, with its
   field; one that is kept already is not written again;
2. an open alert that tells kept differences only ends (`sent_alerts.end_kept`).

The answer is about this value: another value on the marketplace is told again, and so is this one
once the field was sent again. A reviewer or an owner decides it, as for a dismissed warning
(`listing_issues_guard`). A field that waits to be sent again (`sent_resend`) is refused: the two
answers say the opposite, and that one was asked for first. The price is not kept here: no alert of
this kind tells it.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.codes import ErrorCode

from app.core.errors import ConflictError
from app.core.logging import get_logger
from app.repositories.uow import TenantUnitOfWork, repositories_on
from app.services.monitoring.inbox import ListingRef
from app.services.sent_alerts import end_kept
from app.services.sent_answer import (
    Compared,
    Difference,
    SentRefusedError,
    compare,
    hold,
    lock,
    pick,
)
from app.services.sent_check import sendable_paths
from app.services.sent_kept import can_keep, kept_at, kept_issue, with_kept

if TYPE_CHECKING:
    from app.core.rbac import Principal
    from app.db.models.listings import Listing

log = get_logger(__name__)
__all__ = ["accept_keep"]

ACTION: Final = "listing_issue.kept"
NOTE: Final = (
    "Your own text in Kuinn is not changed. When you publish the whole listing again, your text"
    " goes out and replaces what the marketplace shows."
)
NO_KEEP: Final = "The price is not kept here. Change it on the product, then publish the listing."


GOING: Final = (
    "Your own version of this field waits to be sent again. Reject that or edit the listing first,"
    " then keep the marketplace's version."
)
ON_ITS_WAY: Final = frozenset({"waiting_for_approval", "approved", "sending", "not_sent"})


async def _record(
    uow: TenantUnitOfWork, principal: Principal, listing: Listing, one: Difference
) -> None:
    ref = ListingRef(listing.id, str(listing.marketplace))
    row, _created = await uow.listing_issues.upsert_open(kept_issue(ref, one.sku, one.field))
    done = await uow.listing_issues.dismiss(row.id, principal.user_id)
    if done is None:  # unreachable: the row was opened in this transaction, as a warning
        raise ConflictError(ErrorCode.INVALID_STATUS_TRANSITION, "listing_issues")
    await uow.audit.write(
        tenant_id=principal.tenant_id,
        actor_type="user",
        actor_user_id=principal.user_id,
        action=ACTION,
        entity_type="listing_issue",
        entity_id=done.id,
        after=json.dumps({"status": done.status, "resolution": done.resolution}),
        reason=f"{one.field.field} of {one.sku}"[:500],
    )


async def keep(
    uow: TenantUnitOfWork,
    principal: Principal,
    listing_id: uuid.UUID,
    seen: Compared,
    ids: Sequence[str],
) -> dict[str, Any]:
    listing = await lock(uow, listing_id)
    now = await hold(uow, listing, seen)
    chosen = pick(seen, ids)
    if not all(can_keep(one.field) for one in chosen.values()):
        raise SentRefusedError("price", NO_KEEP)
    if now.resend is not None and now.resend.state in ON_ITS_WAY:
        for one in chosen.values():
            going = now.resend.only.get(one.sku, ())
            if set(sendable_paths(one.field, seen.items[one.sku])).intersection(going):
                raise SentRefusedError("resend_waiting", GOING)
    new = [
        one
        for one in chosen.values()
        if kept_at(one.field, one.sku, seen.items[one.sku], now.kept) is None
    ]
    for one in new:
        await _record(uow, principal, listing, one)
    kept = with_kept(now.kept, [(o.sku, o.field) for o in new], await uow.job_runs.db_now())
    reads = {sku: read for sku, read in now.reads.items() if sku not in now.parents}
    closed = await end_kept(uow, listing, last=now.last, items=seen.items, reads=reads, kept=kept)
    log.info("sent.kept", listing_id=str(listing.id), kept=len(new), alerts_closed=closed)
    return {
        "listing_id": str(listing.id),
        "difference_ids": list(chosen),
        "alerts_closed": closed,
        "note": NOTE,
    }


async def accept_keep(
    principal: Principal, key: str, path: str, listing_id: uuid.UUID, ids: Sequence[str]
) -> dict[str, Any]:
    """The route's idempotent transaction: 200, stored under the key."""
    from app.services.idempotency import idempotent

    wanted = list(dict.fromkeys(ids))
    seen = await compare(principal, listing_id)

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        return 200, await keep(uow, principal, listing_id, seen, wanted)

    payload = json.dumps({"difference_ids": sorted(wanted)}, sort_keys=True).encode()
    _status, stored = await idempotent(principal, key, "POST", path, payload, handler)
    return stored
