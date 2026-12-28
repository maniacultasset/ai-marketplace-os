"""The listing snapshot service (v2-1 T15; AC6; B2, B7, D5, D6).

Pure rules plus one async writer, shared by the status sync (and later the catalog import):

- `content_digest(snapshot)`: sha256 of the canonical JSON of the neutral `digest_basis` (sorted
  keys, NFC, trimmed strings, compact). A title or attribute change moves it; price, stock,
  statuses, issues and fetch time do not (B2).
- `should_insert(new, latest, now)` (D5): a new row when there is none yet, or the digest, the
  statuses, `suppressed`, the set of issue codes, the price, the known ASIN (V2 week 2, T52) or
  the title or image the marketplace itself shows (T53, both known) changed, or the latest row is
  more than 24 h old. v2-5 W2-B (CR6): also when the read names a
  Kuinn listing the latest row does
  not (a SKU just brought into Kuinn), so its next read is recorded against the new listing.
  V2 week 2: also the first read after the SKU was not found (`missed_at`), when no row is newer
  than that miss: it proves the SKU is back, and the "gone" alert closes only on a newer row.
- `changes(new, latest)`: what moved since the latest row, `{content_paths, statuses,
  suppressed, issues_added, issues_cleared, price}` with unchanged parts left out; None on a
  SKU's first row.
- `missing_facts(new, latest, now)` (V2 week 2, T51), kept as `changes.missing_facts` while a fact
  is gone: `{fact: {had, since, confirmed}}`, with the count before it left. It is `confirmed` once,
  by the first known read `CONFIRM_AFTER` or more after the one that missed it first: Amazon may
  leave a detail out for a day. A read with no attributes, or one cut to fit its column, starts and
  confirms nothing; an open note waits. A row of an older image has no note, so what was missing
  before is never news.
- Week 1 item 6 (design 2.3): each row also carries `field_digests` (`adapters.snapshots.
  field_digests`, the same canonical JSON as `content_digest`) and the adapter's
  `normalised_errors`; either is SQL NULL when not recorded.
- `record(uow, ...)`: loads the latest rows in one query and inserts the rows that pass. Write
  protection (B7): the batch runs in a SAVEPOINT; if it fails, each row is retried in its own
  SAVEPOINT, and a row that still fails is counted `failed` and logged `snapshot.write_failed`
  (origin and counts only). `CrossTenantQueryError` always propagates; only `SQLAlchemyError` and
  `ValueError` are caught.

No marketplace field is named here (invariant 4): the price of a stored row comes through
`app.adapters.registry.snapshot_price`.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy.exc import SQLAlchemyError

from app.adapters.registry import snapshot_fact_counts, snapshot_price, snapshot_shown_keys
from app.adapters.snapshots import SnapshotRead, canonical_json, field_digests
from app.core.logging import get_logger
from app.db.guard import CrossTenantQueryError
from app.repositories.listing_health import MISSING_FACTS, LatestSnapshot

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "REFRESH_AFTER",
    "RecordCounts",
    "changes",
    "content_digest",
    "missing_facts",
    "record",
    "should_insert",
]

log = get_logger(__name__)

REFRESH_AFTER: Final = timedelta(hours=24)
"""D5: an unchanged SKU still gets a row once its latest one is older than this."""


FIX_VERIFY: Final = "fix_verify"

CONFIRM_AFTER: Final = timedelta(hours=20)
"""T51: a fact is lost when it is still gone this long after the first read without it: the next
daily read, never a second read of the same day."""


@dataclass(frozen=True, slots=True)
class RecordCounts:
    inserted: int = 0
    skipped: int = 0
    failed: int = 0


# ---- the digest (B2, D6) ----


_canonical_json = canonical_json  # the one rule, shared with the per-field digests


def content_digest(snapshot: SnapshotRead) -> bytes:
    """The 32-byte content digest of `snapshot.digest_basis`."""
    return hashlib.sha256(_canonical_json(snapshot.digest_basis).encode("utf-8")).digest()


# ---- the write rule (D5) and `changes` ----


def _codes(issues: Sequence[Mapping[str, Any]]) -> frozenset[str]:
    return frozenset(str(i["code"]) for i in issues if i.get("code") is not None)


def should_insert(
    new: SnapshotRead,
    latest: LatestSnapshot | None,
    now: datetime,
    *,
    listing_id: uuid.UUID | None = None,
    shown: Mapping[str, str] = MappingProxyType({}),
    missed_at: datetime | None = None,
) -> bool:
    """`shown`: the compare keys of `new` (`registry.snapshot_shown_keys`), as `latest.shown`."""
    if latest is None:
        return True
    return (
        (listing_id is not None and listing_id != latest.listing_id)  # CR6: newly in Kuinn
        or content_digest(new) != latest.content_digest
        or set(new.statuses) != set(latest.statuses)
        or new.suppressed != latest.suppressed
        or _codes(new.issues) != latest.issue_codes
        or new.price != latest.price
        or (None not in (new.asin, latest.asin) and new.asin != latest.asin)
        or any(latest.shown.get(part, key) != key for part, key in shown.items())
        or now - latest.fetched_at > REFRESH_AFTER
        or (
            missed_at is not None
            and latest.created_at is not None
            and latest.created_at <= missed_at
        )
    )


def _price_text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _content_paths(new: SnapshotRead, latest: LatestSnapshot) -> list[str]:
    """The changed `content` keys and `attributes.<name>` of the digest basis. The latest row's
    attributes are compared on the same names: those `new` keeps out of its digest basis (the
    offer and stock attributes) are left out of both sides."""
    paths: list[str] = []
    old_content, new_content = latest.content or {}, new.content
    for key in sorted(set(old_content) | set(new_content)):
        if _canonical_json(old_content.get(key)) != _canonical_json(new_content.get(key)):
            paths.append(key)
    basis = new.digest_basis.get("attributes", {})
    left_out = set(new.attributes) - set(basis)
    old_attrs = {k: v for k, v in (latest.attributes or {}).items() if k not in left_out}
    for name in sorted(set(old_attrs) | set(basis)):
        if _canonical_json(old_attrs.get(name)) != _canonical_json(basis.get(name)):
            paths.append(f"attributes.{name}")
    return sorted(paths)


def changes(new: SnapshotRead, latest: LatestSnapshot | None) -> dict[str, Any] | None:
    """What moved since `latest` (module docstring); None on the first row."""
    if latest is None:
        return None
    out: dict[str, Any] = {}
    paths = _content_paths(new, latest)
    if paths:
        out["content_paths"] = paths
    if set(new.statuses) != set(latest.statuses):
        out["statuses"] = {"from": sorted(latest.statuses), "to": sorted(new.statuses)}
    if new.suppressed != latest.suppressed:
        out["suppressed"] = {"from": latest.suppressed, "to": new.suppressed}
    codes = _codes(new.issues)
    added, cleared = sorted(codes - latest.issue_codes), sorted(latest.issue_codes - codes)
    if added:
        out["issues_added"] = added
    if cleared:
        out["issues_cleared"] = cleared
    if new.price != latest.price:
        out["price"] = {"from": _price_text(latest.price), "to": _price_text(new.price)}
    return out


# ---- the facts gone from the listing (T51) ----


def _waiting(note: Any) -> tuple[datetime | None, Any]:
    """`(since, had)` of a note no read has confirmed yet; `(None, None)` for anything else."""
    if not isinstance(note, Mapping) or note.get("confirmed"):
        return None, None
    try:
        at = datetime.fromisoformat(str(note.get("since")))
    except ValueError:
        return None, None
    return (at if at.tzinfo is not None else None), note.get("had")


def missing_facts(
    new: SnapshotRead, latest: LatestSnapshot | None, now: datetime, *, marketplace: str
) -> dict[str, dict[str, Any]]:
    """The facts `new` lacks that the listing had (module docstring), by fact name."""
    if latest is None:
        return {}
    had = snapshot_fact_counts(marketplace, latest.attributes)
    known = bool(new.attributes) and "attributes" not in new.truncated
    out: dict[str, dict[str, Any]] = {}
    for fact, count in snapshot_fact_counts(marketplace, new.attributes).items():
        since, before = _waiting(latest.missing_facts.get(fact))
        if since is None or not isinstance(before, int):
            if not known:
                continue
            since, before = now, had.get(fact, 0)
        if count < before:
            confirmed = known and now - since >= CONFIRM_AFTER
            out[fact] = {"had": before, "since": since.isoformat(), "confirmed": confirmed}
    return out


# ---- the writer (B7) ----


def _field_digests(snapshot: SnapshotRead) -> dict[str, str] | None:
    """`field_digests`, or None ("not recorded") should it fail: a Week 1 column never stops the
    V1 status sync's write (R1-1). One warning names only the error class."""
    try:
        return field_digests(snapshot)
    except Exception as exc:  # logged; the row is written without per-field digests
        log.warning("snapshot.field_digests_failed", error=type(exc).__name__)
        return None


def _row(
    snapshot: SnapshotRead,
    listing_id: uuid.UUID | None,
    latest: LatestSnapshot | None,
    *,
    account_id: uuid.UUID,
    marketplace: str,
    origin: str,
    now: datetime,
) -> dict[str, Any]:
    moved = changes(snapshot, latest)
    missing = missing_facts(snapshot, latest, now, marketplace=marketplace)
    if moved is not None and missing:
        moved[MISSING_FACTS] = missing
    return {
        "marketplace_account_id": account_id,
        "marketplace": marketplace,
        "seller_sku": snapshot.seller_sku,
        "asin": snapshot.asin,
        "listing_id": listing_id,
        "origin": origin,
        "product_type": snapshot.product_type,
        "statuses": list(snapshot.statuses),
        "suppressed": snapshot.suppressed,
        "suppressed_signal": snapshot.suppressed_signal,
        "attributes": snapshot.attributes,
        "issues": snapshot.issues,
        "offers": snapshot.offers,
        "content": snapshot.content,
        "content_digest": content_digest(snapshot),
        "changes": moved,
        "fetched_at": now,
        # Week 1 item 6 (design 2.3): None is SQL NULL ("not recorded"), never JSON null
        "field_digests": _field_digests(snapshot),
        "normalised_errors": (
            None if snapshot.normalised_errors is None else list(snapshot.normalised_errors)
        ),
    }


async def record(
    uow: TenantUnitOfWork,
    *,
    account_id: uuid.UUID,
    marketplace: str,
    origin: str,
    items: Sequence[tuple[SnapshotRead, uuid.UUID | None]],
    now: datetime,
    force: bool = False,
    missed_at: Mapping[str, datetime] | None = None,
) -> RecordCounts:
    """Insert the rows of `items` that pass `should_insert` (module docstring). A SKU named twice
    keeps its first read. `missed_at`: when a SKU was last known to be not found, by SKU. v2-5 CR6: `force` (origin `fix_verify` only) inserts even an unchanged,
    young read, so a fix's verify always has its own row."""
    if force and origin != FIX_VERIFY:
        raise ValueError("only a fix_verify read is forced")
    firsts: dict[str, tuple[SnapshotRead, uuid.UUID | None]] = {}
    for snapshot, listing_id in items:
        firsts.setdefault(snapshot.seller_sku, (snapshot, listing_id))
    skipped = len(items) - len(firsts)
    prior = await uow.listing_snapshots.latest_for_skus(
        account_id,
        list(firsts),
        price_of=partial(snapshot_price, marketplace),
        shown_of=partial(snapshot_shown_keys, marketplace),
    )
    rows: list[dict[str, Any]] = []
    for sku, (snapshot, listing_id) in firsts.items():
        latest = prior.get(sku)
        shown = snapshot_shown_keys(marketplace, snapshot.offers)
        if not force and not should_insert(
            snapshot,
            latest,
            now,
            listing_id=listing_id,
            shown=shown,
            missed_at=(missed_at or {}).get(sku),
        ):
            skipped += 1
            continue
        rows.append(
            _row(
                snapshot,
                listing_id,
                latest,
                account_id=account_id,
                marketplace=marketplace,
                origin=origin,
                now=now,
            )
        )
    if not rows:
        return RecordCounts(skipped=skipped)
    try:
        async with uow.session.begin_nested():
            await uow.listing_snapshots.add_many(rows)
        return RecordCounts(inserted=len(rows), skipped=skipped)
    except CrossTenantQueryError:
        raise
    except (SQLAlchemyError, ValueError):
        pass  # the batch rolled back to its savepoint; retry row by row below
    inserted = failed = 0
    for row in rows:
        try:
            async with uow.session.begin_nested():
                await uow.listing_snapshots.add_many([row])
            inserted += 1
        except CrossTenantQueryError:
            raise
        except (SQLAlchemyError, ValueError):
            failed += 1
    if failed:
        log.warning("snapshot.write_failed", origin=origin, inserted=inserted, failed=failed)
    return RecordCounts(inserted=inserted, skipped=skipped, failed=failed)
