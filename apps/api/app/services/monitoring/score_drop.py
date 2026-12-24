"""The score-drop rules, pure (v2-4 T13 rule half; PLAN AC7, AC11, D11; CODE-PLAN B1, CD10).

`on_scan_stored(uow, scan_id)` is the store hook (V2-W2 design 6.5): `store_report` (and so
`copy_reused`) calls it in the scan's fenced terminal transaction, after the row is written, when
monitoring is on for the tenant. It runs in a SAVEPOINT: a database, value or mapped domain error
(a repository turns a refused write into `ConflictError`) is logged `monitor.score_drop_failed`
and skipped, so a paid, trusted scan is never lost;
`CrossTenantQueryError` is re-raised. It writes `listing_issues` only, never `agent_runs`.

- `opens_drop`: a stored `monitor` scan that `succeeded` on a Kuinn listing opens
  `HEALTH_SCORE_DROP` when its score is at least `MONITOR_SCORE_DROP` below its baseline (the
  SKU's previous succeeded snapshot scan on the same rubric, equal `checks_version`,
  `engine_version` and `category_pack_version`, that rated other content: a score, not `insufficient_data`, another
  snapshot; `HealthScanRepository.previous_for_sku`: a pin move is never a drop). No baseline
  (the first scan after switch-on or a pin move is a baseline only), a `failed` / `unavailable`
  scan, an `insufficient_data` scan, another reason (a seller's manual scan returned to the
  monitor opens nothing, CD10) or an imported SKU: nothing.
- `plan_score_drop`: that row (field `listing`, the dropping scan's job as `job_id`), skipped when
  the key's `last_seen_at` is at or after the scan's `created_at` (a replayed store, B1).
- `drop_closes`: an open drop closes (`revalidated_clean`) on a later succeeded scan of the SKU,
  of any reason, **whose target snapshot is fresh** (`snapshot_fresh`: its `created_at` is after
  the alert's `last_seen_at`, design 5.4; a draft scan has no snapshot and never counts; a
  `copy_reused` copy counts only through its own snapshot), and whose score is back within
  `MONITOR_DROP_CLOSE` (9) points of the drop's baseline (AC7: a 9.5 drop stays open); an
  `insufficient_data` scan never closes one. When that
  baseline cannot be resolved (the dropping scan's job row was pruned) or is on another rubric
  than this scan (`same_rubric`), the fallback closes on a succeeded scan that does not itself
  drop by `MONITOR_SCORE_DROP` against its own same-rubric predecessor (none: it closes, as the
  scores cannot be compared).
- `score_drop_event`: the timeline event of a dropping scan, with its score and baseline.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Final, Protocol

from mkos_schemas.codes import ErrorCode
from mkos_schemas.health import INSUFFICIENT_DATA
from sqlalchemy.exc import SQLAlchemyError

from app.core.errors import DomainError
from app.core.logging import get_logger
from app.db.guard import CrossTenantQueryError
from app.repositories.listing_issues import NewIssue
from app.services.monitoring.events import (
    EVENT_SEVERITY,
    MONITOR_DROP_CLOSE,
    MONITOR_SCORE_DROP,
    MonitorEvent,
    MonitorEventKind,
)
from app.services.monitoring.inbox import (
    LISTING_FIELD,
    MONITOR_SOURCE,
    ListingRef,
    monitor_issue,
    monitor_key,
)

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "REVALIDATED_CLEAN",
    "drop_closes",
    "drop_of",
    "on_scan_stored",
    "opens_drop",
    "plan_score_drop",
    "same_rubric",
    "score_drop_event",
    "score_drop_key",
    "snapshot_fresh",
]

log = get_logger(__name__)

MONITOR_REASON: Final = "monitor"
SUCCEEDED: Final = "succeeded"
REVALIDATED_CLEAN: Final = "revalidated_clean"


def drop_of(score: Decimal | None, baseline: Decimal | None) -> Decimal | None:
    """`baseline - score`, None when either is missing or not finite."""
    if score is None or baseline is None:
        return None
    if not (score.is_finite() and baseline.is_finite()):
        return None
    return baseline - score


def opens_drop(
    *,
    reason: str,
    status: str,
    score: Decimal | None,
    baseline: Decimal | None,
    kuinn: bool,
    band: str | None = None,
) -> bool:
    """A succeeded `monitor` scan of a Kuinn listing that rated the content (not the contract's
    `insufficient_data`) and fell `MONITOR_SCORE_DROP` or more below its baseline."""
    if reason != MONITOR_REASON or status != SUCCEEDED or not kuinn:
        return False
    if band == INSUFFICIENT_DATA:
        return False
    drop = drop_of(score, baseline)
    return drop is not None and drop >= MONITOR_SCORE_DROP


def score_drop_key(seller_sku: str) -> str:
    return monitor_key(LISTING_FIELD, ErrorCode.HEALTH_SCORE_DROP, seller_sku)


def plan_score_drop(
    *,
    listing: ListingRef,
    seller_sku: str,
    scan_created_at: datetime,
    seen_at: datetime | None,
    job_id: uuid.UUID | None,
) -> NewIssue | None:
    """The `HEALTH_SCORE_DROP` row of a scan `opens_drop` accepted, or None for a replay."""
    if seen_at is not None and seen_at >= scan_created_at:
        return None
    return monitor_issue(
        listing,
        code=ErrorCode.HEALTH_SCORE_DROP,
        field_path=LISTING_FIELD,
        seller_sku=seller_sku,
        job_id=job_id,
    )


def drop_closes(
    *,
    status: str,
    score: Decimal | None,
    drop_baseline: Decimal | None,
    own_baseline: Decimal | None,
    band: str | None = None,
) -> bool:
    """Does a later scan close an open drop (module docstring)? `drop_baseline` is the baseline
    of the scan that dropped (None when unresolvable); `own_baseline` this scan's predecessor.
    With a baseline, AC7's "within 9 points" is a drop of at most `MONITOR_DROP_CLOSE`; the
    fallback (CODE-PLAN B1) closes unless this scan itself drops by `MONITOR_SCORE_DROP`."""
    if status != SUCCEEDED or score is None or not score.is_finite():
        return False
    if band == INSUFFICIENT_DATA:  # not enough data never revalidates the content as clean
        return False
    if drop_baseline is not None:
        drop = drop_of(score, drop_baseline)
        return drop is not None and drop <= MONITOR_DROP_CLOSE
    drop = drop_of(score, own_baseline)
    return drop is None or drop < MONITOR_SCORE_DROP


class _Rubric(Protocol):
    @property
    def checks_version(self) -> int | None: ...

    @property
    def engine_version(self) -> str | None: ...

    @property
    def category_pack_version(self) -> int | None: ...


def same_rubric(a: _Rubric, b: _Rubric) -> bool:
    """Two scores are comparable only on equal, known `checks_version` and `engine_version`, and
    on the same category pack (none on both is the same)."""
    return (
        a.checks_version is not None
        and a.engine_version is not None
        and a.checks_version == b.checks_version
        and a.engine_version == b.engine_version
        and a.category_pack_version == b.category_pack_version
    )


def snapshot_fresh(snapshot_created_at: datetime | None, last_seen_at: datetime) -> bool:
    """Design 5.4: the scan's target snapshot was written after the alert was last raised (both
    DB clock); a draft scan (no snapshot) is never fresh."""
    return snapshot_created_at is not None and snapshot_created_at > last_seen_at


async def _drop_baseline(
    uow: TenantUnitOfWork,
    job_id: uuid.UUID | None,
    account_id: uuid.UUID,
    sku: str,
    scan: _Rubric,
) -> Decimal | None:
    """The baseline of the scan that opened the drop (its job's scan, then that scan's
    same-rubric predecessor); None when the job row was pruned or names no scan, or when the
    dropping scan is on another rubric than `scan` (not comparable)."""
    if job_id is None:
        return None
    dropping = await uow.health_scans.by_job(job_id)
    if dropping is None or not same_rubric(dropping, scan):
        return None
    before = await uow.health_scans.previous_for_sku(account_id, sku, dropping.id)
    return None if before is None else before.score


async def _on_scan_stored(uow: TenantUnitOfWork, scan_id: uuid.UUID) -> tuple[int, int]:
    scan = await uow.health_scans.get(scan_id)
    if scan is None or scan.status != SUCCEEDED or scan.snapshot_id is None:
        return 0, 0
    snapshot = await uow.listing_snapshots.get(scan.snapshot_id)
    if snapshot is None or snapshot.listing_id is None:  # Kuinn listings only
        return 0, 0
    listing = await uow.listings.get(snapshot.listing_id)
    if listing is None:
        return 0, 0
    account, sku = snapshot.marketplace_account_id, snapshot.seller_sku
    key = score_drop_key(sku)
    previous = await uow.health_scans.previous_for_sku(account, sku, scan.id)
    own_baseline = None if previous is None else previous.score
    closed = 0
    for row in await uow.listing_issues.open_for_source([listing.id], MONITOR_SOURCE):
        if row.dedupe_key != key or not snapshot_fresh(snapshot.created_at, row.last_seen_at):
            continue
        drop_baseline = await _drop_baseline(uow, row.job_id, account, sku, scan)
        if drop_closes(
            status=scan.status,
            score=scan.score,
            drop_baseline=drop_baseline,
            own_baseline=own_baseline,
            band=scan.band,
        ):
            closed += int(await uow.listing_issues.close_open(row.id, REVALIDATED_CLEAN))
    opened = 0
    if opens_drop(
        reason=scan.reason,
        status=scan.status,
        score=scan.score,
        baseline=own_baseline,
        kuinn=True,
        band=scan.band,
    ):
        seen = await uow.listing_issues.seen_at(listing.id, [key])
        planned = plan_score_drop(
            listing=ListingRef(listing.id, listing.marketplace),
            seller_sku=sku,
            scan_created_at=scan.created_at,
            seen_at=seen.get(key),
            job_id=scan.job_run_id,
        )
        if planned is not None:
            await uow.listing_issues.upsert_open(planned)
            opened = 1
    return opened, closed


async def on_scan_stored(uow: TenantUnitOfWork, scan_id: uuid.UUID) -> None:
    """The score-drop store hook (module docstring), in a SAVEPOINT."""
    try:
        async with uow.session.begin_nested():
            opened, closed = await _on_scan_stored(uow, scan_id)
    except CrossTenantQueryError:
        raise
    except (SQLAlchemyError, ValueError, DomainError) as exc:
        log.warning("monitor.score_drop_failed", scan_id=str(scan_id), error=type(exc).__name__)
        return
    if opened or closed:
        log.info("monitor.score_drop", scan_id=str(scan_id), opened=opened, closed=closed)


def score_drop_event(
    *,
    account_id: uuid.UUID,
    seller_sku: str,
    listing_id: uuid.UUID | None,
    snapshot_id: uuid.UUID | None,
    scan_id: uuid.UUID,
    occurred_at: datetime,
    score: Decimal,
    baseline: Decimal,
) -> MonitorEvent:
    kind = MonitorEventKind.SCORE_DROP
    return MonitorEvent(
        kind=kind,
        severity=EVENT_SEVERITY[kind],
        account_id=account_id,
        seller_sku=seller_sku,
        listing_id=listing_id,
        snapshot_id=snapshot_id,
        scan_id=scan_id,
        occurred_at=occurred_at,
        detail={"score": format(score, "f"), "baseline": format(baseline, "f")},
    )
