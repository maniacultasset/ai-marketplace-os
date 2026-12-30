"""What the publish job keeps of a family's send, item by item (`adapters.family.Steps`).

A family goes out one item per call. In front of each write this run saves a **mark** for the item,
and after each answer its verdicts; both are rows of `publish_field_results` on the open send. The
unique key of that table gives a mark once, and it is saved in the transaction that checks that
this run still owns the job and that the send is still open. So for every item a later run knows:

- no mark: never written; it is written now;
- a mark and verdicts: answered; never written again;
- a mark only: it went out, or was about to, and the answer is not known. A change goes out once
  more, as it was. A whole item is only looked for: shown, it is Kuinn's when the send noted that
  it was not there before; not shown, it is not written again on this send, and no new send takes
  it before `MARK_WAIT_S` have passed.

A run stops by itself after `TIME_STOP_S`, in front of a write, so the job's time limit does not
end it inside one. Nothing here calls the marketplace: the job hands in the two reads.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ItemMarketplaceState
from mkos_schemas.errors import ErrorItem
from mkos_schemas.publish import FieldResult, ItemResult

from app.adapters.base import MAX_ATTEMPTS, AdapterItem, AdapterListing, ListingNotFound
from app.adapters.family import (
    CLOSED_MESSAGE,
    LAST_SEND_STEP,
    Plan,
    Step,
    failed_item,
    not_applied,
    taken,
    told,
)
from app.core.logging import get_logger
from app.repositories.submissions import ItemAnswer
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.publish_ledger import item_rows
from app.services.publish_outcome import BARCODE_PATH, refusal_report, result_rows
from app.workers.errors import JobFailed, RetryableJobError
from app.workers.registry import JobContext

log = get_logger(__name__)

MARK_WAIT_S: Final = 300.0
"""How long an item with no answer may still show up before it is taken as not made."""
TIME_STOP_S: Final = 480.0
"""Of the job's 600 seconds, from its start: the checks and the photo copies count too."""
AGAIN_AFTER_S: Final = (2.0, 5.0)
"""The waits before the new tries of a write that never left Kuinn."""

clock: Callable[[], float] = time.monotonic
pause: Callable[[float], Awaitable[Any]] = asyncio.sleep

ITEM_WAITS_MESSAGE: Final = "{name} did not answer for the SKU {sku}."
ANSWERED_MESSAGE: Final = "{n} of {m} items have an answer."
PARENT_WAITS_MESSAGE: Final = (
    "{name} did not answer for {sku}, the main item of this product, so the rest was not sent yet."
)
WAIT_STEP: Final = (
    "Wait 5 minutes, then press Publish. Kuinn looks first and sends only what is missing."
)

Hold = Callable[[JobContext, TenantUnitOfWork], Awaitable[None]]


def waits(
    name: str,
    sku: str,
    *,
    answered: tuple[int, int] | None = None,
    parent: bool = False,
    last: bool = False,
) -> JobFailed:
    """The job ends and nothing is written before the item had its time. `answered`: how many
    items of how many the send that is still open has an answer for; None in front of a new send,
    which has none yet. `last`: it is the version's last send, so Publish is refused and a new
    version closes it."""
    words = [(PARENT_WAITS_MESSAGE if parent else ITEM_WAITS_MESSAGE).format(name=name, sku=sku)]
    if answered is not None and not parent:
        words.append(ANSWERED_MESSAGE.format(n=answered[0], m=answered[1]))
    message = " ".join([*words, LAST_SEND_STEP if last else WAIT_STEP])
    return JobFailed(refusal_report(ErrorCode.SUBMISSION_NOT_APPLIED, "listing", message))


def shown_item(unit: AdapterItem, paths: Iterable[str]) -> ItemResult:
    """An item with no answer that a read found, and found to be Kuinn's: taken as it was sent."""
    return ItemResult(
        product_id=unit.product_id,
        seller_sku=unit.seller_sku,
        marketplace_state=ItemMarketplaceState.PROCESSING,
        fields=[FieldResult(field=p, status="succeeded") for p in sorted(set(paths))],
    )


def with_older(item: ItemResult, paths: Iterable[str]) -> ItemResult:
    """An added item (`listing` is one of its `paths`: `workers.publish._adding`) that was taken:
    what was refused of it before and is not named in this answer is over, its barcode too, which
    only a whole item carries. Else a later retry would send it again for that."""
    paths = set(paths)
    refused = any(f.field == "listing" and f.status == "failed" for f in item.fields)
    if "listing" not in paths or refused or not taken(item):
        return item
    told = {f.field for f in item.fields}
    over = [FieldResult(field=p, status="succeeded") for p in sorted({*paths, BARCODE_PATH} - told)]
    return item.model_copy(update={"fields": [*item.fields, *over]})


def answered_item(unit: AdapterItem, answer: ItemAnswer) -> ItemResult:
    """The result an earlier run stored."""
    took = any(row.status == "succeeded" for row in answer.rows)
    return ItemResult(
        product_id=unit.product_id,
        seller_sku=unit.seller_sku,
        marketplace_state=(
            ItemMarketplaceState.PROCESSING if took else ItemMarketplaceState.REJECTED
        ),
        fields=[
            FieldResult(
                field=row.field,
                status=row.status,
                error=None if row.error_json is None else ErrorItem.model_validate(row.error_json),
            )
            for row in answer.rows
        ],
    )


class FamilySteps:
    """The `Steps` of one run on one open send."""

    def __init__(
        self,
        ctx: JobContext,
        *,
        user_id: uuid.UUID,
        send_id: uuid.UUID,
        item: AdapterListing,
        plan: Plan,
        paths: Mapping[str, Sequence[str]],
        name: str,
        began: float,
        hold: Hold,
        look: Callable[[str], Awaitable[bool]],
        check: Callable[[str], Awaitable[None]],
        kept: Mapping[str, ItemAnswer] | None = None,
        gone: Collection[str] = (),
    ) -> None:
        """`paths`: every path each item answers for, a whole one too. `look`: whether the
        marketplace has a SKU now; it raises when it has one that is not Kuinn's. `check`: the
        rule of a SKU never sent, asked again; it raises.
        `kept`: what earlier runs of this send left, by SKU. `gone`: the changed items a read just
        before this send did not find: they are told as not found, and never written."""
        self._ctx, self._user, self._send = ctx, user_id, send_id
        self._hold, self.look, self._check = hold, look, check
        self._name, self._began, self._now = name, began, clock()
        self._gone = frozenset(gone)
        self._attempt = item.attempt
        self._units = {u.seller_sku: u for u in item.units() if u.seller_sku in plan}
        self._paths = {sku: tuple(paths[sku]) for sku in self._units}
        self._items: dict[str, uuid.UUID] = {}
        self.plan = plan
        self.adding = {
            sku for sku in self._units if plan[sku] is None and "listing" in self._paths[sku]
        }
        kept = {sku: one for sku, one in (kept or {}).items() if sku in self._units}
        self.started = any(one.mark_age_s is not None for one in kept.values())
        self.answered = {
            sku: answered_item(self._units[sku], one) for sku, one in kept.items() if one.rows
        }
        self._ages = {
            sku: one.mark_age_s
            for sku, one in kept.items()
            if one.mark_age_s is not None and not one.rows
        }
        self.later: set[str] = {sku for sku in self._ages if plan[sku] is None}
        self._once_more = set(self._ages) - self.later
        self._unread = set(self._units) - set(kept) if self.started else set()

    # ---- asked by the adapter ----

    async def before(self, seller_sku: str) -> ItemResult | Step:
        self._in_time()
        if seller_sku in self._gone:
            raise ListingNotFound(seller_sku)
        if seller_sku in self.later:
            if await self.look(seller_sku):
                return await self.found(seller_sku)
            if self.age(seller_sku) >= MARK_WAIT_S:
                return "not_shown"
            raise self.wait(seller_sku)
        if seller_sku in self._unread:
            await self._check(seller_sku)
        async with tenant_uow(self._ctx.tenant_id, user_id=self._user) as uow:
            await self._hold(self._ctx, uow)
            send = await uow.submissions.lock_open(self._send)
            fresh = send is not None and await uow.field_results.add_mark(
                send, (await self._item_ids(uow))[seller_sku]
            )
        if send is None or not (fresh or seller_sku in self._once_more):
            raise self._stop("publish.item_not_ours")
        self._once_more.discard(seller_sku)
        return "write"

    async def again(self, seller_sku: str, tries: int) -> bool:
        if tries > len(AGAIN_AFTER_S):
            return False
        await pause(AGAIN_AFTER_S[tries - 1])
        self._in_time()
        async with tenant_uow(self._ctx.tenant_id, user_id=self._user) as uow:
            await self._hold(self._ctx, uow)
            if await uow.submissions.lock_open(self._send) is None:
                raise self._stop("publish.item_not_ours")
        return True

    async def after(self, item: ItemResult) -> None:
        """Stored also by a run that is being stopped or lost its job: the answer is true."""
        if item.seller_sku in self.adding:
            item = with_older(item, self._paths[item.seller_sku])
        storing = asyncio.ensure_future(self._store(item))
        try:
            await asyncio.shield(storing)
        except asyncio.CancelledError:
            await asyncio.wait([storing])
            raise
        self.answered[item.seller_sku] = item

    # ---- asked by the job ----

    def age(self, seller_sku: str) -> float:
        """Seconds since the item's mark, by the database's clock when this run began."""
        return self._ages[seller_sku] + clock() - self._now

    async def found(self, seller_sku: str) -> ItemResult:
        await self.after(shown_item(self._units[seller_sku], self._paths[seller_sku]))
        self.later.discard(seller_sku)
        return self.answered[seller_sku]

    def wait(self, seller_sku: str) -> JobFailed:
        return waits(
            self._name,
            seller_sku,
            answered=(len(self.answered), len(self.plan)),
            parent=self._units[seller_sku].item_role == "parent",
            last=self._attempt >= MAX_ATTEMPTS,
        )

    def closed(self, error: ErrorItem) -> list[ItemResult]:
        """The whole send when it ends here: the items with no answer fail with `error` on exactly
        their planned paths, so the next send takes them too. One that went out keeps the code of
        a write with no answer (`unanswered_items`)."""

        def unknown(sku: str) -> ErrorItem:
            return not_applied(
                told([(CLOSED_MESSAGE, sku)], self._name, self._attempt), error.source
            )

        return [
            self.answered.get(sku)
            or failed_item(
                unit,
                self._paths[sku],
                unknown(sku) if sku in self.later else error,
            )
            for sku, unit in self._units.items()
        ]

    @property
    def took_any(self) -> bool:
        return any(taken(one) for one in self.answered.values())

    # ---- helpers ----

    def _stop(self, event: str) -> RetryableJobError:
        log.warning(event, job_run_id=str(self._ctx.job_run_id), attempt=self._ctx.attempt)
        return RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE)

    def _in_time(self) -> None:
        if clock() - self._began > TIME_STOP_S:
            raise self._stop("publish.time_stop")

    async def _item_ids(self, uow: TenantUnitOfWork) -> dict[str, uuid.UUID]:
        if not self._items:
            send = await uow.submissions.get(self._send)
            rows = [] if send is None else await uow.listing_items.for_listing(send.listing_id)
            self._items = {row.seller_sku: row.id for row in rows}
        return self._items

    async def _store(self, item: ItemResult) -> None:
        async with tenant_uow(self._ctx.tenant_id, user_id=self._user) as uow:
            send = await uow.submissions.lock_open(self._send)
            if send is None:
                log.warning("publish.late_answer_dropped", job_run_id=str(self._ctx.job_run_id))
                return
            verdicts, _states = item_rows([item])
            await uow.field_results.add_answers(
                result_rows(
                    send.id,
                    send.listing_id,
                    send.listing_version_id,
                    verdicts,
                    await self._item_ids(uow),
                )
            )
