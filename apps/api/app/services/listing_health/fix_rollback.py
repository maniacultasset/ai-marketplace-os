"""A rollback: a new fix that puts back the text an earlier fix replaced (DOC 2.13).

A rollback is a fix like any other (`optimization_versions`, a `regeneration` version, the four
safety checks, a person's approval). Only two things differ: its changes come from the stored
versions of the fix it undoes, never from a model (`rollback_changes`), and its last two checks
follow `fix_checks.rollback_checks`. Its `request` event keeps the link: the reason code
`fix_events.ROLLBACK` and, as `version_id`, the version the undone fix wrote (`undone_fix`).

`rollback_changes` refuses, with a sentence for the seller (`RollbackRefusedError`):

- `already_back`: every field has its earlier text again;
- `text_changed`: a field no longer has the text the fix wrote, so somebody changed it later;
- `was_empty`: a field had nothing before the fix, so there is no text to put back;
- `unreadable`: the stored versions, or the health check of the earlier text, no longer read;
- `locked`: a field, or a part of it, is locked now. A rollback puts back all of it or nothing.

`health_fix_rollback` adds two causes that need the fix itself, `not_sent` and `still_checking`,
and refuses over an edit that is not published (`health_fix_requests.EditNotPublishedError`).

Reads the database, never a marketplace or a model."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from mkos_schemas.codes import ErrorCode
from mkos_schemas.health import FixChange, HealthReport
from mkos_schemas.jobs import MAX_TARGET_FIELDS
from mkos_schemas.listing import CanonicalListing
from pydantic import ValidationError

from app.core.errors import ConflictError
from app.repositories.fix_events import ROLLBACK
from app.services.listing_health import report_fields as rf
from app.services.listing_health.fix_apply import apply_changes, changed_paths
from app.services.listing_health.fix_reasons import field_name
from app.services.listing_health.fix_trust import touches, value_at

if TYPE_CHECKING:
    from app.repositories.uow import TenantUnitOfWork

__all__ = [
    "RollbackRefusedError",
    "drafted_report",
    "earlier_report",
    "earlier_text",
    "rollback_changes",
    "undone_fix",
    "unreadable",
]


class RollbackRefusedError(ConflictError):
    """A rollback that cannot start: 409 `INVALID_STATUS_TRANSITION` with `message`, and `loc`
    naming the cause, since the code has others."""

    def __init__(self, cause: str, message: str) -> None:
        super().__init__(ErrorCode.INVALID_STATUS_TRANSITION, f"rollback_{cause}")
        self.cause = cause
        self.message = message
        self.loc = ("fix", cause)


def _names(paths: Sequence[str]) -> str:
    return ", ".join(dict.fromkeys(field_name(p) or "A field" for p in paths))


def unreadable() -> RollbackRefusedError:
    return RollbackRefusedError(
        "unreadable", "Kuinn can no longer read how the listing was before this fix."
    )


def rollback_changes(
    base: CanonicalListing,
    before: CanonicalListing,
    after: CanonicalListing,
    paths: Sequence[str],
    *,
    locked: Sequence[str] = (),
) -> tuple[FixChange, ...]:
    """The changes that put the undone fix's `before` text back on `base`, for the `paths` it
    changed; raises `RollbackRefusedError` (module docstring)."""
    if not changed_paths(base, before, paths):
        raise RollbackRefusedError("already_back", "The earlier text is already back.")
    if later := changed_paths(base, after, paths):
        raise RollbackRefusedError(
            "text_changed",
            f"Changed again after this fix: {_names(later)}. Kuinn does not replace newer text.",
        )
    if empty := [p for p in paths if value_at(before, p) in (None, "", [])]:
        raise RollbackRefusedError(
            "was_empty", f"Empty before this fix: {_names(empty)}. There is no earlier text."
        )
    if held := [p for p in paths if touches(p, locked)]:
        raise RollbackRefusedError("locked", f"Locked now: {_names(held)}. Unlock it first.")
    try:
        changes = tuple(
            FixChange.model_validate(
                {"field_path": p, "before": value_at(base, p), "after": value_at(before, p)}
            )
            for p in paths
        )
        apply_changes(base, changes, locked)
    except (ValidationError, ValueError):
        raise unreadable() from None
    return changes


async def earlier_text(
    uow: TenantUnitOfWork,
    listing: Any,
    undone: Any,
    base: CanonicalListing,
) -> tuple[FixChange, ...]:
    """`rollback_changes` of the stored fix `undone` on `base`."""
    from app.services.generation_context import previous_listing

    if undone.after_version_id is None:
        raise unreadable()
    before_row = await uow.listing_versions.get(listing.id, undone.before_version_id)
    after_row = await uow.listing_versions.get(listing.id, undone.after_version_id)
    before, after = previous_listing(listing, before_row), previous_listing(listing, after_row)
    paths = () if after_row is None else tuple(after_row.changed_paths or ())
    if before is None or after is None or not 0 < len(paths) <= MAX_TARGET_FIELDS:
        raise unreadable()
    return rollback_changes(
        base,
        before,
        after,
        paths,
        locked=tuple(listing.locked_paths or ()),
    )


async def _report(uow: TenantUnitOfWork, scan_id: uuid.UUID) -> HealthReport | None:
    scan = await uow.health_scans.get(scan_id)
    if scan is None or scan.status != "succeeded" or not rf.readable_stored(scan.report):
        return None
    return HealthReport.model_validate(scan.report)


async def earlier_report(uow: TenantUnitOfWork, undone: Any) -> HealthReport:
    """The health check of the text the undone fix replaced (its before scan)."""
    report = await _report(uow, undone.before_scan_id)
    if report is None:
        raise unreadable()
    return report


async def drafted_report(uow: TenantUnitOfWork, undone: Any) -> HealthReport | None:
    """The health check of the version the undone fix wrote, while it was a draft (its after
    scan): what a draft of this listing can be scored on (`fix_checks.draft_unscorable`)."""
    return None if undone.after_scan_id is None else await _report(uow, undone.after_scan_id)


async def undone_fix(uow: TenantUnitOfWork, fix_id: uuid.UUID) -> Any | None:
    """The fix that `fix_id` undoes, or None when `fix_id` is not a rollback."""
    request = await uow.fix_events.request_of(fix_id)
    if request is None or request.reason_code != ROLLBACK or request.version_id is None:
        return None
    return await uow.optimization_versions.by_after_version(request.version_id)
