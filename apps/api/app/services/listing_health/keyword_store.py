"""The scan store's keyword hook (v2-6 T29, keyword half; V2-W2-0047-DESIGN 6.5; CODE-PLAN CD7).

- `keyword_target(...)`: where a scan's keyword set goes, decided when the scan inputs are
  built, or None (no set). No set when `KEYWORDS_ENABLED` is off for the job's tenant, for a
  `creation_gate` scan (`NO_SET_REASONS`), when the target has no Kuinn listing
  (an imported SKU's snapshot), or when the listing had no current version
  (`keyword_set.skipped`, the scan is kept). The set's `listing_version_id` is the version the
  scan read: a draft target's own `listing_version_id` (so an edit landing between the enqueue
  and the inputs reads `stale`, never a set labelled with content it did not see), and for a
  snapshot target the listing's current version at input time (CD7; an edit landing during the
  scan reads `stale`).
- `store_keyword_set(uow, scan_id, target, keywords, engine_version)`: one row for a trusted
  report that carries a keyword part; nothing when the part is absent or was dropped
  (engine-neutral). A scan with too little data to rate (`rated` False: a live read that came back
  without its copy) never takes the place of an earlier set: its coverage would say that no
  keyword is used. With no earlier set it is stored. The kept set then reads `stale` once the
  version moves, which is true.
- `copy_keyword_set(uow, scan_id, target, source_scan_id)`: a reused scan copies the source
  scan's set under its own `scan_id`, `listing_version_id` and `snapshot_id` (never the
  source's); nothing when the source has no set.
- `keyword_answer(target, found=...)`: what the scan's job keeps in its result (`KEYWORD_ANSWER`)
  about its own look for keywords: `none` when the engine gave no keywords a repeat of the same
  scan would give (no part, a dropped one, or a scan too thin to rate), else `found`; nothing for
  a scan that did not look (no target).

Which scan is reused while keywords are on (`HealthScanRepository.reusable`, `need_answer`): for a
listing whose category has a pack, only a scan that has a set, or whose job says `none`. So a scan
that never looked (made before the switch went on, or a fix's rescore) is not copied: the next
scan is a new, paid one, once. A listing the engine gives no keywords for pays for that one scan
too and then reuses it, as its copies carry the same answer; it never pays per click. A set the
database refused (`keyword_set.write_failed`) leaves neither, so the next scan is a new one. A
`creation_gate` scan never has a set and is never reused here, pack or not.

Both run inside the scan's fenced terminal transaction, after the scan row (the set's FK), in a
SAVEPOINT: a database or value error is logged (`keyword_set.write_failed`) and swallowed, so a
paid, trusted scan is never lost to its keyword part (D17). A cross-tenant write is re-raised.
Neither writes `agent_runs`: the scan's records were committed before (invariant 7).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from mkos_schemas.health import KeywordIntel
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ConflictError
from app.core.logging import get_logger
from app.db.guard import CrossTenantQueryError
from app.db.models.market import ListingKeywordSet
from app.repositories.listing_health import KEYWORD_ANSWER, NO_KEYWORDS
from app.services.listing_health.keyword_part import stored_part

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "KEYWORDS_FLAG",
    "NO_SET_REASONS",
    "KeywordTarget",
    "copy_keyword_set",
    "keyword_answer",
    "keyword_target",
    "store_keyword_set",
]

log = get_logger(__name__)

KEYWORDS_FLAG: Final = "KEYWORDS_ENABLED"
# the creation gate scores a draft before it exists for the seller: its keywords are never kept.
# `fix_verify` is not here: its scan job (`listing_health.verify`) reads the published listing's
# fresh snapshot, so it stores a set like any snapshot scan. The fix job's own rescores (also
# reason `fix_verify`) score a proposed version and never reach this hook: `health_fix_job`
# passes no keyword target to `store_report` (and `check_report` leaves the part unchecked).
NO_SET_REASONS: Final = frozenset({"creation_gate"})


@dataclass(frozen=True, slots=True)
class KeywordTarget:
    """The Kuinn listing a scan's set belongs to, the version the scan read (module docstring),
    and the scanned snapshot (None for a draft target)."""

    listing_id: uuid.UUID
    listing_version_id: uuid.UUID
    snapshot_id: uuid.UUID | None = None


def keyword_target(
    *,
    enabled: bool,
    reason: str,
    listing_id: uuid.UUID | None,
    current_version_id: uuid.UUID | None,
    snapshot_id: uuid.UUID | None,
    scanned_version_id: uuid.UUID | None = None,
) -> KeywordTarget | None:
    """Where this scan's set goes, or None (module docstring). `scanned_version_id` is a draft
    target's own version; a snapshot target passes None and takes `current_version_id`."""
    if not enabled or reason in NO_SET_REASONS or listing_id is None:
        return None
    version = scanned_version_id if scanned_version_id is not None else current_version_id
    if version is None:
        log.info("keyword_set.skipped", listing_id=str(listing_id), cause="no_current_version")
        return None
    return KeywordTarget(listing_id, version, snapshot_id)


def keyword_answer(target: KeywordTarget | None, *, found: bool) -> dict[str, dict[str, str]]:
    """The part of the scan job's result that says whether this scan's look for keywords found
    any, for the version its set would name; empty when it did not look (module docstring)."""
    if target is None:
        return {}
    return {
        KEYWORD_ANSWER: {
            "answer": "found" if found else NO_KEYWORDS,
            "listing_version_id": str(target.listing_version_id),
        }
    }


async def _insert(uow: TenantUnitOfWork, row: ListingKeywordSet) -> bool:
    # the scan's own pending writes are flushed first, so their failure stays the scan's (as
    # `workers/status_sync._record_snapshots`); only the set's insert runs in the SAVEPOINT
    await uow.session.flush()
    try:
        async with uow.session.begin_nested():
            await uow.keyword_sets.add(row)
    except CrossTenantQueryError:
        raise
    except (SQLAlchemyError, ValueError, ConflictError) as exc:
        log.warning(
            "keyword_set.write_failed",
            scan_id=str(row.scan_id),
            listing_id=str(row.listing_id),
            error=type(exc).__name__,
        )
        return False
    return True


async def _kept(uow: TenantUnitOfWork, target: KeywordTarget, *, rated: bool) -> bool:
    """True when an earlier set stays because this scan could not be rated (module docstring)."""
    if rated or await uow.keyword_sets.latest(target.listing_id) is None:
        return False
    log.info("keyword_set.kept", listing_id=str(target.listing_id), cause="insufficient_data")
    return True


async def store_keyword_set(
    uow: TenantUnitOfWork,
    scan_id: uuid.UUID,
    target: KeywordTarget | None,
    keywords: KeywordIntel | None,
    *,
    engine_version: str,
    rated: bool = True,
) -> bool:
    """One set for a trusted keyword part; False when nothing was written."""
    if target is None or keywords is None or await _kept(uow, target, rated=rated):
        return False
    clusters, coverage = stored_part(keywords)
    return await _insert(
        uow,
        ListingKeywordSet(
            listing_id=target.listing_id,
            scan_id=scan_id,
            listing_version_id=target.listing_version_id,
            snapshot_id=target.snapshot_id,
            engine_version=engine_version,
            clusters=clusters,
            coverage=coverage,
        ),
    )


async def copy_keyword_set(
    uow: TenantUnitOfWork,
    scan_id: uuid.UUID,
    target: KeywordTarget | None,
    source_scan_id: uuid.UUID,
    *,
    rated: bool = True,
) -> bool:
    """The source scan's set again, as this scan's; False when nothing was written."""
    if target is None or await _kept(uow, target, rated=rated):
        return False
    source = await uow.keyword_sets.for_scan(source_scan_id)
    if source is None or source.listing_id != target.listing_id:
        return False
    return await _insert(
        uow,
        ListingKeywordSet(
            listing_id=target.listing_id,
            scan_id=scan_id,
            listing_version_id=target.listing_version_id,
            snapshot_id=target.snapshot_id,
            engine_version=source.engine_version,
            clusters=list(source.clusters or []),
            coverage=list(source.coverage or []),
        ),
    )
