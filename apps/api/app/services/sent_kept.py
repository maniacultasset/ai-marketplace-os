"""The differences the seller accepted: "keep the marketplace's version" (v2 week 2 T66). Pure.

One accepted difference is one `listing_issues` row of the monitor, opened and put away in one
transaction (`services.sent_keep`): field `sent_kept`, key
`monitor|sent_kept|CONTENT_DRIFT|kept:<path>|<digest>|<sku>`, where `digest` is the one of what the
marketplace showed. It is a record, not an alert: no list, count or answer shows it
(`repositories.listing_issues.issue_in_inbox`).

It holds for that item, that field and that very value, and until the field is sent again
(`since`): another value on the marketplace, or a new send of the field, is told as before."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.codes import ErrorCode

from app.adapters.snapshots import SentField, value_digest
from app.repositories.listing_issues import KEPT_FIELD, NewIssue
from app.services.monitoring.compare import ATTRIBUTE_PREFIX
from app.services.monitoring.inbox import (
    MONITOR_SOURCE,
    PRODUCT_TYPE_PATH,
    ListingRef,
    monitor_issue,
)

if TYPE_CHECKING:
    from app.db.models.issues import ListingIssue

__all__ = [
    "KEPT_FIELD",
    "KEPT_TEXT",
    "Kept",
    "can_keep",
    "kept_at",
    "kept_issue",
    "kept_key",
    "kept_of",
    "with_kept",
]

DIFFERS: Final = frozenset({"different", "missing_on_amazon"})
KEPT_TEXT: Final = "The seller kept what the marketplace shows for this field."
_PREFIX: Final = f"{MONITOR_SOURCE}|{KEPT_FIELD}|{ErrorCode.CONTENT_DRIFT.value}|kept:"
_DIGEST: Final = 32

Kept = Mapping[tuple[str, str, str], datetime]
"""`(SKU, path, digest)` -> when the seller kept it."""


def _digest(field: SentField) -> str:
    return value_digest(list(field.amazon))[:_DIGEST]


def kept_key(sku: str, field: SentField) -> str:
    """The SKU is last: it may hold `|`."""
    return f"{_PREFIX}{field.path}|{_digest(field)}|{sku}"


def kept_of(rows: Iterable[ListingIssue]) -> dict[tuple[str, str, str], datetime]:
    """The accepted differences among one listing's rows."""
    out: dict[tuple[str, str, str], datetime] = {}
    for row in rows:
        if not row.dedupe_key.startswith(_PREFIX) or row.resolved_at is None:
            continue
        path, digest, sku = row.dedupe_key.removeprefix(_PREFIX).split("|", 2)
        out[(sku, path, digest)] = max(
            row.resolved_at, out.get((sku, path, digest), row.resolved_at)
        )
    return out


def with_kept(
    kept: Kept, new: Iterable[tuple[str, SentField]], at: datetime
) -> dict[tuple[str, str, str], datetime]:
    """`kept` and what the seller keeps now, by `(SKU, field)`."""
    return {**kept, **{(sku, field.path, _digest(field)): at for sku, field in new}}


def can_keep(field: SentField) -> bool:
    """A difference of the listing's content. The price is no part of it: no alert tells one."""
    return field.result in DIFFERS and (
        field.path == PRODUCT_TYPE_PATH or field.path.startswith(ATTRIBUTE_PREFIX)
    )


def kept_at(field: SentField, sku: str, item: Mapping[str, Any], kept: Kept) -> datetime | None:
    """When the seller kept this difference; None when it is not kept (any more). `item` is what
    was sent of the SKU (`sent_check.added_up`), with the time each part was last sent."""
    if not can_keep(field):
        return None
    at = kept.get((sku, field.path, _digest(field)))
    since = item.get("since") or {}
    sent = since.get(field.path.removeprefix(ATTRIBUTE_PREFIX))
    return at if at is not None and (sent is None or at > sent) else None


def kept_issue(listing: ListingRef, sku: str, field: SentField) -> NewIssue:
    issue = monitor_issue(
        listing,
        code=ErrorCode.CONTENT_DRIFT,
        field_path=KEPT_FIELD,
        seller_sku=sku,
        job_id=None,
        message=KEPT_TEXT,
    )
    return replace(issue, dedupe_key=kept_key(sku, field))
