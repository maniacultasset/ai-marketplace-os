"""What changed, field by field, for the answer of one change alert (V2 week 2, T50).

Read only: worked out from the stored reads when a person opens the alert, never stored. It is in
the answer of **one** alert (read or acknowledge), never in the list, the timeline, the alert text,
an event or a log: the values are the brand's own texts, and a list would carry them for every row.
The reads come through the caller's unit of work, so only through the brand's own rows.

**The two reads.** An alert tells what was so when it was last raised (`last_seen_at`), open or
closed, so a later send of ours never shows as the change:
- content (`CONTENT_FIELDS`): after is the newest read of that time, before the drift baseline of
  that read (the listing as Kuinn last sent it before the read, or adopted it, `drift_baselines`);
- what Amazon itself shows (T53): the same rule as the product number;
- another product number: the number the alert moved away from (`events.asin_before_raise`);
- a lost fact: the last read before it was first missing.
What was sent against what is shown (T61) is no pair of reads: `services.sent_check` tells it.
A read without any attribute is no read (`newest_read`). A change is one the alert rule counts too
(`compare.SnapshotCompare.drift_paths`): an attribute that only came or went is not named. The
price is named when it moved as well; it raises no alert of its own.

**A value** is `known`, `none` (the listing had no such value) or `not_known`: the read is no longer
stored, or Kuinn has no words for the value. With no old read, the fields are the ones the new read
noted when it was stored. A value is cut at `TEXT_MAX` characters and `ITEMS_MAX` entries, an alert
at `CHANGES_MAX` fields, each with a mark.

One alert never repeats another: the `attributes` alert leaves the title to the title alert, and
that one leaves the rest to an open `attributes` alert, unless nothing would be left to tell.
`content_named` gives the paths a content alert names, for the check of what was sent (T61), and
`content_left` the ones a later read does not show at their value from before the alert (T66).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.codes import ErrorCode

from app.adapters.registry import (
    snapshot_compared,
    snapshot_currency,
    snapshot_fact,
    snapshot_field,
    snapshot_price,
    snapshot_shown,
    snapshot_shown_keys,
    snapshot_texts,
    snapshot_twins,
)
from app.adapters.snapshots import canonical_json
from app.core.logging import get_logger
from app.services.monitoring.compare import ATTRIBUTE_PREFIX
from app.services.monitoring.events import (
    MONITOR_PUBLISH_GRACE_S,
    MONITOR_STALE_DAYS,
    asin_before_raise,
)
from app.services.monitoring.inbox import (
    ASIN_FIELD,
    ATTRIBUTES_FIELD,
    CONTENT_FIELDS,
    FACT_FIELDS,
    MONITOR_SOURCE,
    SHOWN_FIELDS,
    TITLE_FIELD,
    monitor_key,
    sku_from_key,
)

if TYPE_CHECKING:
    from app.db.models.issues import ListingIssue
    from app.db.models.listing_health import ListingSnapshot
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "CHANGES_MAX",
    "ITEMS_MAX",
    "TEXT_MAX",
    "alert_changes",
    "content_left",
    "content_named",
    "shown_value",
]

log = get_logger(__name__)

TEXT_MAX: Final = 4_000
"""The characters of one value, over all its entries."""
ITEMS_MAX: Final = 20
CHANGES_MAX: Final = 50
KNOWN, NONE, NOT_KNOWN = "known", "none", "not_known"
TITLE: Final = "title"
PRICE: Final = "price"
_ORDER: Final = (TITLE, "bullets", "description", "backend_terms", "brand", "product_type", PRICE)
SHOWN_LABELS: Final[Mapping[str, tuple[str, str]]] = {
    "title": ("Title on Amazon", "text"),
    "image": ("Main image on Amazon", "image"),
}
Change = dict[str, Any]


@dataclass(frozen=True, slots=True)
class _Read:
    """One stored read: what it is compared on, by path."""

    at: datetime
    values: Mapping[str, Any]
    noted: Sequence[str]


def shown_value(texts: Sequence[str] | None, at: datetime | None) -> dict[str, Any]:
    """One side of a change (module docstring); `texts` None is not known, empty is none."""
    if texts is None:
        return {"state": NOT_KNOWN, "texts": [], "cut": False, "read_at": at}
    kept: list[str] = []
    room = TEXT_MAX
    for text in texts[:ITEMS_MAX]:
        if room <= 0:
            break
        kept.append(text[:room])
        room -= len(text)
    cut = len(texts) > len(kept) or room < 0
    return {"state": KNOWN if kept else NONE, "texts": kept, "cut": cut, "read_at": at}


def _side(marketplace: str, path: str, read: _Read) -> list[str] | None:
    raw = read.values.get(path)
    if raw in (None, "", [], {}):
        return []
    # a value no text says is not known, never shown as JSON
    return snapshot_texts(marketplace, path, raw) or None


def _change(marketplace: str, path: str, before: _Read | None, after: _Read) -> Change:
    field, label, kind = snapshot_field(marketplace, path)
    old = None if before is None else _side(marketplace, path, before)
    new = _side(marketplace, path, after)
    if old is not None and old == new:
        old = new = None  # it moved in a part Kuinn has no words for
    return {
        "field": field,
        "label": label,
        "kind": kind,
        "before": shown_value(old, None if before is None else before.at),
        "after": shown_value(new, after.at),
    }


def _moved(before: _Read, after: _Read) -> list[str]:
    """The paths that differ, by the rule of the alert (module docstring)."""
    old, new = before.values, after.values
    paths = []
    for path in old.keys() | new.keys():
        if canonical_json(old.get(path)) == canonical_json(new.get(path)):
            continue
        one_side = path not in old or path not in new
        if one_side and (path.startswith(ATTRIBUTE_PREFIX) or path == PRICE):
            continue
        paths.append(path)
    return paths


def _told_once(marketplace: str, paths: Sequence[str]) -> list[str]:
    """`paths` in the order of the screen, each change once (`snapshot_twins`)."""
    twins = snapshot_twins(marketplace)
    once = {p for p in paths if twins.get(p) not in paths}
    place = {path: i for i, path in enumerate(_ORDER)}
    return sorted(once, key=lambda p: (place.get(p, len(place)), p))


def _own_part(field: str, paths: list[str], *, title_only: bool) -> list[str]:
    """What of `paths` this content alert names; the other one names the rest (module docstring)."""
    if field == ATTRIBUTES_FIELD:
        return [p for p in paths if p != TITLE] or paths
    if title_only:
        return [p for p in paths if p == TITLE] or paths
    return paths


def _content(
    marketplace: str, field: str, before: _Read | None, after: _Read, *, title_only: bool
) -> list[Change]:
    """The changes of a content alert. `title_only`: an open `attributes` alert tells the rest."""
    paths = [] if before is None else _told_once(marketplace, _moved(before, after))
    if not paths:
        # the old read is gone (or is not the old one any more): the names the new one noted
        before = None
        noted = _told_once(marketplace, [p for p in after.noted if p in after.values])
        content = [p for p in noted if not p.startswith(ATTRIBUTE_PREFIX)]
        paths = content or noted or ([TITLE] if field == TITLE_FIELD else [])
    named = _own_part(field, paths, title_only=title_only)
    return [_change(marketplace, path, before, after) for path in named]


def _read(marketplace: str, row: ListingSnapshot) -> _Read:
    values = snapshot_compared(marketplace, row.content, row.attributes)
    price = snapshot_price(marketplace, row.offers)
    if price is not None:
        values[PRICE] = f"{snapshot_currency(marketplace)} {price:f}"
    noted = (row.changes or {}).get("content_paths")
    names = [n for n in noted if isinstance(n, str)] if isinstance(noted, list) else []
    return _Read(row.fetched_at, values, names)


async def _content_reads(
    uow: TenantUnitOfWork, alert: ListingIssue, account_id: uuid.UUID, sku: str
) -> tuple[_Read | None, _Read, bool] | None:
    """`(before, after, title_only)` of a content alert; None when no read is left."""
    snaps, until = uow.listing_snapshots, alert.last_seen_at
    new = await snaps.newest_read(account_id, sku, stored_until=until)
    if new is None:
        return None
    # a send after that read explains nothing in it, and no read follows it yet to start from
    published = await uow.job_runs.last_publish_at([alert.listing_id], until=new.created_at)
    baselines = await snaps.drift_baselines(
        account_id,
        {sku: published.get(alert.listing_id)},
        price_of=lambda _offers: None,
        landing_s=MONITOR_PUBLISH_GRACE_S,
        until=until,
    )
    found = baselines.get(sku)
    old = None
    if found is not None and found.snapshot_id != new.id:
        old = await snaps.get(found.snapshot_id)
    title_only = False
    if alert.field_path == TITLE_FIELD:
        key = monitor_key(ATTRIBUTES_FIELD, ErrorCode.CONTENT_DRIFT, sku)
        title_only = await uow.listing_issues.open_row(alert.listing_id, key) is not None
    market = str(alert.marketplace)
    before = None if old is None or not old.attributes else _read(market, old)
    return before, _read(market, new), title_only


async def _content_changes(
    uow: TenantUnitOfWork, alert: ListingIssue, account_id: uuid.UUID, sku: str
) -> list[Change]:
    reads = await _content_reads(uow, alert, account_id, sku)
    if reads is None:
        return []
    before, after, title_only = reads
    return _content(str(alert.marketplace), alert.field_path, before, after, title_only=title_only)


async def _named(
    uow: TenantUnitOfWork, alert: ListingIssue, account_id: uuid.UUID
) -> tuple[frozenset[str], _Read] | None:
    """`content_named`, with the read from before the alert."""
    sku = sku_from_key(alert.dedupe_key)
    if sku is None:
        return None
    market = str(alert.marketplace)
    try:
        reads = await _content_reads(uow, alert, account_id, sku)
        if reads is None:
            return None
        before, after, title_only = reads
        if before is None:
            return None
        paths = _told_once(market, _moved(before, after))
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        # the class only, as in `alert_changes`
        log.warning("alert.changes_failed", alert_id=str(alert.id), error=type(exc).__name__)
        return None
    twins = snapshot_twins(market)
    named = _own_part(alert.field_path, paths, title_only=title_only)
    return frozenset(twins.get(p, p) for p in named), before


async def content_named(
    uow: TenantUnitOfWork, alert: ListingIssue, account_id: uuid.UUID
) -> frozenset[str] | None:
    """T61: the paths this content alert names, a repeated one (`snapshot_twins`) by its content
    path; None when one of its two reads is gone or unreadable, so nobody can say."""
    found = await _named(uow, alert, account_id)
    return None if found is None else found[0]


async def content_left(
    uow: TenantUnitOfWork, alert: ListingIssue, account_id: uuid.UUID, later: ListingSnapshot
) -> frozenset[str] | None:
    """T66: of the paths `content_named` gives, the ones `later` does not show at their value from
    before the alert. A value that is gone is not back; a repeated one is back in both places."""
    found = await _named(uow, alert, account_id)
    if found is None:
        return None
    named, before = found
    market = str(alert.marketplace)
    try:
        old, new = before.values, _read(market, later).values
        moved = {
            path
            for path in old.keys() | new.keys()
            if canonical_json(old.get(path)) != canonical_json(new.get(path))
        }
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        log.warning("alert.changes_failed", alert_id=str(alert.id), error=type(exc).__name__)
        return named  # nothing is known to be back
    twins = snapshot_twins(market)
    return named & {twins.get(path, path) for path in moved}


def _last(
    history: Sequence[tuple[datetime, str | None]], until: datetime, value: str | None = None
) -> tuple[datetime | None, str | None]:
    """The newest known value stored up to `until` (that very `value` when given) and its time."""
    for at, one in reversed(history):
        if at <= until and one is not None and value in (None, one):
            return at, one
    return None, None


async def _asin_change(
    uow: TenantUnitOfWork, alert: ListingIssue, account_id: uuid.UUID, sku: str
) -> list[Change]:
    raised = alert.first_seen_at
    history = (await uow.listing_snapshots.asin_history(account_id, [sku])).get(sku, [])
    passes = await uow.job_runs.monitor_watermarks(
        account_id, since=raised - timedelta(days=MONITOR_STALE_DAYS)
    )
    before, _untold = asin_before_raise(history, raised_at=raised, passes=passes)
    old_at = None if before is None else _last(history, raised, before)[0]
    new_at, after = _last(history, alert.last_seen_at)
    return [
        {
            "field": ASIN_FIELD,
            "label": "Product number (ASIN)",
            "kind": "text",
            "before": shown_value(None if before is None else [before], old_at),
            "after": shown_value(None if after is None else [after], new_at),
        }
    ]


async def _shown_change(
    uow: TenantUnitOfWork, alert: ListingIssue, account_id: uuid.UUID, sku: str, part: str
) -> list[Change]:
    raised, market = alert.first_seen_at, str(alert.marketplace)
    rows = (
        await uow.listing_snapshots.shown_history(
            account_id,
            [sku],
            shown_of=lambda offers: (
                snapshot_shown_keys(market, offers).get(part),
                snapshot_shown(market, offers).get(part),
            ),
        )
    ).get(sku, [])
    # one key can come with more than one text (another size of the image): the newest one counts
    keys = [(at, key) for at, (key, _raw) in rows]
    raws = {(at, key): raw for at, (key, raw) in rows}
    passes = await uow.job_runs.monitor_watermarks(
        account_id, since=raised - timedelta(days=MONITOR_STALE_DAYS)
    )
    key, _untold = asin_before_raise(keys, raised_at=raised, passes=passes)
    before = (None, None) if key is None else _last(keys, raised, key)
    sides = []
    for at, one in (before, _last(keys, alert.last_seen_at)):
        raw = None if at is None else raws.get((at, one))
        sides.append(shown_value(None if raw is None else [raw], at))
    label, kind = SHOWN_LABELS[part]
    return [
        {
            "field": alert.field_path,
            "label": label,
            "kind": kind,
            "before": sides[0],
            "after": sides[1],
        }
    ]


def _missing_since(notes: Sequence[tuple[datetime, Mapping[str, Any]]], fact: str) -> datetime | None:  # fmt: skip
    """When the newest confirmed loss of `fact` among `notes` was read first."""
    for _at, noted in reversed(notes):
        note = noted.get(fact)
        if isinstance(note, Mapping) and note.get("confirmed") is True:
            try:
                since = datetime.fromisoformat(str(note.get("since")))
            except ValueError:
                return None
            return since if since.tzinfo is not None else None
    return None


async def _fact_change(
    uow: TenantUnitOfWork, alert: ListingIssue, account_id: uuid.UUID, sku: str, fact: str
) -> list[Change]:
    snaps, market = uow.listing_snapshots, str(alert.marketplace)
    history = (await snaps.missing_facts_history(account_id, [sku])).get(sku, [])
    since = _missing_since([n for n in history if n[0] <= alert.first_seen_at], fact)
    old = None if since is None else await snaps.newest_read(account_id, sku, fetched_before=since)
    new = await snaps.newest_read(account_id, sku, stored_until=alert.last_seen_at)
    label, kind, had = snapshot_fact(market, fact, None if old is None else old.attributes)
    left = [] if new is None else snapshot_fact(market, fact, new.attributes)[2]
    return [
        {
            "field": alert.field_path,
            "label": label,
            "kind": kind,
            "before": shown_value(had or None, None if old is None else old.fetched_at),
            "after": shown_value(
                None if new is None else left, None if new is None else new.fetched_at
            ),
        }
    ]


async def alert_changes(
    uow: TenantUnitOfWork, alert: ListingIssue
) -> tuple[list[Change] | None, bool | None]:
    """`(changes, cut)` of one alert (module docstring), `cut` when it has more than
    `CHANGES_MAX`; `(None, None)` for an alert that is no change, and when no read is left to tell
    it from. Never an error over the content of a stored read: the alert itself must open."""
    sku = sku_from_key(alert.dedupe_key)
    code = ErrorCode.CONTENT_DRIFT.value
    if alert.source != MONITOR_SOURCE or alert.error_code != code or sku is None:
        return None, None
    listing = await uow.listings.get(alert.listing_id)
    if listing is None or listing.marketplace_account_id is None:
        return None, None
    fact = {field: name for name, field in FACT_FIELDS.items()}.get(alert.field_path)
    part = {field: name for name, field in SHOWN_FIELDS.items()}.get(alert.field_path)
    if alert.field_path in CONTENT_FIELDS:
        tell = _content_changes
    elif part is not None:
        tell = partial(_shown_change, part=part)
    elif alert.field_path == ASIN_FIELD:
        tell = _asin_change
    elif fact is not None:
        tell = partial(_fact_change, fact=fact)
    else:
        return None, None
    try:
        found = await tell(uow, alert, listing.marketplace_account_id, sku)
    except (TypeError, ValueError, KeyError, AttributeError) as exc:
        # the class only: the error or its frames could carry the brand's text
        log.warning("alert.changes_failed", alert_id=str(alert.id), error=type(exc).__name__)
        return None, None
    return (found[:CHANGES_MAX], len(found) > CHANGES_MAX) if found else (None, None)
