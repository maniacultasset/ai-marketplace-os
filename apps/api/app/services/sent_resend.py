"""Send my version again (v2 week 2 T66).

The marketplace does not show what the seller sent. The seller asks for chosen fields of the last
sent version to go out again. **This sends nothing**: it writes a copy of that version, and the copy
goes the way of every version, `POST /listings/approve` by a person who may approve, then
`POST /listings/publish`. A new version is needed for that: one version is approved and sent once.

**What the copy is.** The content of the published version, never a newer edit and never an older
version, marked with the chosen fields of the chosen items (`publish_rules.resend_marks` in its
`changed_paths`). The job sends these fields only, never the price. The person who asks is the
copy's editor, so the rules on approving one's own work hold.

**Refused**, each with its own sentence (`sent_answer.SentRefusedError`), in this order:
- the listing is archived, paused, being written or sent, or a fix of it is open: the codes of an
  edit;
- another send again waits with other fields (`resend_waiting`), or one that did not go through
  waits for its retry (`resend_not_sent`);
- the current version is not the published one: an edit waits (`unsent_change`), or the listing is
  not published now (`not_published`);
- the marketplace still works on it (`in_review`);
- the comparison moved since the seller saw it: `STALE_VERSION`;
- a chosen difference cannot be sent alone (`not_sendable`): the price, or a value Kuinn cannot name
  a field for;
- `services.resend_gate`, which the publish asks again;
- today's checks would stop the copy: 422, and nothing is kept, so a live listing is never moved to
  `blocked` by this.

**Once.** Everything happens under the listing's lock in the idempotency transaction. The same
request again, from another tab too, answers with the copy that waits. After a send the ids of the
differences are other ones.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.codes import ErrorCode

from app.core.errors import ConflictError, InputError
from app.core.logging import get_logger
from app.repositories.uow import TenantUnitOfWork, repositories_on
from app.services.generation_context import previous_listing
from app.services.listing_edit import save_edit
from app.services.publish_rules import resend_marks
from app.services.resend_gate import IN_REVIEW, UNSENT, require_sendable
from app.services.sent_answer import (
    Compared,
    Difference,
    SentRefusedError,
    compare,
    hold,
    lock,
    pick,
)
from app.services.sent_check import resend_of, sendable_paths, settling

if TYPE_CHECKING:
    from app.core.rbac import Principal
    from app.db.models.listings import Listing

log = get_logger(__name__)
__all__ = ["accept_resend"]

ACTION: Final = "listing.resend_requested"
NOTE: Final = (
    "Nothing is sent yet. Once a reviewer or an owner has approved it and it is published, only"
    " these fields go out, as you last sent them. The price is not sent."
)
WAITING: Final = (
    "Another send of this listing already waits, with other fields. Publish it or reject it first."
)
NOT_SENT: Final = (
    "The last try to send this version again did not go through. Open the listing and publish it"
    " again, or edit it."
)
NOT_PUBLISHED: Final = "This listing is not published now. Open it and solve that first."
NOT_SENDABLE: Final = (
    "Kuinn cannot send this field alone. Edit the listing, then approve and publish it. For a price,"
    " change it on the product."
)
BLOCKED: Final = (
    "Today's checks stop this version, so it cannot be sent again as it is. Edit the listing, then"
    " approve and publish it."
)
BUSY: Final = frozenset({"generating", "publishing"})
BEFORE_THE_SEND: Final = frozenset({"waiting_for_approval", "approved"})


def _only(seen: Compared, chosen: dict[str, Difference]) -> dict[str, tuple[str, ...]]:
    """The chosen fields by item, as the paths a PATCH names."""
    out: dict[str, set[str]] = {}
    for one in chosen.values():
        paths = sendable_paths(one.field, seen.items[one.sku])
        if not paths:
            raise SentRefusedError("not_sendable", NOT_SENDABLE)
        out.setdefault(one.sku, set()).update(paths)
    return {sku: tuple(sorted(paths)) for sku, paths in sorted(out.items())}


def _answer(
    listing: Any, version_id: uuid.UUID, status: str, chosen: dict[str, Difference]
) -> dict[str, Any]:
    return {
        "listing_id": str(listing.id),
        "listing_version_id": str(version_id),
        "status": status,
        "fields": [
            {
                "seller_sku": one.sku,
                "field": one.field.field,
                "label": one.field.label,
                "difference_id": name,
            }
            for name, one in chosen.items()
        ],
        "price_sent": False,
        "note": NOTE,
    }


def _open_gate(listing: Listing) -> None:
    if listing.paused_at is not None:
        raise ConflictError(ErrorCode.LISTING_PAUSED, "listings")
    if listing.status in BUSY:
        raise ConflictError(ErrorCode.LISTING_BUSY, "listings")


async def request(
    uow: TenantUnitOfWork,
    principal: Principal,
    listing_id: uuid.UUID,
    version_id: uuid.UUID,
    seen: Compared,
    ids: Sequence[str],
) -> dict[str, Any]:
    listing = await lock(uow, listing_id)
    _open_gate(listing)
    current = await uow.listing_versions.current(listing)
    waiting = resend_of(listing, current)
    base = (
        None
        if listing.published_version_id is None
        else await uow.listing_versions.get(listing.id, listing.published_version_id)
    )
    if waiting is None and current is not None and base is not None and current.id != base.id:
        raise SentRefusedError("unsent_change", UNSENT)
    if waiting is not None and waiting.state == "not_sent":
        raise SentRefusedError("resend_not_sent", NOT_SENT)
    if (
        current is None
        or base is None
        or (waiting is None and listing.status != "published")
        or listing.marketplace_account_id is None
    ):
        raise SentRefusedError("not_published", NOT_PUBLISHED)
    if settling(listing):
        raise SentRefusedError("in_review", IN_REVIEW)
    await hold(uow, listing, seen)
    if version_id != base.id:
        raise ConflictError(ErrorCode.STALE_VERSION, "listing_versions")
    chosen = pick(seen, ids)
    only = _only(seen, chosen)
    if waiting is not None and waiting.state in BEFORE_THE_SEND:
        if waiting.only != only:
            raise SentRefusedError("resend_waiting", WAITING)
        return _answer(listing, waiting.version_id, listing.status, chosen)
    if await uow.optimization_versions.open_for_listing(listing.id) is not None:
        raise ConflictError(ErrorCode.LISTING_BUSY, "optimization_versions")
    await require_sendable(uow, listing, only)

    content = previous_listing(listing, base)
    if content is None:
        raise SentRefusedError("not_published", NOT_PUBLISHED)
    await save_edit(
        uow,
        principal,
        listing,
        current,
        content,
        resend_marks(only),
        action=ACTION,
        reason_text=", ".join(f"{o.field.field} of {o.sku}" for o in chosen.values())[:500],
    )
    moved = await uow.listings.get(listing.id)
    if moved is None or moved.current_version_id is None or moved.status == "blocked":
        raise InputError(ErrorCode.VALIDATION_FAILED, "listing", BLOCKED)
    log.info(
        "sent.resend_requested",
        listing_id=str(listing.id),
        version_id=str(moved.current_version_id),
        fields=len(chosen),
    )
    return _answer(listing, moved.current_version_id, moved.status, chosen)


async def accept_resend(
    principal: Principal,
    key: str,
    path: str,
    listing_id: uuid.UUID,
    version_id: uuid.UUID,
    ids: Sequence[str],
) -> dict[str, Any]:
    """The route's idempotent transaction: 200, stored under the key. A refusal keeps nothing."""
    from app.services.idempotency import idempotent

    wanted = list(dict.fromkeys(ids))
    seen = await compare(principal, listing_id)

    async def handler(session: Any) -> tuple[int, dict[str, Any]]:
        uow = repositories_on(session, principal.tenant_id)
        return 200, await request(uow, principal, listing_id, version_id, seen, wanted)

    payload = json.dumps(
        {"listing_version_id": str(version_id), "difference_ids": sorted(wanted)}, sort_keys=True
    ).encode()
    _status, stored = await idempotent(principal, key, "POST", path, payload, handler)
    return stored
