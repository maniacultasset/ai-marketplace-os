"""A listing-health fix's life after it is asked for (v2-5 T15, T21-T23, T27, T32; PLAN D9, D14,
D16, D23, CD6, CD9, B8, B11).

The fix rides V1: its version is a `regeneration` the requester made, so maker-checker, the
approve gates and the publish path are V1's. These hooks only move the `optimization_versions`
row along with the version (the guard trigger refuses any other move):

- `on_approved` (in `review._approve_one`, after the version's approval): `proposed -> approved`;
- `on_rejected` (reject and reject-regenerate): `proposed|approved -> rejected`;
- `on_published` (in `publish_outcome.apply_decision`, an `accepted` outcome of the fix's
  version only, CD6): `approved -> published`;
- `on_fix_job_failed` (the generate job's terminal hook): a fix whose job ended without a
  version is `rejected`, which frees the listing for the next fix;
- `reconcile` (lazily before a fix request, a fix read and a sync; eagerly after a new current
  version, CD9): an open drafted fix whose version is no longer current is `rejected`
  (superseded, D14); a `published` fix whose version is no longer the listing's published version
  (a later edit was approved and published over it) is closed at once with no Inbox row and no
  live match (`health_fix.superseded_after_publish`; its read says `superseded`); a `published`
  fix past its window is `verify_failed` (B8).

The supersede-after-publish close ends in `verify_failed`: the 0042 guard trigger allows only
`published -> verified_live|verify_failed`, and a `superseded` end state would need a migration
(DEVIATIONS). The reads tell the two apart by the fix's Inbox warning: a fix the marketplace did
not show has one (`not_live`); a fix moved off by a later publish has none (`superseded`).

With no fix row each hook makes one indexed read and writes nothing. None of them reads the
Listing Health switch: a fix that exists keeps moving with its version (AC17).
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from app.core.logging import get_logger
from app.repositories.uow import TenantUnitOfWork
from app.services.listing_health.fix_routes import PlannedAsk

log = get_logger(__name__)

__all__ = [
    "deliver_asks",
    "fix_view",
    "list_fixes",
    "on_approved",
    "on_fix_job_failed",
    "on_published",
    "on_rejected",
    "reconcile",
]

HEALTH_FIX_MODE: Final = "health_fix"
FAILED_JOB: Final = frozenset({"failed", "dead_letter", "cancelled"})


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(UTC)


async def on_approved(
    uow: TenantUnitOfWork, listing_id: uuid.UUID, version_id: uuid.UUID, now: datetime | None = None
) -> bool:
    fix = await uow.optimization_versions.by_after_version(version_id)
    if fix is None or fix.listing_id != listing_id:
        return False
    moved = await uow.optimization_versions.move(
        fix.id, from_states=["proposed"], to="approved", at=_now(now)
    )
    if moved:
        log.info("health_fix.approved", fix_id=str(fix.id))
    return moved


async def on_rejected(
    uow: TenantUnitOfWork, listing_id: uuid.UUID, version_id: uuid.UUID, now: datetime | None = None
) -> bool:
    fix = await uow.optimization_versions.by_after_version(version_id)
    if fix is None or fix.listing_id != listing_id:
        return False
    moved = await uow.optimization_versions.move(
        fix.id, from_states=["proposed", "approved"], to="rejected", at=_now(now)
    )
    if moved:
        log.info("health_fix.rejected", fix_id=str(fix.id))
    return moved


async def on_published(
    uow: TenantUnitOfWork, listing_id: uuid.UUID, version_id: uuid.UUID, now: datetime | None = None
) -> bool:
    """CD6: called only for an `accepted` outcome of `version_id`."""
    fix = await uow.optimization_versions.by_after_version(version_id)
    if fix is None or fix.listing_id != listing_id:
        return False
    moved = await uow.optimization_versions.move(
        fix.id, from_states=["approved"], to="published", at=_now(now)
    )
    if moved:
        log.info("health_fix.published", fix_id=str(fix.id))
    return moved


async def on_fix_job_failed(uow: TenantUnitOfWork, job: Any, now: datetime | None = None) -> bool:
    """T21: a `health_fix` job that ended `failed|dead_letter|cancelled` before drafting a
    version rejects its fix."""
    payload = getattr(job, "payload_json", None) or {}
    if payload.get("mode") != HEALTH_FIX_MODE or job.status not in FAILED_JOB:
        return False
    try:
        fix_id = uuid.UUID(str(payload.get("fix_id")))
    except ValueError:
        return False
    fix = await uow.optimization_versions.get(fix_id)
    if fix is None or fix.after_version_id is not None:
        return False
    moved = await uow.optimization_versions.move(
        fix_id, from_states=["proposed"], to="rejected", at=_now(now)
    )
    if moved:
        log.info("health_fix.job_failed", fix_id=str(fix_id), job_run_id=str(job.id))
    return moved


async def reconcile(uow: TenantUnitOfWork, listing: Any, *, now: datetime | None = None) -> None:
    """D14 + B8 (module docstring); idempotent."""
    from app.services.listing_health.verify import VERIFY_WINDOW_S, mark_verify_failed

    fix = await uow.optimization_versions.open_for_listing(listing.id)
    if fix is None:
        return
    at = _now(now)
    drafted = fix.after_version_id
    if fix.state in ("proposed", "approved"):
        superseded = drafted is not None and drafted != listing.current_version_id
        if superseded and await uow.optimization_versions.move(
            fix.id, from_states=["proposed", "approved"], to="rejected", at=at
        ):
            log.info("health_fix.superseded", fix_id=str(fix.id))
        return
    published = listing.published_version_id
    if fix.state == "published" and drafted is not None and published not in (None, drafted):
        if await uow.optimization_versions.move(
            fix.id, from_states=["published"], to="verify_failed", at=at
        ):
            log.info(
                "health_fix.superseded_after_publish",
                fix_id=str(fix.id),
                listing_id=str(listing.id),
                published_version_id=str(published),
            )
        return
    expired = (
        fix.state == "published"
        and fix.published_at is not None
        and drafted is not None
        and at > fix.published_at + timedelta(seconds=VERIFY_WINDOW_S)
    )
    if expired and drafted is not None:
        version = await uow.listing_versions.get(listing.id, drafted)
        changed = tuple(version.changed_paths or ()) if version is not None else ()
        await mark_verify_failed(uow, listing, fix, changed, at)


async def reconcile_listing(uow: TenantUnitOfWork, listing_id: uuid.UUID) -> None:
    """CD9's eager hook: after a new current version (an edit or a regenerate) lands."""
    listing = await uow.listings.get(listing_id)
    if listing is not None:
        await reconcile(uow, listing)


async def deliver_asks(
    uow: TenantUnitOfWork, listing: Any, asks: Sequence[PlannedAsk]
) -> list[dict[str, Any]]:
    """T15 (AC16): open (or reuse) one `missing_fact` question per ask that names a known fact;
    an ask with no fact, or a fact the dictionary does not know, gets no task."""
    from mkos_schemas.codes import ErrorCode

    from app.services.auto_fix.text import expected_answer, question_for
    from app.services.issue_questions import fact_target

    keys = sorted({a.fact_key for a in asks if a.fact_key is not None})
    known = {d.key: d for d in await uow.attribute_definitions.resolve(keys)} if keys else {}
    out: list[dict[str, Any]] = []
    opened: dict[str, uuid.UUID] = {}
    for ask in asks:
        task_id = None
        definition = known.get(ask.fact_key) if ask.fact_key is not None else None
        if definition is not None and definition.key == ask.fact_key:
            if definition.key not in opened:
                question, reason = question_for(
                    ErrorCode.MISSING_ATTRIBUTE,
                    definition.key,
                    "",
                    value_type=definition.value_type,
                )
                opened[definition.key] = await uow.human_tasks.open_fact_task(
                    listing.product_id,
                    fact_target(definition),
                    question,
                    reason,
                    expected_answer(
                        definition.value_type,
                        vocabulary=definition.vocabulary,
                        unit=definition.unit,
                    ),
                )
            task_id = opened[definition.key]
        out.append(
            {"issue_key": ask.issue_key, "check_ids": list(ask.check_ids), "task_id": task_id}
        )
    return out


async def _score(uow: TenantUnitOfWork, scan_id: uuid.UUID | None) -> Any:
    if scan_id is None:
        return None
    scan = await uow.health_scans.get(scan_id)
    return None if scan is None else scan.score


async def _failed_reason(uow: TenantUnitOfWork, fix: Any) -> str | None:
    """`verify_failed` only: `not_live` when the fix wrote its Inbox warning (the marketplace did
    not show it), else `superseded` (a later published version moved it off, module docstring)."""
    if fix.state != "verify_failed":
        return None
    from mkos_schemas.codes import ErrorCode

    warned = await uow.listing_issues.has_key_suffix(
        fix.listing_id, ErrorCode.FIX_VERIFY_FAILED.value, f"|fix:{fix.id}"
    )
    return "not_live" if warned else "superseded"


async def fix_view(uow: TenantUnitOfWork, fix: Any) -> dict[str, Any]:
    """T32: one fix as `HealthFixOut` reads it (scores from its three scans; the job from the
    drafted version, else the listing's live generate job)."""
    changed: list[str] = []
    job_id = None
    if fix.after_version_id is not None:
        version = await uow.listing_versions.get(fix.listing_id, fix.after_version_id)
        if version is not None:
            changed = list(version.changed_paths or ())
            job_id = version.job_id
    if job_id is None and fix.state == "proposed":
        job_id = await uow.listings.latest_generate_job_id(fix.listing_id)
    return {
        "id": fix.id,
        "listing_id": fix.listing_id,
        "state": fix.state,
        "before_version_id": fix.before_version_id,
        "after_version_id": fix.after_version_id,
        "before_scan_id": fix.before_scan_id,
        "after_scan_id": fix.after_scan_id,
        "verify_scan_id": fix.verify_scan_id,
        "before_score": await _score(uow, fix.before_scan_id),
        "after_score": await _score(uow, fix.after_scan_id),
        "verify_score": await _score(uow, fix.verify_scan_id),
        "changed_paths": changed,
        "job_id": job_id,
        "proposed_at": fix.proposed_at,
        "approved_at": fix.approved_at,
        "published_at": fix.published_at,
        "verified_at": fix.verified_at,
        "verify_failed_reason": await _failed_reason(uow, fix),
    }


async def list_fixes(
    uow: TenantUnitOfWork,
    *,
    listing_id: uuid.UUID | None,
    state: str | None,
    after: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    rows, more = await uow.optimization_versions.page(
        listing_id=listing_id, state=state, after=after, limit=limit
    )
    return [await fix_view(uow, row) for row in rows], more
