"""What the publish job does before an update of items the marketplace already took: it reads each of
them once, puts the approved version beside what the marketplace last took from Kuinn, and sends only
what changed in Kuinn since (`amazon.held` has the rule).

`judge` runs just before the write-ahead and only where the adapter asks for it (`keeps_outside`). It
never runs for a first send, an item that goes out whole, a send again of chosen fields or a listing
brought in from the marketplace: their fields are chosen already. Nothing is stored of the read.

- A read with no usable answer, or a store that is down: nothing is sent, no row is written and the
  job is tried later. A file that is gone or broken is no such case: what it held is not known, and
  the rule leaves such a price alone.
- An item the marketplace does not show, twice in a row, is not sent. None of them shown: the job
  ends with `GONE_MESSAGE`. Some shown: the send goes on without the missing ones and names them
  (`publish_family.FamilySteps`, `gone`).
- A pair of price and MRP that does not fit, or nothing at all to send, ends the job before anything
  is sent.

`again` gives the same choice for a send that is taken up again, from its own file (`kept`; a store
that is down: later, as above). A file that says nothing of it is judged anew by the caller, never
taken for "everything".
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import Severity

from app.adapters.base import AdapterListing, Held, ListingNotFound, MarketplaceAdapter
from app.adapters.registry import update_rule
from app.adapters.snapshots import SnapshotRead
from app.adapters.storage import get_storage
from app.adapters.updates import PastSend, State, UpdateChoice, UpdateStoppedError
from app.core.logging import get_logger
from app.repositories.submissions import SendRow
from app.repositories.uow import tenant_uow
from app.services.publish_outcome import refusal_report
from app.services.sent_check import PARTLY, READS_AT_ONCE, SENDS_MAX, TAKEN, refused_fields
from app.services.submission_store import JudgedFile, read_body, read_judged
from app.workers.errors import JobFailed, RetryableJobError

log = get_logger(__name__)

GONE_MESSAGE: Final = (
    "{name} does not show the SKU {sku} any more, so the update was not sent. Check it in Seller "
    "Central."
)
NOTHING_NEW_MESSAGE: Final = (
    "This version has nothing new for {name}, so nothing was sent. Your listing on {name} did not "
    "change. If you changed a barcode or removed something, do that in Seller Central too."
)


@dataclass(frozen=True)
class Update:
    """What a judged update carries. `fields` also names what was never in question (an item that
    goes out whole) and the items that are gone, which are told and not sent."""

    fields: dict[str, tuple[str, ...]]
    held: Mapping[str, Held]
    left_out: Mapping[str, Any] = field(default_factory=dict)
    dropped: Mapping[str, Any] = field(default_factory=dict)
    gone: frozenset[str] = frozenset()

    def sent(self) -> dict[str, tuple[str, ...]]:
        """The items that are written."""
        return {sku: paths for sku, paths in self.fields.items() if sku not in self.gone}


def on(item: AdapterListing, update: Update | None) -> AdapterListing:
    """`item` as this update sends it."""
    return item if update is None else replace(item, held=update.held)


async def judge(
    tenant_id: uuid.UUID,
    adapter: MarketplaceAdapter,
    item: AdapterListing,
    *,
    marketplace: str,
    asked: Mapping[str, Sequence[str]],
    skus: Sequence[str],
    tags: Mapping[uuid.UUID, str],
    changed_text: Sequence[str],
) -> Update:
    """The update of `item` (with its photo links). `asked`: every path the send would answer for,
    by SKU; `skus`: the ones among them the marketplace took before, which are judged. The other
    ones go as they are."""
    name = marketplace.capitalize()
    shown, gone = await _read(adapter, item, skus)
    if gone and not shown:
        message = GONE_MESSAGE.format(name=name, sku=gone[0])
        raise JobFailed(refusal_report(ErrorCode.SUBMISSION_NOT_APPLIED, "listing", message))
    sends, refused_later = await _sends(tenant_id, item)
    others = {sku: tuple(paths) for sku, paths in asked.items() if sku not in {*shown, *gone}}
    try:
        choice: UpdateChoice = update_rule(marketplace).judge_update(
            item,
            {sku: asked[sku] for sku in shown},
            sends=sends,
            shown=shown,
            tags=tags,
            changed_text=changed_text,
            alone=not others,
            each=refused_later,
        )
    except UpdateStoppedError as exc:
        stop = exc.item
        raise JobFailed(refusal_report(stop.error_code, stop.field, stop.message)) from None
    if not choice.fields and not others:
        message = NOTHING_NEW_MESSAGE.format(name=name)
        raise JobFailed(refusal_report(ErrorCode.DUPLICATE_SUBMISSION_BLOCKED, "listing", message))
    log.info(
        "publish.update_judged",
        listing_id=str(item.listing_id),
        items=len(shown),
        left_out=sum(len(one) for one in choice.left_out.values()),
        gone=len(gone),
    )
    fields = {**others, **choice.fields, **{sku: tuple(asked[sku]) for sku in gone}}
    return Update(
        {sku: fields[sku] for sku in asked if sku in fields},
        choice.held,
        choice.left_out,
        choice.dropped,
        frozenset(gone),
    )


def again(
    marketplace: str,
    item: AdapterListing,
    every: Mapping[str, Sequence[str]],
    file: JudgedFile,
) -> Update:
    """The update of a send that is taken up again, as its own file keeps it. `every`: all the
    paths of each item."""
    choice: UpdateChoice = update_rule(marketplace).held_again(
        item,
        {sku: every[sku] for sku in file.left_out if sku in every},
        left_out=file.left_out,
        sent=file.sent,
    )
    return Update(dict(file.paths), choice.held, file.left_out, {}, file.gone)


def _later(event: str, exc: Exception | None = None) -> RetryableJobError:
    log.warning(event, error_class=None if exc is None else type(exc).__name__)
    return RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE)


async def _read(
    adapter: MarketplaceAdapter, item: AdapterListing, skus: Sequence[str]
) -> tuple[dict[str, SnapshotRead], list[str]]:
    """(what the marketplace shows of each SKU, the ones it does not show). One "not found" can be
    a slip, so it counts when it is said twice. An `AdapterError` goes to the caller."""
    shown: dict[str, SnapshotRead] = {}
    gone: list[str] = []
    for sku in skus:
        for last in (False, True):
            try:
                got = await adapter.get_listing(sku, listing_id=item.listing_id, with_snapshot=True)
            except ListingNotFound:
                if last:
                    gone.append(sku)
                continue
            read = getattr(got, "snapshot", None)
            if read is None:
                raise _later("publish.read_not_usable")
            shown[sku] = read
            break
    return shown, gone


async def _sends(tenant_id: uuid.UUID, item: AdapterListing) -> tuple[list[PastSend], bool]:
    """(the listing's newest sends with their files, newest first; whether a later read refused the
    newest one the marketplace took)."""
    listing_id = item.listing_id
    async with tenant_uow(tenant_id) as uow:
        rows = (await uow.submissions.sends_of([listing_id])).get(listing_id, [])
        rows = rows[::-1][:SENDS_MAX]
        refused = await refused_fields(uow, rows)
        reports = await uow.submissions.error_reports([r.id for r in rows if r.refused_later])
        silent: dict[str, set[str]] = {}
        for one in await uow.submissions.unanswered_items(listing_id):
            silent.setdefault(one.payload_key, set()).add(one.seller_sku)
    bodies = await _files([r.payload_key for r in rows])
    out = []
    for row in rows:
        by_sku = None
        if row.outcome == PARTLY:
            by_sku = {sku: paths for (send, sku), paths in refused.items() if send == row.id}
        late = _refused_later(reports.get(row.id, {}))
        if late and len(item.units()) == 1:
            by_sku, late = {item.seller_sku: late}, frozenset()
        out.append(
            PastSend(
                operation=row.operation,
                body=bodies[row.payload_key],
                at=row.responded_at,
                state=_state(row),
                refused=by_sku,
                unsure=late,
                silent=frozenset(silent.get(row.payload_key, ())),
            )
        )
    taken = [row for row in rows if _state(row) == "taken"]
    return out, bool(taken) and taken[0].refused_later


def _state(row: SendRow) -> State:
    if row.responded_at is not None and row.outcome in (*TAKEN, PARTLY):
        return "taken"
    if row.refused_later:
        return "taken"
    if row.outcome == "pending" or row.error_code == ErrorCode.SUBMISSION_NOT_APPLIED.value:
        return "unanswered"
    return "other"


def _refused_later(report: Mapping[str, Any]) -> frozenset[str]:
    """The fields the report of a later read names as refused."""
    errors = report.get("errors")
    return frozenset(
        str(one["field"])
        for one in (errors if isinstance(errors, list) else ())
        if isinstance(one, dict)
        and one.get("severity", Severity.ERROR.value) == Severity.ERROR.value
        and one.get("field") not in (None, "listing")
    )


async def kept(key: str) -> JudgedFile | None:
    """The plan in the file of a send that is taken up again; None when it has none."""
    try:
        return await read_judged(get_storage(), key)
    except Exception as exc:  # down, or no right to read: the class only
        raise _later("publish.record_unavailable", exc) from None


async def _files(keys: Sequence[str]) -> dict[str, dict[str, Any]]:
    storage, gate = get_storage(), asyncio.Semaphore(READS_AT_ONCE)

    async def one(key: str) -> tuple[str, dict[str, Any]]:
        async with gate:
            return key, await read_body(storage, key)

    try:
        return dict(await asyncio.gather(*(one(key) for key in dict.fromkeys(keys))))
    except Exception as exc:  # down, or no right to read: the class only
        raise _later("publish.record_unavailable", exc) from None
