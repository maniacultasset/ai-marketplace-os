"""Does the marketplace show what the open update of a listing on sale carried?

The item was buyable before the update too, so a buyable read alone confirms nothing. The status
sync asks here when the read brought the stored values with it and the listing was live before:
`open_update` in its first transaction, `look` between the two (the record of the send is in the
object store), and `apply_sync` settles the send by the answer.

- Only what this send carried counts, from its own record: a value the update left as the
  marketplace has it is no part of it.
- A field counts when an alert would tell it (`SentField.alertable`) and the seller has not kept
  what is shown. A field the marketplace writes in its own way never ends, so it never counts.
- The price and the MRP have no alert and cannot be kept: they count for `ALERT_AFTER` only.
- The main item of a family is not sold, and no alert tells it: it does not count.
- With no record, or no stored value of an item, nothing can be compared: the read confirms the send
  as it always did. A store that is down is another thing: the send waits for the next read.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.codes import ErrorCode

from app.services.monitoring.inbox import MONITOR_SOURCE
from app.services.sent_check import ALERT_AFTER, HALVES, PROBLEMS, judge, load_sent
from app.services.sent_kept import Kept, kept_at, kept_of

if TYPE_CHECKING:
    from app.adapters.snapshots import SentField, SnapshotRead
    from app.db.models.listings import Listing
    from app.repositories.uow import TenantUnitOfWork
    from app.services.status_sync import ItemRead

UPDATES: Final = frozenset({"update", "patch"})


@dataclass(frozen=True, slots=True)
class OpenUpdate:
    """The accepted update of a listing that was live before, as the read finds it."""

    id: uuid.UUID
    payload_key: str
    at: datetime
    """When the marketplace took it; `now` is the same clock."""
    now: datetime
    kept: Kept


@dataclass(frozen=True, slots=True)
class UpdateLook:
    """What one read says of the update that was open when it was made."""

    submission_id: uuid.UUID | None = None
    shown: bool | None = None
    """None: there was none, or nothing to compare."""


def is_open_update(listing: Listing, row: Any) -> bool:
    """`row`: the open submission of the listing, if any."""
    return (
        row is not None
        and row.outcome == "accepted"
        and row.operation in UPDATES
        and listing.live_confirmed_at is not None
    )


def waits(listing: Listing, row: Any, look: UpdateLook | None) -> bool:
    """Must the open send stay open after this read? Also when it is another one than the read was
    compared with: that read says nothing of it. `look` None: this read compares nothing."""
    if look is None or not is_open_update(listing, row):
        return False
    return row.id != look.submission_id or look.shown is False


async def open_update(uow: TenantUnitOfWork, listing: Listing) -> OpenUpdate | None:
    if listing.live_confirmed_at is None:
        return None
    row = await uow.submissions.open_for_listing(listing.id)
    if row is None or not is_open_update(listing, row):
        return None
    if row.payload_storage_key is None or row.responded_at is None:
        return None
    kept = await uow.listing_issues.newest_of_codes(
        [listing.id], MONITOR_SOURCE, [ErrorCode.CONTENT_DRIFT.value]
    )
    return OpenUpdate(
        row.id,
        row.payload_storage_key,
        row.responded_at,
        await uow.job_runs.db_now(),
        kept_of(kept),
    )


async def look(marketplace: str, update: OpenUpdate | None, reads: Sequence[ItemRead]) -> UpdateLook:  # fmt: skip
    """Called outside a unit of work."""
    if update is None:
        return UpdateLook()
    records = await load_sent([update.payload_key])
    if update.payload_key not in records:
        return UpdateLook(update.id, shown=False)
    read_of = {r.seller_sku: r.snapshot for r in reads if r.snapshot is not None and not r.parent}
    compared = [
        _shows(marketplace, update, sku, sent, read_of[sku])
        for sku, sent in (records[update.payload_key] or {}).items()
        if sku in read_of and isinstance(sent, Mapping)
    ]
    return UpdateLook(update.id, shown=all(compared) if compared else None)


def _shows(
    marketplace: str, update: OpenUpdate, sku: str, sent: Mapping[str, Any], read: SnapshotRead
) -> bool:
    names = [*(sent.get("attributes") or ()), *(sent.get("images") or ())]
    item = {"since": dict.fromkeys(names, update.at)}
    left = sent.get("left_out") or {}

    def still_waits(one: SentField) -> bool:
        if one.result not in PROBLEMS:
            return False
        if one.path in HALVES:  # a half that was left out only went along with the other one
            return one.path not in left and update.now - update.at < ALERT_AFTER
        return one.alertable and kept_at(one, sku, item, update.kept) is None

    return not any(still_waits(one) for one in judge(marketplace, sent, read, full=False))
