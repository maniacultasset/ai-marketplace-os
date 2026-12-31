"""What the seller sent beside what the marketplace shows (v2 week 2 T60, T61).

Read only: worked out from the record of the send (`submission_store`, `sent`) and the newest
stored read, never stored, no marketplace call and no model call. It lives outside
`app.services.monitoring` because it reaches the adapter's comparison (`registry.sent_compare`),
which the pure core may not import.

**What was sent** (`last_send`): the last full send the marketplace took (`create` or `update`) and
every later one it took on top of it. Of a partly taken send only the fields it took. A listing
Kuinn only patched (one brought in from the marketplace) has the patched fields alone. A change the
seller made and has not sent is never compared (`unsent_edits` says that there is one).

**No comparison** (`state`):
- `not_sent`: Kuinn never sent this listing;
- `last_send_unfinished`: the newest send is running, was refused or was taken in part, so what the
  marketplace should show is not settled;
- `not_recorded`: it was sent before Kuinn kept the record, or the record is gone;
- `waiting`: the marketplace is still working on it, or Kuinn has not read it since;
- `not_available`: the record could not be read just now.

A read counts only when it was stored after the marketplace answered the send, both on the DB clock
(`fetched_at` is the app clock). The record is read from the object store between two units of
work, never inside one: `gather`, then `settle`.

**A difference** has an id (`difference_id`, T66): the seller answers this very difference, and an
answer to one that has moved since is refused (`services.sent_keep`, `services.sent_resend`).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.codes import ErrorCode

from app.adapters.base import PRICE_PATHS
from app.adapters.registry import sent_compare
from app.adapters.snapshots import SentField, value_digest
from app.adapters.storage import get_storage
from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.repositories.submissions import SendRow
from app.repositories.uow import tenant_uow
from app.services.alert_changes import CHANGES_MAX, shown_value
from app.services.listing_health.verify import VERIFY_WINDOW_S
from app.services.monitoring.compare import ATTRIBUTE_PREFIX
from app.services.monitoring.inbox import MONITOR_SOURCE, SENT_FIELD, field_from_key
from app.services.publish_rules import resend_only
from app.services.sent_kept import Kept, can_keep, kept_at, kept_of
from app.services.submission_store import read_sent

if TYPE_CHECKING:
    from app.adapters.snapshots import SnapshotRead
    from app.core.rbac import Principal
    from app.db.models.issues import ListingIssue
    from app.db.models.listing_health import ListingSnapshot
    from app.db.models.listings import Listing, ListingVersion
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "ALERT_AFTER",
    "COMPARED",
    "PROBLEMS",
    "Gathered",
    "LastSend",
    "Resend",
    "difference_id",
    "fields_of",
    "gather",
    "gather_alert",
    "judge",
    "last_send",
    "load_sent",
    "problem_changes",
    "refused_fields",
    "resend_of",
    "sendable_paths",
    "sent_view",
    "settle",
    "settle_items",
    "settling",
    "told_changes",
]

log = get_logger(__name__)

COMPARED: Final = "compared"
NOT_SENT: Final = "not_sent"
UNFINISHED: Final = "last_send_unfinished"
NOT_RECORDED: Final = "not_recorded"
WAITING: Final = "waiting"
NOT_AVAILABLE: Final = "not_available"

ALERT_AFTER: Final = timedelta(seconds=VERIFY_WINDOW_S)
"""The same wait as a fix: a difference is no alert before it."""
PROBLEMS: Final = frozenset({"different", "missing_on_amazon"})
FULL: Final = frozenset({"create", "update"})
TAKEN: Final = frozenset({"accepted", "live", "superseded"})
PARTLY: Final = "partially_accepted"
MOVING: Final = frozenset({"processing", "pending_review"})
HALVES: Final = frozenset({"price", "mrp"})
"""The names of the two halves of an offer an update can leave out apart."""
SENDS_MAX: Final = 20
"""The most sends one comparison is added up from (a listing that is only ever patched)."""
READS_AT_ONCE: Final = 8

LISTING_ID: Final = "listing_id"

Items = dict[str, dict[str, Any]]


@dataclass(frozen=True, slots=True)
class LastSend:
    """What to compare: the sends it is added up from, oldest first, or why there is none."""

    state: str
    used: tuple[SendRow, ...] = ()
    at: datetime | None = None

    @property
    def full(self) -> bool:
        return bool(self.used) and self.used[0].operation in FULL


def last_send(sends: Sequence[SendRow]) -> LastSend:
    """The sends of one listing, oldest first (module docstring)."""
    if not sends:
        return LastSend(NOT_SENT)
    newest = sends[-1]
    if newest.outcome not in TAKEN or newest.responded_at is None:
        return LastSend(UNFINISHED, at=newest.responded_at)
    taken = [s for s in sends if s.outcome in TAKEN or s.outcome == PARTLY]
    starts = [n for n, s in enumerate(taken) if s.operation in FULL]
    used = tuple(taken[starts[-1] :] if starts else taken[-SENDS_MAX:])
    return LastSend(COMPARED, used, newest.responded_at)


def settling(listing: Listing) -> bool:
    """The marketplace is still working on the listing, or Kuinn is sending it again."""
    return listing.status == "publishing" or listing.marketplace_state in MOVING


Refused = Mapping[tuple[uuid.UUID, str], frozenset[str]]


async def refused_fields(uow: TenantUnitOfWork, sends: Sequence[SendRow]) -> Refused:
    """`(send, SKU)` -> the fields the marketplace did not take, of the partly taken sends."""
    partly = [s for s in sends if s.outcome == PARTLY]
    if not partly:
        return {}
    sku_of = {
        i.id: i.seller_sku
        for i in await uow.listing_items.for_listings([s.listing_id for s in partly])
    }
    out: dict[tuple[uuid.UUID, str], set[str]] = {}
    for row in await uow.field_results.for_submissions([s.id for s in partly]):
        sku = sku_of.get(row.listing_item_id)
        if sku is not None:
            refused = out.setdefault((row.submission_id, sku), set())
            if row.status != "succeeded":
                refused.add(row.field)
    return {key: frozenset(paths) for key, paths in out.items()}


async def load_sent(keys: Sequence[str]) -> dict[str, Items | None]:
    """The record of each send by its file's key, `READS_AT_ONCE` at a time; None when it holds
    none. A file the store could not give is absent. Called outside a unit of work."""
    storage, gate = get_storage(), asyncio.Semaphore(READS_AT_ONCE)

    async def one(key: str) -> tuple[str, Items | None] | None:
        async with gate:
            try:
                return key, await read_sent(storage, key)
            except Exception as exc:  # down, or no right to read: the class only
                log.warning("sent_check.record_unavailable", error_class=type(exc).__name__)
                return None

    found = await asyncio.gather(*(one(key) for key in dict.fromkeys(keys)))
    return dict(pair for pair in found if pair is not None)


def _part(value: Any, name: str, kind: type) -> Any:
    held = value.get(name) if isinstance(value, dict) else None
    return held if isinstance(held, kind) else kind()


def _forget(item: dict[str, Any], name: Any) -> None:
    for part in ("attributes", "paths", "since"):
        item[part].pop(name, None)
    item["images"] = [n for n in item["images"] if n != name]
    if "unknown" in item:
        item["unknown"] = [n for n in item["unknown"] if n != name]


def _hand_on(item: dict[str, Any], name: str, entry: Any) -> None:
    """What one update left out: the value taken before it, or that it is not known."""
    if name in HALVES:
        item["held"] = {**item.get("held", {}), name: entry}
        return
    _forget(item, name)
    value = entry.get("value") if isinstance(entry, dict) else None
    item["paths"][name] = _part(entry, "paths", list)
    if value is None:
        item["unknown"] = [*item.get("unknown", ()), name]
        return
    if isinstance(value, str):  # a photo, by the tag of its picture
        item["images"] = sorted({*item["images"], name})
    else:
        item["attributes"][name] = value
    item["since"][name] = _when(entry.get("since"))


def _when(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def added_up(
    last: LastSend, records: Mapping[str, Items | None], refused: Refused
) -> tuple[str, Items]:
    """`(state, items)`: the sends of `last` one over the other, by SKU and attribute. `since`
    holds when each part was last sent (T66). An item sent `whole` beside changes starts over: it
    was not on the marketplace before. What an update left out (`left_out`) is still what Kuinn
    sent, since the day it was sent; what it gave up (`dropped`) no longer is."""
    if any(s.payload_key not in records for s in last.used):
        return NOT_AVAILABLE, {}
    used = list(last.used)
    gap = max((n for n, s in enumerate(used) if records[s.payload_key] is None), default=-1)
    if gap >= 0 and (last.full or gap == len(used) - 1):
        return NOT_RECORDED, {}  # a value sent without a record could look like a change
    items: Items = {}
    for send in used[gap + 1 :]:
        for sku, one in (records[send.payload_key] or {}).items():
            left = _part(one, "left_out", dict)
            # no word on this SKU: what it holds is not known, but for what was left out of it
            silent = send.outcome == PARTLY and (send.id, sku) not in refused
            if silent and not left:
                continue
            out = refused.get((send.id, sku), frozenset())
            paths = {} if silent else _part(one, "paths", dict)

            def kept(name: str, out: frozenset[str] = out, paths: Any = paths) -> bool:
                return not out.intersection(paths.get(name) or ())

            full = send.operation in FULL or (isinstance(one, dict) and one.get("whole") is True)
            if full and send.operation not in FULL:
                items.pop(sku, None)
            mine = items.setdefault(
                sku,
                {"product_type": None, "attributes": {}, "images": [], "paths": {}, "since": {}},
            )
            mine["product_type"] = one.get("product_type") if isinstance(one, dict) else None
            attributes = {} if silent else _part(one, "attributes", dict)
            taken = {n: v for n, v in attributes.items() if kept(n)}
            slots = [] if silent else _part(one, "images", list)
            slots = [n for n in slots if isinstance(n, str) and kept(n)]
            for name in (*_part(one, "dropped", list), *taken, *slots):
                _forget(mine, name)
            if any(set(PRICE_PATHS).intersection(paths.get(n) or ()) for n in taken):
                mine.pop("held", None)
            mine["attributes"] |= taken
            mine["images"] = sorted({*mine["images"], *slots})
            mine["paths"] |= paths
            sent = [*taken, *slots, *(["product_type"] if full and attributes else [])]
            mine["since"] |= dict.fromkeys(sent, send.responded_at)
            for name, entry in left.items():
                _hand_on(mine, name, entry)
    return (COMPARED if items else NOT_RECORDED), items


def judge(
    marketplace: str, sent: Mapping[str, Any], read: ListingSnapshot | SnapshotRead, *, full: bool
) -> list[SentField]:
    """One SKU of what was sent beside one read, stored or just made."""
    content = {**(read.content or {}), "product_type": read.product_type}
    return sent_compare(
        marketplace,
        sent,
        content=content,
        attributes=read.attributes,
        offers=read.offers,
        full=full,
    )


# ---- one listing ----


@dataclass(frozen=True, slots=True)
class Gathered:
    """Everything one comparison needs from the database."""

    marketplace: str
    last: LastSend
    state: str
    unsent_edits: bool = False
    refused: Refused = field(default_factory=dict)
    reads: Mapping[str, ListingSnapshot] = field(default_factory=dict)
    parents: frozenset[str] = frozenset()
    kept: Kept = field(default_factory=dict)
    resend: Resend | None = None


async def gather(uow: TenantUnitOfWork, listing: Listing) -> Gathered:
    last = last_send((await uow.submissions.sends_of([listing.id])).get(listing.id, []))
    market, state = str(listing.marketplace), last.state
    current = await uow.listing_versions.current(listing) if last.used else None
    again = resend_of(listing, current)
    edits = (
        bool(last.used)
        and again is None  # it holds the text that was sent
        and listing.current_version_id != last.used[-1].version_id
    )
    if state != COMPARED or last.at is None or listing.marketplace_account_id is None:
        state = state if state != COMPARED else NOT_SENT
        return Gathered(market, last, state, edits, resend=again)
    items = await uow.listing_items.for_listing(listing.id)
    reads = await uow.listing_snapshots.reads_after(
        listing.marketplace_account_id, [i.seller_sku for i in items], after=last.at
    )
    return Gathered(
        market,
        last,
        WAITING if settling(listing) or not reads else COMPARED,
        edits,
        await refused_fields(uow, last.used),
        reads,
        frozenset(i.seller_sku for i in items if i.item_role == "parent"),
        kept_of(
            await uow.listing_issues.newest_of_codes(
                [listing.id], MONITOR_SOURCE, [ErrorCode.CONTENT_DRIFT.value]
            )
        ),
        again,
    )


async def settle_items(found: Gathered) -> tuple[str, Items]:
    """`(state, SKU -> what was sent of it)`; called outside a unit of work."""
    if found.state not in (COMPARED, WAITING):
        return found.state, {}
    records = await load_sent([s.payload_key for s in found.last.used])
    state, items = added_up(found.last, records, found.refused)
    if state != COMPARED or found.state == WAITING:
        return (state if state != COMPARED else WAITING), {}
    return COMPARED, items


async def settle(found: Gathered) -> tuple[str, dict[str, list[SentField]]]:
    """`(state, SKU -> its fields)`; a SKU that was not read since the send has no field."""
    state, items = await settle_items(found)
    return state, fields_of(found, items)


def fields_of(found: Gathered, items: Items) -> dict[str, list[SentField]]:
    """The fields of each item that is sold."""
    return {
        sku: (
            judge(found.marketplace, one, found.reads[sku], full=found.last.full)
            if sku in found.reads
            else []
        )
        for sku, one in sorted(items.items())
        if sku not in found.parents
    }


@dataclass(frozen=True, slots=True)
class Resend:
    """T66: the current version is a copy that sends chosen fields of the last version again."""

    state: str
    """`waiting_for_approval`, `approved`, `sending`, `rejected` or `not_sent` (a try that did not
    go through, or a stop after the approval)."""
    version_id: uuid.UUID
    only: dict[str, tuple[str, ...]]


_RESEND_STATES: Final = {
    "needs_review": "waiting_for_approval",
    "validated": "waiting_for_approval",
    "approved": "approved",
    "publishing": "sending",
}


def resend_of(listing: Listing, current: ListingVersion | None) -> Resend | None:
    """The send again that is on its way; None when there is none, or it went through."""
    only = resend_only(None if current is None else current.changed_paths)
    if current is None or not only or listing.status == "published":
        return None
    if listing.status == "blocked" and listing.status_reason == "rejected":
        return Resend("rejected", current.id, only)
    return Resend(_RESEND_STATES.get(listing.status, "not_sent"), current.id, only)


def sendable_paths(one: SentField, item: Mapping[str, Any]) -> tuple[str, ...]:
    """T66: the field paths a send of this difference alone names, from the record of the send;
    empty when it cannot be sent alone: no difference an alert may tell, no path, or a price."""
    if one.result not in PROBLEMS or not one.alertable:
        return ()
    named = _part(item, "paths", dict).get(one.path.removeprefix(ATTRIBUTE_PREFIX))
    paths = tuple(sorted(p for p in named if isinstance(p, str))) if named else ()
    return () if set(paths).intersection(PRICE_PATHS) else paths


def difference_id(last: LastSend, sku: str, one: SentField) -> str:
    """T66: names one difference: this field of this item, both values and the send they are
    compared with. Another value on either side is another difference."""
    send = str(last.used[-1].id) if last.used else ""
    parts = [send, sku, one.path, list(one.sent), list(one.amazon)]
    return value_digest(parts)[:32]


def _shown(fields: Sequence[SentField]) -> tuple[list[SentField], bool]:
    """At most `CHANGES_MAX` fields in their order; a difference is never the one left out."""
    if len(fields) <= CHANGES_MAX:
        return list(fields), False
    first = sorted(range(len(fields)), key=lambda n: (fields[n].result not in PROBLEMS, n))
    return [fields[n] for n in sorted(first[:CHANGES_MAX])], True


def _sent_at(item: Mapping[str, Any], one: SentField, last: datetime | None) -> datetime | None:
    """When the value was sent: a later update can have left it out."""
    half = _part(item, "held", dict).get(one.path)
    if isinstance(half, dict):
        return _when(half.get("since")) or last
    return _part(item, "since", dict).get(one.path.removeprefix(ATTRIBUTE_PREFIX)) or last


def _sides(
    one: SentField, sent_at: datetime | None, read_at: datetime | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The two values as the screen shows them. A photo's own address is not kept, and a value no
    text says is not known, never empty."""
    ours = one.sent if one.sent or one.result == "only_on_amazon" else None
    theirs = one.amazon if one.amazon or one.result == "missing_on_amazon" else None
    return shown_value(ours, sent_at), shown_value(theirs, read_at)


async def sent_view(principal: Principal, listing_id: uuid.UUID) -> dict[str, Any]:
    """The comparison of one listing (`MonitoringSentOut`)."""
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        listing = await uow.listings.get(listing_id)
        if listing is None:
            raise NotFoundError(LISTING_ID)
        found = await gather(uow, listing)
    state, sent = await settle_items(found)
    by_sku = fields_of(found, sent)
    sent_at = found.last.at
    items = []
    for sku, fields in by_sku.items():
        read = found.reads.get(sku)
        read_at = None if read is None else read.fetched_at
        kept, cut = _shown(fields)
        rows = []
        for one in kept:
            ours, theirs = _sides(one, _sent_at(sent[sku], one, sent_at), read_at)
            rows.append(
                {
                    "field": one.field,
                    "label": one.label,
                    "kind": one.kind,
                    "result": one.result,
                    "sent": ours,
                    "amazon": theirs,
                    "difference_id": (
                        difference_id(found.last, sku, one) if one.result in PROBLEMS else None
                    ),
                    "can_resend": bool(sendable_paths(one, sent[sku])),
                    "can_keep": can_keep(one),
                    "kept_at": kept_at(one, sku, sent[sku], found.kept),
                }
            )
        items.append({"seller_sku": sku, "read_at": read_at, "fields": rows, "cut": cut})
    times = [i["read_at"] for i in items if i["read_at"] is not None]
    return {
        "state": state,
        "sent_at": sent_at,
        "read_at": max(times, default=None),
        "alert_after": None if sent_at is None or not found.last.used else sent_at + ALERT_AFTER,
        "unsent_edits": found.unsent_edits,
        "listing_version_id": found.last.used[-1].version_id if found.last.used else None,
        "resend": {
            "state": "none" if found.resend is None else found.resend.state,
            "listing_version_id": None if found.resend is None else found.resend.version_id,
        },
        "items": items,
    }


async def gather_alert(uow: TenantUnitOfWork, alert: ListingIssue) -> Gathered | None:
    """What an open `sent_version` alert is told from, read with it; None for any other alert, and
    for a closed one: the comparison is of today, not of the day it was raised."""
    if (
        alert.source != MONITOR_SOURCE
        or field_from_key(alert.dedupe_key) != SENT_FIELD
        or alert.status != "open"
    ):
        return None
    listing = await uow.listings.get(alert.listing_id)
    return None if listing is None else await gather(uow, listing)


async def told_changes(
    found: Gathered, sku: str | None
) -> tuple[list[dict[str, Any]] | None, bool | None]:
    """`(changes, cut)` of that alert, as `alert_changes` answers them; called outside the unit of
    work."""
    if sku is None:
        return None, None
    _state, items = await settle_items(found)
    told = problem_changes(found, fields_of(found, items), sku, items)
    return (told[:CHANGES_MAX], len(told) > CHANGES_MAX) if told else (None, None)


def problem_changes(
    found: Gathered,
    by_sku: Mapping[str, Sequence[SentField]],
    sku: str,
    items: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """The differences of one SKU that an alert may tell, as `alert_changes` gives a change:
    before is what was sent, after what the marketplace shows. One the seller kept is not told."""
    sent = (items or {}).get(sku, {})
    read = found.reads.get(sku)
    out = []
    for one in by_sku.get(sku, ()):
        if not one.alertable or one.result not in PROBLEMS:
            continue
        if kept_at(one, sku, sent, found.kept) is not None:
            continue
        ours, theirs = _sides(one, found.last.at, None if read is None else read.fetched_at)
        out.append(
            {
                "field": one.field,
                "label": one.label,
                "kind": one.kind,
                "before": ours,
                "after": theirs,
            }
        )
    return out
