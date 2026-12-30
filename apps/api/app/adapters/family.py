"""A family sent one item at a time, with a record of every item.

On a marketplace that takes one item per call (`MarketplaceAdapter.one_by_one`) the publish job
gives `send_family` a plan and a `Steps`. The adapter asks `before` in front of each write and tells
`after` each answer, so the job can save both and a later run goes on where this one stopped. The
adapter knows nothing of the database; the job knows nothing of the calls.

- `Plan`: by seller SKU the field paths a change sends, or None for the whole item.
- The sentences here are the ones a seller reads about an item that was not sent or not answered.
  A report keeps one message for each path over all items, so each is said once, on the listing,
  and names its SKUs (`names`).
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from typing import Final, Literal, Protocol

from mkos_schemas.codes import ERROR_CODE_META, ErrorCode
from mkos_schemas.enums import ErrorSource, ItemMarketplaceState, RetryClass
from mkos_schemas.errors import ErrorItem
from mkos_schemas.publish import FieldResult, ItemResult

from app.adapters.base import MAX_ATTEMPTS, AdapterItem

Plan = Mapping[str, Sequence[str] | None]
NAMED_MAX: Final = 3

CLOSED_MESSAGE: Final = (
    "{name} did not answer for the SKU {skus} and does not show it. Press Publish to send it again."
)
NOT_SENT_MESSAGE: Final = (
    "Not sent yet, because {name} stopped answering before them: {skus}. Send again to add them."
)
NOT_FOUND_MESSAGE: Final = (
    "{name} does not find {skus}, so their change was not made. Check them in your {name} seller "
    "account."
)
LAST_SEND_STEP: Final = (
    "This version was sent 3 times, so it cannot be sent again. Edit the text and save it as a new "
    "version, then approve and publish it."
)
"""What follows the last send of a version (`publish_gate`): only a new version goes on."""
REFUSED_STEP: Final = (
    "Another part of this send was refused. Correct that first, then approve and publish. Kuinn "
    "sends what is missing too."
)
"""What follows a send that was refused in part: the same version is not sent again."""
CLOSED_ONLY: Final = "{name} did not answer for the SKU {skus} and does not show it."
_WITH_NO_STEP: Final[Mapping[str, str]] = {
    CLOSED_MESSAGE: CLOSED_ONLY,
    NOT_SENT_MESSAGE: "Not sent, because {name} stopped answering before them: {skus}.",
}


def told(
    parts: Iterable[tuple[str, str]], name: str, attempt: int, *, refused: bool = False
) -> str:
    """`parts` (a sentence, the SKUs it names) as one message of send number `attempt` of the
    version. Where the version cannot be sent again no sentence asks for it: `LAST_SEND_STEP` ends
    them all on the last send, `REFUSED_STEP` where another item was `refused`."""
    step = LAST_SEND_STEP if attempt >= MAX_ATTEMPTS else REFUSED_STEP if refused else None
    own = {} if step is None else _WITH_NO_STEP
    parts = list(parts)
    words = [own.get(text, text).format(name=name, skus=skus) for text, skus in parts]
    if step is not None and any(text in own for text, _ in parts):
        words.append(step)
    return " ".join(words)


Step = Literal["write", "not_shown"]
"""`write`: write it now. `not_shown`: it went out in an earlier run, got no answer, and the
marketplace still does not show it, so this send ends without it."""


class Steps(Protocol):
    """What the publish job keeps of a family's send, item by item."""

    @property
    def answered(self) -> Mapping[str, ItemResult]:
        """The items an earlier run of this send has an answer for: never written again."""
        ...

    @property
    def later(self) -> Collection[str]:
        """The items to come to last: they went out in an earlier run and got no answer."""
        ...

    @property
    def started(self) -> bool:
        """Whether an earlier run wrote any item of this send."""
        ...

    async def before(self, seller_sku: str) -> ItemResult | Step:
        """Called in front of an item's write: whether to write it, or its result when it is known
        by now. It raises when this run may not write any more."""
        ...

    async def again(self, seller_sku: str, tries: int) -> bool:
        """The marketplace could not be reached, so nothing left Kuinn: whether to try the same
        write again now, after `tries` of them."""
        ...

    async def after(self, item: ItemResult) -> None:
        """The marketplace's answer for one item."""
        ...


def taken(item: ItemResult) -> bool:
    """The marketplace took the item, or a part of it."""
    return any(f.status == "succeeded" for f in item.fields)


def refused_part(items: Iterable[ItemResult]) -> bool:
    """A part of `items` was refused for good: only a corrected version carries it again."""
    errors = [f.error for item in items for f in item.fields if f.status == "failed"]
    return any(error is not None and not error.retryable for error in errors)


def names(skus: Sequence[str]) -> str:
    rest = len(skus) - NAMED_MAX
    return ", ".join(skus[:NAMED_MAX]) + (f" and {rest} more" if rest > 0 else "")


def not_applied(message: str, source: ErrorSource, field: str = "listing") -> ErrorItem:
    """An item that is not on the marketplace yet and may be sent again as it is."""
    meta = ERROR_CODE_META[ErrorCode.SUBMISSION_NOT_APPLIED]
    return ErrorItem(
        field=field,
        error_code=ErrorCode.SUBMISSION_NOT_APPLIED,
        message=message,
        source=source,
        retryable=True,
        error_class=meta.error_class,
        retry_class=RetryClass.AUTO_RETRY,
    )


def failed_item(unit: AdapterItem, paths: Sequence[str], error: ErrorItem) -> ItemResult:
    """`unit` with every one of `paths` failed, so a later send takes exactly these."""
    return ItemResult(
        product_id=unit.product_id,
        seller_sku=unit.seller_sku,
        marketplace_state=ItemMarketplaceState.NOT_SUBMITTED,
        fields=[
            FieldResult(field=p, status="failed", error=error.model_copy(update={"field": p}))
            for p in sorted(set(paths))
        ],
    )
