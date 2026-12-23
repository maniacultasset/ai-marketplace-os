"""A listing-health fix's life after it is asked for (v2-5 T15, T21-T23, T27, T32; PLAN D9, D14,
D16, D23, CD6, CD9, B8, B11).

The fix rides V1: its version is a `regeneration` the requester made, so maker-checker, the
approve gates and the publish path are V1's. These hooks only move the `optimization_versions`
row along with the version (the guard trigger refuses any other move):

- `on_approved` (in `review._approve_one`, after the version's approval):
  `proposed|validated -> approved` (0046: `validated` is a fix that passed its safety checks);
- `on_rejected` (reject and reject-regenerate): `proposed|validated|approved -> rejected`, with
  a `feedback` event holding the reviewer's reason code and words (DOC 2.15);
- `on_seller_edit` (the edit path, before `reconcile`): a `seller_edit` event when the edited
  version is a fix's version in review, or approved and not sent yet (DOC 2.15);
- `on_published` (in `publish_outcome.apply_decision`, an `accepted` outcome of the fix's
  version only, CD6): `approved -> published`;
- `on_fix_job_failed` (the generate job's terminal hook): a fix whose job ended without a
  version is `rejected`, which frees the listing for the next fix, with a `feedback` event
  `job_failed` that keeps what the job told the seller;
- `reconcile` (lazily before a fix request, a fix read and a sync; eagerly after a new current
  version, CD9): an open drafted fix whose version is no longer current is `rejected`
  (superseded, D14) with a `feedback` event `superseded` (`reject_superseded`, also the fix
  job's when the listing moved under it); a `published` fix whose version is no longer the listing's published version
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

import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from app.core.logging import get_logger
from app.repositories.uow import TenantUnitOfWork
from app.services.listing_health.fix_routes import PlannedAsk

log = get_logger(__name__)

__all__ = [
    "close_for_rollback",
    "deliver_asks",
    "fix_changes",
    "fix_view",
    "fix_views",
    "list_fixes",
    "on_approved",
    "on_fix_job_failed",
    "on_published",
    "on_rejected",
    "on_seller_edit",
    "reconcile",
    "reject_superseded",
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
        fix.id, from_states=["proposed", "validated"], to="approved", at=_now(now)
    )
    if moved:
        log.info("health_fix.approved", fix_id=str(fix.id))
    return moved


async def on_rejected(
    uow: TenantUnitOfWork,
    listing_id: uuid.UUID,
    version_id: uuid.UUID,
    now: datetime | None = None,
    *,
    reason_code: str | None = None,
    note: str | None = None,
    user_id: uuid.UUID | None = None,
) -> bool:
    """A person turned the fix's version down: the fix is `rejected` and, with a reason, one
    `feedback` event keeps the reason code and the reviewer's words (DOC 2.15, M5-02)."""
    fix = await uow.optimization_versions.by_after_version(version_id)
    if fix is None or fix.listing_id != listing_id:
        return False
    moved = await uow.optimization_versions.move(
        fix.id, from_states=["proposed", "validated", "approved"], to="rejected", at=_now(now)
    )
    if moved:
        log.info("health_fix.rejected", fix_id=str(fix.id))
        if reason_code is not None or note is not None:
            await uow.fix_events.add_event(
                fix.id,
                listing_id,
                "feedback",
                reason_code=feedback_code(reason_code),
                note=_note(note),
                version_id=version_id,
                actor_user_id=user_id,
            )
    return moved


_REASON_CODE: Final = re.compile(r"[a-z][a-z0-9_.]{0,63}")
FEEDBACK_FALLBACK: Final = "review_rejected"
MAX_NOTE: Final = 1000
MAX_EDIT_PATHS: Final = 50
# the codes of a fix Kuinn stopped itself; any other `feedback` code is a reviewer's reason
SUPERSEDED: Final = "superseded"
JOB_FAILED: Final = "job_failed"
SUPERSEDED_NOTE: Final = "The listing changed before this fix went out."
JOB_FAILED_NOTE: Final = "Kuinn could not finish this fix. You can ask for it again."
# job errors whose message is not written for a seller
INTERNAL_CODES: Final = frozenset({"INTERNAL_ERROR", "JOB_TIMEOUT"})


def feedback_code(value: str | None) -> str:
    """The reviewer's reason code as `fix_events.reason_code` accepts it (lower-cased; else the
    fallback), so a code outside the shape never fails the reject."""
    code = (value or "").strip().lower()
    return code if _REASON_CODE.fullmatch(code) else FEEDBACK_FALLBACK


def _note(value: str | None) -> str | None:
    text = (value or "").strip()
    return text[:MAX_NOTE] or None


async def on_seller_edit(
    uow: TenantUnitOfWork,
    listing_id: uuid.UUID,
    parent_version_id: uuid.UUID,
    version_id: uuid.UUID,
    changed: Sequence[str],
    user_id: uuid.UUID | None,
) -> bool:
    """The seller edited a fix's version before it was sent (DOC 2.15): one `seller_edit` event naming the
    edit version and its changed paths, before `reconcile` supersedes the fix."""
    fix = await uow.optimization_versions.by_after_version(parent_version_id)
    if fix is None or fix.listing_id != listing_id:
        return False
    if fix.state not in ("proposed", "validated", "approved"):
        return False
    paths = [p for p in changed if p][:MAX_EDIT_PATHS]
    while paths and len("".join(paths)) > 10_000:
        paths.pop()
    await uow.fix_events.add_event(
        fix.id,
        listing_id,
        "seller_edit",
        version_id=version_id,
        changed_paths=paths,
        actor_user_id=user_id,
    )
    log.info("health_fix.seller_edit", fix_id=str(fix.id))
    return True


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
        await uow.fix_events.add_event(
            fix_id,
            fix.listing_id,
            "feedback",
            reason_code=JOB_FAILED,
            note=_job_note(job),
            job_run_id=job.id,
        )
    return moved


async def close_for_rollback(uow: TenantUnitOfWork, fix: Any) -> bool:
    """A `published` fix whose earlier text the seller asked for: closed at once, so the listing
    is free for the rollback. `verify_failed` is the only end state for a fix nobody waits for (as
    in `reconcile`); it has no Inbox row, so it reads `superseded`, and `rolled_back_by` says
    why."""
    moved = await uow.optimization_versions.move(
        fix.id, from_states=["published"], to="verify_failed", at=datetime.now(UTC)
    )
    if moved:
        log.info("health_fix.closed_for_rollback", fix_id=str(fix.id))
    return moved


def _job_note(job: Any) -> str:
    """What a failed job told the seller, or a plain sentence when its message is not theirs."""
    report = getattr(job, "error_report_json", None) or {}
    errors = report.get("errors") or [{}]
    if job.status != "failed" or report.get("error_code") in (None, *INTERNAL_CODES):
        return JOB_FAILED_NOTE
    return _note(errors[0].get("message")) or JOB_FAILED_NOTE


async def reject_superseded(
    uow: TenantUnitOfWork,
    fix_id: uuid.UUID,
    listing_id: uuid.UUID,
    from_states: Sequence[str],
    at: datetime,
) -> bool:
    """The listing changed under a fix that was not sent: `rejected`, and its history says so."""
    moved = await uow.optimization_versions.move(
        fix_id, from_states=list(from_states), to="rejected", at=at
    )
    if moved:
        await uow.fix_events.add_event(
            fix_id, listing_id, "feedback", reason_code=SUPERSEDED, note=SUPERSEDED_NOTE
        )
    return moved


async def reconcile(uow: TenantUnitOfWork, listing: Any, *, now: datetime | None = None) -> None:
    """D14 + B8 (module docstring); idempotent."""
    from app.services.listing_health.verify import VERIFY_WINDOW_S, mark_verify_failed

    fix = await uow.optimization_versions.open_for_listing(listing.id)
    if fix is None:
        return
    at = _now(now)
    drafted = fix.after_version_id
    if fix.state in ("proposed", "validated", "approved"):
        superseded = drafted is not None and drafted != listing.current_version_id
        if superseded and await reject_superseded(
            uow, fix.id, listing.id, ["proposed", "validated", "approved"], at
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


async def fix_views(uow: TenantUnitOfWork, fixes: Sequence[Any]) -> list[dict[str, Any]]:
    """T32: fixes as `HealthFixOut` reads them, with a fixed number of reads for the page (the
    drafted versions, the scores of every before, after and verify scan, and the Inbox warning
    keys and rollbacks of their listings); only a `proposed` fix with no version yet reads its listing's live
    generate job (at most one open fix per listing). `verify_failed_reason`: `not_live` when the
    fix wrote its warning, else `superseded` (module docstring)."""
    from mkos_schemas.codes import ErrorCode

    if not fixes:
        return []
    versions = await uow.listing_versions.get_many(
        [f.after_version_id for f in fixes if f.after_version_id is not None]
    )
    scores = await uow.health_scans.scores(
        [s for f in fixes for s in (f.before_scan_id, f.after_scan_id, f.verify_scan_id)]
    )
    failed = [f for f in fixes if f.state == "verify_failed"]
    warned: set[str] = set()
    if failed:
        keys = await uow.listing_issues.keys_with_code(
            [f.listing_id for f in failed], ErrorCode.FIX_VERIFY_FAILED.value
        )
        warned = {k.rsplit("|fix:", 1)[1] for k in keys if "|fix:" in k}
    undone, taken_back = await _rollbacks(uow, fixes)
    out: list[dict[str, Any]] = []
    for fix in fixes:
        version = versions.get(fix.after_version_id) if fix.after_version_id else None
        if version is not None and version.listing_id != fix.listing_id:
            version = None
        changed = list(version.changed_paths or ()) if version is not None else []
        job_id = version.job_id if version is not None else None
        if job_id is None and fix.state == "proposed":
            job_id = await uow.listings.latest_generate_job_id(fix.listing_id)
        reason = None
        if fix.state == "verify_failed":
            reason = "not_live" if str(fix.id) in warned else "superseded"
        out.append(
            {
                "id": fix.id,
                "listing_id": fix.listing_id,
                "state": fix.state,
                "before_version_id": fix.before_version_id,
                "after_version_id": fix.after_version_id,
                "before_scan_id": fix.before_scan_id,
                "after_scan_id": fix.after_scan_id,
                "verify_scan_id": fix.verify_scan_id,
                "before_score": scores.get(fix.before_scan_id),
                "after_score": scores.get(fix.after_scan_id) if fix.after_scan_id else None,
                "verify_score": scores.get(fix.verify_scan_id) if fix.verify_scan_id else None,
                "changed_paths": changed,
                "job_id": job_id,
                "proposed_at": fix.proposed_at,
                "approved_at": fix.approved_at,
                "published_at": fix.published_at,
                "verified_at": fix.verified_at,
                "verify_failed_reason": reason,
                "rollback_of": undone.get(fix.id),
                "rolled_back_by": taken_back.get(fix.after_version_id),
            }
        )
    return out


async def _rollbacks(
    uow: TenantUnitOfWork, fixes: Sequence[Any]
) -> tuple[dict[uuid.UUID, uuid.UUID], dict[uuid.UUID | None, uuid.UUID]]:
    """(rollback -> the fix it takes back, a fix's version -> its newest rollback) for the
    listings of `fixes`."""
    asked = await uow.fix_events.rollbacks_for([f.listing_id for f in fixes])
    if not asked:
        return {}, {}
    by_version = await uow.optimization_versions.ids_by_after_version([v for _, v in asked])
    undone = {fix: by_version[version] for fix, version in asked if version in by_version}
    return undone, {version: fix for fix, version in asked}


async def fix_view(uow: TenantUnitOfWork, fix: Any) -> dict[str, Any]:
    """One fix (`fix_views`)."""
    return (await fix_views(uow, [fix]))[0]


# above a full description (5,000 characters) and ten full bullets (1,000 each), so neither is cut
MAX_CHANGE_TEXT: Final = 12_000


def _value_text(value: object) -> str | None:
    """A listing value as text: a list one item per line, nothing there as None."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "Yes" if value else "No"
    text = "\n".join(str(v) for v in value) if isinstance(value, list | tuple) else str(value)
    if len(text) > MAX_CHANGE_TEXT:
        text = text[: MAX_CHANGE_TEXT - 1] + "…"
    return text or None


async def fix_changes(
    uow: TenantUnitOfWork, fix: Any, paths: Sequence[str]
) -> list[dict[str, Any]]:
    """The old and new text of each changed field, from the fix's two stored versions, whatever
    the listing's current version is. Empty before the fix has a version, and when either version
    cannot be read: a missing side must not read as an empty field."""
    from app.services.generation_context import previous_listing
    from app.services.listing_health.fix_trust import value_at

    if fix.after_version_id is None or not paths:
        return []
    listing = await uow.listings.get(fix.listing_id)
    if listing is None:
        return []
    versions = await uow.listing_versions.get_many([fix.before_version_id, fix.after_version_id])
    if any(v.listing_id != listing.id for v in versions.values()):
        return []
    before = previous_listing(listing, versions.get(fix.before_version_id))
    after = previous_listing(listing, versions.get(fix.after_version_id))
    if before is None or after is None:
        return []
    out: list[dict[str, Any]] = []
    for path in paths[:MAX_EDIT_PATHS]:
        old, new = _value_text(value_at(before, path)), _value_text(value_at(after, path))
        if old is not None or new is not None:
            out.append({"path": path, "before": old, "after": new})
    return out


async def list_fixes(
    uow: TenantUnitOfWork,
    *,
    listing_id: uuid.UUID | None,
    state: str | None,
    after: tuple[datetime, uuid.UUID] | None,
    limit: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Fixes, newest first (`OptimizationVersionRepository.page`), read in one batch."""
    rows, more = await uow.optimization_versions.page(
        listing_id=listing_id, state=state, after=after, limit=limit
    )
    return await fix_views(uow, rows), more
