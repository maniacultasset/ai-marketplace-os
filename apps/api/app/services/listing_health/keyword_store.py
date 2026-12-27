"""The scan store's keyword hook (v2-6 T29, keyword half; V2-W2-0047-DESIGN 6.5; CODE-PLAN CD7).

- `keyword_target(...)`: where a scan's keyword set goes, decided when the scan inputs are
  built, or None (no set). No set when `KEYWORDS_ENABLED` is off for the job's tenant, when the
  target has no Kuinn listing
  (an imported SKU's snapshot), or when the listing had no current version
  (`keyword_set.skipped`, the scan is kept). The set's `listing_version_id` is the version the
  scan read: a draft target's own `listing_version_id` (so an edit landing between the enqueue
  and the inputs reads `stale`, never a set labelled with content it did not see), and for a
  snapshot target the listing's current version at input time (CD7; an edit landing during the
  scan reads `stale`).
- `store_keyword_set(uow, scan_id, target, keywords, engine_version)`: one row for a trusted
  report that carries a keyword part; nothing when the part is absent or was dropped
  (engine-neutral). A scan that read no copy at all (`KeywordTarget.copy_read` False: a live read
  that came back without title, bullets and description) stores no set, whatever its rating: its
  coverage would say that no keyword is used, when the copy was not read. A scan with too little
  data to rate (`rated` False) never takes the place of an earlier set; with no earlier set it is
  stored. The kept set then reads `stale` once the version moves, which is true.
- `copy_keyword_set(uow, scan_id, target, source_scan_id)`: a reused scan copies the source
  scan's set under its own `scan_id`, `listing_version_id` and `snapshot_id` (never the
  source's); nothing when the source has no set.
- `keyword_answer(target, sent=..., rated=...)`: what the scan's job keeps in its result
  (`KEYWORD_ANSWER`) about its own look for keywords: `thin` when the scan read no copy, or sent
  keywords but was too thin to rate, so it says nothing about the listing's keywords; `none` when
  the engine gave none (no part, or a dropped one); else `found`; nothing for a scan that did not
  look (no target). `copied_answer(...)` is a copy's: its source's own. Only `none` is told to the
  seller as "found no keywords" (`HealthScanRepository.found_no_keywords`).
- `log_missing_part(...)`: one `health_scan.keywords_missing` line for a new score of a category
  with a pack that came back without a keyword part; a copy logs none.

Which scan is reused while keywords are on (`HealthScanRepository.reusable`, `need_answer`): for a
listing whose category has a pack, only a scan that has a set, or whose job says `none` or `thin`
(the same input would give the same; a later live read with the copy is another input). So a scan
that never looked (made before the switch went on, or a fix's rescore) is not copied: the next
scan is a new, paid one, once. A listing the engine gives no keywords for pays for that one scan
too and then reuses it, as its copies carry the same answer; it never pays per click. A set the
database refused (`keyword_set.write_failed`) leaves neither, so the next scan is a new one. A
`creation_gate` scan is reused by the same rule: `workers/creation_gate` stores its set, and its
answer in the draft's own job, in the transaction that saves the version. One made while keywords
were off has neither.

The fix job's own rescores (reason `fix_verify`) score a proposed version and never reach this
hook: `health_fix_job` passes no keyword target to `store_report`, and `check_report` leaves the
part unchecked. The scan job after a publish (`listing_health.verify`, also `fix_verify`) reads the
live listing's fresh snapshot, so it stores a set like any snapshot scan.

Both run inside the scan's fenced terminal transaction, after the scan row (the set's FK), in a
SAVEPOINT: a database or value error is logged (`keyword_set.write_failed`) and swallowed, so a
paid, trusted scan is never lost to its keyword part (D17). A cross-tenant write is re-raised.
Neither writes `agent_runs`: the scan's records were committed before (invariant 7).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from mkos_schemas.health import HealthReport, KeywordIntel
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import ConflictError
from app.core.logging import get_logger
from app.db.guard import CrossTenantQueryError
from app.db.models.market import ListingKeywordSet
from app.repositories.listing_health import KEYWORD_ANSWER, NO_KEYWORDS, THIN_SCAN
from app.services.listing_health import report_fields as rf
from app.services.listing_health.keyword_part import stored_part

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "KEYWORDS_FLAG",
    "KeywordTarget",
    "copied_answer",
    "copy_keyword_set",
    "keyword_answer",
    "keyword_target",
    "log_missing_part",
    "store_keyword_set",
]

log = get_logger(__name__)

KEYWORDS_FLAG: Final = "KEYWORDS_ENABLED"
CATEGORY_CHECK: Final = "A06"  # filed under the right category


@dataclass(frozen=True, slots=True)
class KeywordTarget:
    """The Kuinn listing a scan's set belongs to, the version the scan read (module docstring),
    the scanned snapshot (None for a draft target), and whether the scan read any copy."""

    listing_id: uuid.UUID
    listing_version_id: uuid.UUID
    snapshot_id: uuid.UUID | None = None
    copy_read: bool = True


def keyword_target(
    *,
    enabled: bool,
    listing_id: uuid.UUID | None,
    current_version_id: uuid.UUID | None,
    snapshot_id: uuid.UUID | None,
    scanned_version_id: uuid.UUID | None = None,
    copy_read: bool = True,
) -> KeywordTarget | None:
    """Where this scan's set goes, or None (module docstring). `scanned_version_id` is a draft
    target's own version; a snapshot target passes None and takes `current_version_id`."""
    if not enabled or listing_id is None:
        return None
    version = scanned_version_id if scanned_version_id is not None else current_version_id
    if version is None:
        log.info("keyword_set.skipped", listing_id=str(listing_id), cause="no_current_version")
        return None
    return KeywordTarget(listing_id, version, snapshot_id, copy_read)


def _answer(target: KeywordTarget, answer: str) -> dict[str, dict[str, str]]:
    version = str(target.listing_version_id)
    return {KEYWORD_ANSWER: {"answer": answer, "listing_version_id": version}}


def keyword_answer(
    target: KeywordTarget | None, *, sent: bool, rated: bool
) -> dict[str, dict[str, str]]:
    """The part of the scan job's result that says what this scan's look for keywords found, for
    the version its set would name; empty when it did not look (module docstring)."""
    if target is None:
        return {}
    if not target.copy_read or (sent and not rated):
        return _answer(target, THIN_SCAN)
    return _answer(target, "found" if sent else NO_KEYWORDS)


def copied_answer(
    target: KeywordTarget | None, *, has_set: bool, source_result: Any
) -> dict[str, dict[str, str]]:
    """`keyword_answer` for a reused scan: `found` when its source has a set to copy, else what the
    source's job (`source_result`, its `result_json`) said."""
    if target is None:
        return {}
    said = source_result.get(KEYWORD_ANSWER) if isinstance(source_result, dict) else None
    thin = not target.copy_read or (isinstance(said, dict) and said.get("answer") == THIN_SCAN)
    return _answer(target, "found" if has_set else THIN_SCAN if thin else NO_KEYWORDS)


def log_missing_part(
    target: KeywordTarget | None,
    report: object,
    trusted: HealthReport,
    scan_id: uuid.UUID,
    pack_version: int | None,
) -> None:
    """`report`: the engine's own, before a bad part was dropped (`health_scan.keywords_dropped`).
    The category has a pack, so this score should have found keywords. A failing A06 (filed under
    the wrong category) explains it; anything else is the engine's own fault."""
    if target is None or pack_version is None or getattr(report, "keywords", None) is not None:
        return
    category = rf.check_results(trusted).get(CATEGORY_CHECK)
    log.info(
        "health_scan.keywords_missing",
        scan_id=str(scan_id),
        listing_id=str(target.listing_id),
        engine_version=trusted.engine_version,
        category_pack_version=pack_version,
        category_check=None if category is None else rf.result_status(category),
    )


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


async def _too_thin(uow: TenantUnitOfWork, target: KeywordTarget, *, rated: bool) -> bool:
    """True when this scan stores no set of its own, because it read no copy, or could not be rated
    and an earlier set stays (module docstring)."""
    if not target.copy_read:
        log.info("keyword_set.skipped", listing_id=str(target.listing_id), cause="copy_not_read")
        return True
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
    if target is None or keywords is None or await _too_thin(uow, target, rated=rated):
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
    if target is None or await _too_thin(uow, target, rated=rated):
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
