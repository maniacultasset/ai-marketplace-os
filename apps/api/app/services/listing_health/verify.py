"""Verify a published fix against the marketplace (v2-5 T28, T30, T31; PLAN D13, B7, B8, CD4,
CD7, CD12).

A better draft is not a better live listing until a fresh snapshot proves it. After the fix's
version is published, each status sync of the listing (while Listing Health is on for the tenant;
the sync's own `with_snapshot` check) runs `on_sync`:

1. `reconcile` (a fix past its window is `verify_failed`);
2. the read of a `published` fix's SKU is recorded **forced** with origin `fix_verify` instead of
   the sync's own row for it (one row per SKU per sync);
3. `verify_decision`: suppressed or a new marketplace error -> `verify_failed`; every changed
   value live -> `enqueue_scan`; past `published_at + VERIFY_WINDOW_S` -> `verify_failed`;
   else `wait` for the next sync;
4. `enqueue_scan`, under `lock_entity("fix_verify:<fix id>")`: a `health_scan` job of that
   snapshot (reason `fix_verify`, payload `fix_id`), unless one is live or the fix's last verify
   scan ended other than `failed|unavailable` (CD12).

When that scan's job ends, `run_health_scan` calls `on_verify_scan_terminal`: the fix's
`verify_scan_id` is set (the append-only row exists only now), then a `succeeded` scan whose
targeted checks no longer fail at medium or worse, with no new hard gate, is `verified_live`, else
`verify_failed` (a rollback targets no check, and may fail the hard gates its text failed before);
a `failed|unavailable` scan leaves the fix `published` (the next sync retries).
`verified_live` also closes the listing's Inbox rows whose checks pass in that scan
(`mirror.close_passed_rows`), while its snapshot is still the listing's latest (CD8).

`verify_failed` writes one Inbox warning (`write_verify_failed`): source `health`, code
`FIX_VERIFY_FAILED`, key `health|<path>|FIX_VERIFY_FAILED|fix:<fix id>`, never closed by a later
scan (the mirror closes only `check:` keys, B7), inert like every health row.
"""

from __future__ import annotations

import unicodedata
import uuid
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal

from mkos_schemas.codes import ERROR_CODE_META, ErrorCode
from mkos_schemas.enums import JobKind
from mkos_schemas.health import HealthReport
from mkos_schemas.listing import CanonicalListing

from app.core.logging import get_logger
from app.repositories.jobs import EnqueueSpec
from app.repositories.listing_issues import NewIssue
from app.repositories.uow import TenantUnitOfWork
from app.services.listing_health import report_fields as rf
from app.services.listing_health.fix_rollback import undone_fix
from app.services.listing_health.fix_trust import touches
from app.services.listing_health.mirror import MIRROR_SOURCE, close_passed_rows

log = get_logger(__name__)

__all__ = [
    "VERIFY_WINDOW_S",
    "MatchResult",
    "VerifyDecision",
    "new_marketplace_errors",
    "on_sync",
    "on_verify_scan_terminal",
    "request_system_scan",
    "target_checks",
    "verify_decision",
    "verify_failed_key",
    "verify_match",
    "verify_outcome",
    "write_verify_failed",
]

VERIFY_WINDOW_S: Final = 259_200  # 72 h
VerifyDecision = Literal["wait", "enqueue_scan", "verified_live", "verify_failed"]
_FAIL_SEVERITIES: Final = frozenset({"critical", "high", "medium"})
_RETRY_SCAN: Final = frozenset({"failed", "unavailable"})
_SNAPSHOT_TEXT: Final = {
    "content.title": "title",
    "content.description": "description",
}
_BULLETS: Final = "content.bullets"
_KEYWORDS: Final = ("keywords.search_terms", "keywords.hidden_terms")
FIX_LOCK: Final = "fix_verify:"
MESSAGE: Final = "Amazon is not showing the fix yet."


@dataclass(frozen=True, slots=True)
class MatchResult:
    matched: tuple[str, ...]
    mismatched: tuple[str, ...]
    unmatched_unknown: tuple[str, ...]


def _norm(value: object) -> str:
    return unicodedata.normalize("NFC", str(value)).strip() if value is not None else ""


def _words(value: object) -> set[str]:
    if isinstance(value, list | tuple):
        value = " ".join(str(v) for v in value)
    return {w.casefold() for w in _norm(value).split()}


def _bullet(path: str) -> int | None:
    if path.startswith(_BULLETS + "[") and path.endswith("]"):
        digits = path[len(_BULLETS) + 1 : -1]
        return int(digits) if digits.isdigit() else None
    return None


def verify_match(
    changed_paths: Sequence[str], approved: CanonicalListing, content: Mapping[str, Any]
) -> MatchResult:
    """Each changed path of the approved version against the snapshot's content (NFC, trimmed;
    bullets in order; keywords as a word set inside `backend_terms`). An attribute path is
    `unmatched_unknown` (CD7): it never fails verify on its own."""
    matched: list[str] = []
    mismatched: list[str] = []
    unknown: list[str] = []
    bullets = [_norm(b) for b in (content.get("bullets") or [])]
    mine = [_norm(b) for b in approved.content.bullets]
    for path in changed_paths:
        ok: bool | None
        if path in _SNAPSHOT_TEXT:
            ok = _norm(getattr(approved.content, path.split(".")[1])) == _norm(
                content.get(_SNAPSHOT_TEXT[path])
            )
        elif path == _BULLETS:
            ok = mine == bullets
        elif (index := _bullet(path)) is not None:
            ok = index < len(mine) and index < len(bullets) and mine[index] == bullets[index]
        elif path in _KEYWORDS:
            terms = getattr(approved.keywords, path.split(".")[1])
            ok = _words(terms) <= _words(content.get("backend_terms"))
        else:
            ok = None
        if ok is None:
            unknown.append(path)
            log.info("health_fix.verify_unmapped_path", path=path)
        elif ok:
            matched.append(path)
        else:
            mismatched.append(path)
    return MatchResult(tuple(matched), tuple(mismatched), tuple(unknown))


def _error_codes(issues: Iterable[Any]) -> set[str]:
    out: set[str] = set()
    for issue in issues or ():
        if isinstance(issue, Mapping) and str(issue.get("severity", "")).upper() == "ERROR":
            code = issue.get("code")
            if code is not None:
                out.add(str(code))
    return out


def new_marketplace_errors(snapshot: Any, before: Any | None) -> tuple[str, ...]:
    """ERROR issue codes of the snapshot that the last pre-publish row did not carry."""
    old = set() if before is None else _error_codes(before.issues)
    return tuple(sorted(_error_codes(snapshot.issues) - old))


def verify_decision(
    *,
    published_at: datetime,
    match: MatchResult,
    suppressed: bool,
    new_errors: Collection[str],
    now: datetime,
) -> VerifyDecision:
    if suppressed or new_errors:
        return "verify_failed"
    if not match.mismatched:
        return "enqueue_scan"
    if now > published_at + timedelta(seconds=VERIFY_WINDOW_S):
        return "verify_failed"
    return "wait"


def verify_outcome(
    report: HealthReport, target_checks: Collection[str], before_hard_gates: Collection[str]
) -> bool:
    """True when no targeted check is in an issue of medium severity or worse and no hard gate
    fails that did not fail before the fix."""
    targets = set(target_checks)
    for issue in rf.issues(report):
        if rf.severity(issue) in _FAIL_SEVERITIES and targets & set(rf.check_ids(issue)):
            return False
    return set(rf.hard_gates(report)) <= set(before_hard_gates)


def verify_failed_key(field_path: str, fix_id: uuid.UUID) -> str:
    return f"{MIRROR_SOURCE}|{field_path}|{ErrorCode.FIX_VERIFY_FAILED.value}|fix:{fix_id}"


async def write_verify_failed(
    uow: TenantUnitOfWork, listing: Any, fix: Any, changed_paths: Sequence[str]
) -> None:
    """One inert Inbox warning for a fix the marketplace does not show (module docstring)."""
    from app.services.issues import sync_rows

    path = changed_paths[0] if changed_paths else "listing"
    key = verify_failed_key(path, fix.id)
    meta = ERROR_CODE_META[ErrorCode.FIX_VERIFY_FAILED]
    row = NewIssue(
        listing_id=listing.id,
        marketplace=listing.marketplace,
        source=MIRROR_SOURCE,
        field_path=path,
        error_code=ErrorCode.FIX_VERIFY_FAILED.value,
        error_class=meta.error_class.value if meta.error_class is not None else "unknown",
        retry_class="ai_correct",
        severity="warning",
        message=MESSAGE,
        dedupe_key=key,
        listing_version_id=fix.after_version_id,
        auto_fixable=False,
        fix_action=None,
    )
    await sync_rows(uow, listing, MIRROR_SOURCE, {key: row}, cause="revalidated", close=False)
    log.info("health_fix.verify_failed", fix_id=str(fix.id), listing_id=str(listing.id))


async def mark_verify_failed(
    uow: TenantUnitOfWork, listing: Any, fix: Any, changed_paths: Sequence[str], now: datetime
) -> bool:
    moved = await uow.optimization_versions.move(
        fix.id, from_states=["published"], to="verify_failed", at=now
    )
    if moved:
        await write_verify_failed(uow, listing, fix, changed_paths)
    return moved


async def request_system_scan(
    uow: TenantUnitOfWork, *, snapshot_id: uuid.UUID, fix_id: uuid.UUID
) -> uuid.UUID:
    """CR5a: a verify scan of one snapshot for one fix, asked by the system (no principal, no
    quota read: it rides the scan reservation and caps at claim, CD2). The scan job is the
    `health_scan` entity of its pre-drawn id, as every scan; the fix rides the payload."""
    scan_id = uuid.uuid4()
    await uow.job_runs.enqueue(
        EnqueueSpec(
            kind=JobKind.HEALTH_SCAN,
            entity_type="health_scan",
            entity_id=scan_id,
            created_by=None,
            listing_id=None,
            payload={
                "scan_id": str(scan_id),
                "reason": "fix_verify",
                "snapshot_id": str(snapshot_id),
                "fix_id": str(fix_id),
            },
        )
    )
    return scan_id


def target_checks(
    issues: Iterable[tuple[str | None, Sequence[str]]], changed: Sequence[str]
) -> set[str]:
    """CD4: the check ids of the before-scan's issues (`(fix field, check ids)`) whose fix field
    (else any target of its checks) overlaps a changed path: an item rewritten under a list
    target, or a whole list under an item target, is the same field (`overlaps`)."""
    from app.services.listing_health.fix_routes import CHECK_TARGETS

    out: set[str] = set()
    for target, checks in issues:
        paths = (target,) if target else tuple(p for c in checks for p in CHECK_TARGETS.get(c, ()))
        if any(touches(p, changed) for p in paths):
            out.update(checks)
    return out


async def _target_checks(uow: TenantUnitOfWork, fix: Any, changed: Sequence[str]) -> set[str]:
    rows = await uow.health_issues.for_scan(fix.before_scan_id)
    return target_checks(((rf.stored_fix_field(r.fix), tuple(r.check_ids)) for r in rows), changed)


async def _changed(uow: TenantUnitOfWork, fix: Any) -> tuple[str, ...]:
    if fix.after_version_id is None:
        return ()
    version = await uow.listing_versions.get(fix.listing_id, fix.after_version_id)
    return tuple(version.changed_paths or ()) if version is not None else ()


async def on_verify_scan_terminal(
    uow: TenantUnitOfWork, fix_id: uuid.UUID, scan: Any | None, now: datetime
) -> None:
    """CR5c: a verify scan's job ended (module docstring)."""
    if scan is None:
        return  # no row (its snapshot is gone): the next sync retries
    fix = await uow.optimization_versions.get(fix_id)
    if fix is None or fix.state != "published":
        return
    await uow.optimization_versions.set_verify_scan(fix_id, scan.id)
    if scan.status != "succeeded" or not rf.readable_stored(scan.report):
        return  # no report, or one stored before the v1.1 split: the next sync retries
    report = HealthReport.model_validate(scan.report)
    changed = await _changed(uow, fix)
    before = await uow.health_scans.get(fix.before_scan_id)
    gates = list(before.hard_gates or ()) if before is not None else []
    targets = await _target_checks(uow, fix, changed)
    undone = await undone_fix(uow, fix_id)
    if undone is not None:  # a rollback solves no issue, and its text may fail what it failed then
        targets = set()
        first = await uow.health_scans.get(undone.before_scan_id)
        gates += [] if first is None else list(first.hard_gates or ())
    if verify_outcome(report, targets, gates):
        moved = await uow.optimization_versions.move(
            fix_id, from_states=["published"], to="verified_live", at=now
        )
        if moved:
            latest = await uow.listing_snapshots.latest_for_listing(fix.listing_id)
            closed = 0
            if latest is not None and latest.id == scan.snapshot_id:
                closed = await close_passed_rows(uow, fix.listing_id, report)
            log.info("health_fix.verified_live", fix_id=str(fix_id), inbox_closed=closed)
        return
    listing = await uow.listings.get(fix.listing_id)
    if listing is not None:
        await mark_verify_failed(uow, listing, fix, changed, now)


async def on_sync(
    uow: TenantUnitOfWork,
    *,
    listing_id: uuid.UUID,
    account_id: uuid.UUID,
    marketplace: str,
    items: Sequence[tuple[Any, uuid.UUID | None]],
    now: datetime,
) -> set[str]:
    """T30: a status sync of a listing with a `published` fix (module docstring); returns the
    SKUs it recorded itself (the sync skips them). Runs only when the sync records snapshots."""
    from app.services import listing_snapshots
    from app.services.generation_context import previous_listing
    from app.services.listing_health.fixes import reconcile

    listing = await uow.listings.get(listing_id)
    if listing is None or listing.marketplace_account_id != account_id:  # B14
        return set()
    await reconcile(uow, listing, now=now)
    fix = await uow.optimization_versions.open_for_listing(listing_id)
    drafted = None if fix is None else fix.after_version_id
    if fix is None or fix.state != "published" or fix.published_at is None or drafted is None:
        return set()
    sku = listing.marketplace_sku
    read = next((i for i in items if i[0].seller_sku == sku), items[0] if items else None)
    if read is None:
        return set()
    await listing_snapshots.record(
        uow,
        account_id=account_id,
        marketplace=marketplace,
        origin=listing_snapshots.FIX_VERIFY,
        items=[read],
        now=now,
        force=True,
    )
    row = await uow.listing_snapshots.latest_for_listing(listing_id)
    version = await uow.listing_versions.get(listing_id, drafted)
    approved = previous_listing(listing, version)
    if row is None or approved is None:
        return {read[0].seller_sku}
    changed = tuple(version.changed_paths or ()) if version is not None else ()
    before = await uow.listing_snapshots.latest_before(
        account_id, row.seller_sku, at=fix.published_at
    )
    decision = verify_decision(
        published_at=fix.published_at,
        match=verify_match(changed, approved, row.content or {}),
        suppressed=bool(row.suppressed),
        new_errors=new_marketplace_errors(row, before),
        now=now,
    )
    log.info("health_fix.verify_read", fix_id=str(fix.id), decision=decision)
    if decision == "verify_failed":
        await mark_verify_failed(uow, listing, fix, changed, now)
    elif decision == "enqueue_scan":
        await uow.job_runs.lock_entity(f"{FIX_LOCK}{fix.id}")
        live = await uow.health_scans.live_for_fix(fix.id)
        last = (
            None if fix.verify_scan_id is None else await uow.health_scans.get(fix.verify_scan_id)
        )
        if live is None and (last is None or last.status in _RETRY_SCAN):
            await request_system_scan(uow, snapshot_id=row.id, fix_id=fix.id)
    return {read[0].seller_sku}
