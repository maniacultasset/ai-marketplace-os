"""The one display state of a listing, and the re-check on read (prod QA 2026-11-09, item 1).

A listing could read `validated` ("Ready to approve") while the marketplace check of its version,
run with today's rules and definitions, blocks it: the verdict was stored before those changed
and nothing asked again. Every screen then disagreed with the Review screen. Two fixes:

- `display_state(listing, needs_you)`: the state every screen shows, computed here so the
  Overview card, the product header, the Products list, Home and the Inbox agree. A listing a
  person could approve (`validated`, `needs_review`), that a check blocked, or that is published
  and not sold by the marketplace (`inactive`), with open blocking issues on its current version,
  is `needs_you` (`home.seller_acts`); `needs_you_count` is those issues. A listing
  held back by nothing but a marketplace format Kuinn does not hold yet is `draft`: written and
  kept, with nothing for a person to fix or approve (`waits`; `publish_state` says why).
- `recheck_stale(uow, principal, listing)`: a reviewable listing whose stored verdict no longer
  matches a check with the current rules, template, facts and marketplace definition is
  validated again (`validate_listing`, the same path as "Run checks"): its status moves, the
  check's issues are synced and its questions open in the Inbox. A check that still matches
  writes nothing. Reads run it on one listing (detail, every time; also one a check blocked for a
  missing marketplace format, `_held_by_format`: the format may have arrived since), and on a
  list's rows: every row of a product's list, at most `LIST_RECHECK_CAP` reviewable rows of another list's first
  page. A check costs about 25 queries, so a list skips a row this process checked in the last
  `LIST_RECHECK_TTL_S` seconds with the same version, status and status time (`_checked`); the
  Review screen's detail read is never skipped. The Inbox reads (`recheck_queue`) check the
  review queue the same way, so missing facts behind a stale verdict reach the Inbox; they leave
  out the listings that only wait for a format, which would push out real work (opening one
  still checks it).
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from typing import Any, Final, Literal

from app.core.errors import NotFoundError
from app.core.logging import get_logger
from app.core.rbac import Principal
from app.repositories.home import CHECK_REASONS, seller_acts
from app.repositories.uow import TenantUnitOfWork

log = get_logger(__name__)

DisplayState = Literal[
    "draft",
    "working",
    "needs_you",
    "needs_review",
    "ready_to_approve",
    "ready_to_list",
    "submitting",
    "published",
    "blocked",
    "error",
]
PublishState = Literal["open", "waiting_for_format"]
REVIEWABLE: Final = frozenset({"validated", "needs_review"})
LIST_RECHECK_CAP: Final = 5
LIST_RECHECK_TTL_S: Final = 120.0
QUEUE_SCAN: Final = 50
_CHECKED_MAX: Final = 4096
# (listing id, current version, status, status_changed_at) -> monotonic time of its last check
_checked: dict[tuple[Any, ...], float] = {}
_BY_STATUS: Final[dict[str, DisplayState]] = {
    "created": "draft",
    "generating": "working",
    "validated": "ready_to_approve",
    "needs_review": "needs_review",
    "approved": "ready_to_list",
    "publishing": "submitting",
    "published": "published",
    "blocked": "blocked",
    "failed": "error",
}


def waits(listing: Any, needs_you: int, publish_state: PublishState | None) -> bool:
    """The listing waits for the marketplace format and for nothing else (`home.waiting_only` is
    the same rule in SQL)."""
    return (
        publish_state == "waiting_for_format"
        and needs_you == 0
        and (
            listing.status in REVIEWABLE
            or (listing.status == "blocked" and listing.status_reason in CHECK_REASONS)
        )
    )


def display_state(
    listing: Any, needs_you: int, publish_state: PublishState | None = None
) -> DisplayState:
    # an older payload's row has no marketplace state (`ListingOut._display_from_status`)
    if needs_you > 0 and seller_acts(listing.status, getattr(listing, "marketplace_state", "")):
        return "needs_you"
    if waits(listing, needs_you, publish_state):
        return "draft"
    return _BY_STATUS[listing.status]


def display_fields(
    listing: Any, needs_you: int, publish_state: PublishState | None = None
) -> dict[str, Any]:
    return {
        "display_state": display_state(listing, needs_you, publish_state),
        "needs_you_count": needs_you,
        "publish_state": publish_state,
    }


async def needs_you_counts(uow: TenantUnitOfWork, listings: Sequence[Any]) -> dict[Any, int]:
    """Open blocking issues per listing on its current version, one query for the page (a missing
    marketplace format is not one: `listing_issues.format_missing`)."""
    return await uow.listing_issues.open_error_counts(
        [(row.id, row.current_version_id) for row in listings]
    )


async def publish_states(uow: TenantUnitOfWork, listings: Sequence[Any]) -> dict[Any, PublishState]:
    """Per listing with a version: `waiting_for_format` while Kuinn holds no marketplace format
    for it, else `open` (sending is not held back by a missing format; other problems may still
    be). One query for the page. A listing with no version has no entry: nothing was checked."""
    pairs = [(row.id, row.current_version_id) for row in listings if row.current_version_id]
    waiting = await uow.listing_issues.waiting_for_format(pairs)
    return {i: "waiting_for_format" if i in waiting else "open" for i, _ in pairs}


def _checkable(listing: Any) -> bool:
    return (
        listing.status in REVIEWABLE
        and listing.current_version_id is not None
        and listing.paused_at is None
        and listing.archived_at is None
    )


async def _held_by_format(uow: TenantUnitOfWork, listing: Any) -> bool:
    """A check blocked it, with the missing marketplace format among its reasons: the format may
    have arrived since, and no list shows such a draft as work, so opening it asks again."""
    if (
        listing.status != "blocked"
        or listing.status_reason not in CHECK_REASONS
        or listing.current_version_id is None
        or listing.paused_at is not None
        or listing.archived_at is not None
    ):
        return False
    pair = (listing.id, listing.current_version_id)
    return listing.id in await uow.listing_issues.waiting_for_format([pair])


async def is_stale(uow: TenantUnitOfWork, listing: Any) -> bool:
    """Whether a check now would differ from the stored verdict of the current version: no run
    with today's pins, other "facts changed" or keyword byte-limit items, other blocking photo-check items than the
    open `vision_model` rows, or other blocking marketplace-check items than the open `schema`
    rows."""
    from app.services.adapter_check import adapter_check, without_repeats
    from app.services.adopted_checks import adopted_scope, adopted_view
    from app.services.generation_context import previous_listing
    from app.services.listing_validate import (
        photo_report,
        photos_changed,
        same_flags,
        schema_changed,
    )
    from app.services.listings import rules_check

    version = await uow.listing_versions.current(listing)
    canonical = previous_listing(listing, version)
    if version is None or canonical is None:
        return False
    check = await rules_check(uow, listing, canonical)
    pins = check.pins
    same = await uow.validation_runs.find_equal_pins(
        version.id, pins.rules_version, pins.template_id, pins.template_version, pins.facts_digest
    )
    if same is None or not same_flags(same, check.report):
        return True
    # v2-5 W2-A: an adopted listing is checked as `validate_listing` checks it (`adopted_checks`)
    scope = await adopted_scope(uow, listing, canonical, version.changed_paths)
    if scope is None and await photos_changed(
        uow, listing, await photo_report(uow, canonical, version)
    ):
        return True  # a photo re-checked since (new photo rules, a fixed photo)
    adapter = await adapter_check(uow, listing.id)
    if adapter is not None and scope is not None:
        adapter = adopted_view(adapter, scope)
    return adapter is not None and await schema_changed(
        uow, listing, without_repeats(adapter, check.report)
    )


async def recheck_stale(
    uow: TenantUnitOfWork, principal: Principal, listing: Any, *, wait: bool = True
) -> Any:
    """The listing, validated again first when its stored verdict is stale (module docstring).
    Under the row lock, so two reads at once (Home asks listings, tasks and issues together)
    check once: the second sees the first's verdict and writes nothing. `wait=False` (a list):
    a row another transaction holds is skipped, so reads that lock several rows never wait on
    each other (no deadlock); that transaction is checking or changing it already."""
    from app.services.listing_validate import validate_listing

    if not _checkable(listing) and not await _held_by_format(uow, listing):
        return listing
    locked = await uow.listings.get_for_update(listing.id, skip_locked=not wait)
    if locked is None:
        return listing
    if not _checkable(locked) and not await _held_by_format(uow, locked):
        return locked
    try:
        if not await is_stale(uow, locked):
            return locked
    except NotFoundError:
        return locked  # the product is gone: the read answers as it is
    await validate_listing(uow, principal, listing.id, None)
    log.info("listing.rechecked_on_read", listing_id=str(listing.id))
    fresh = await uow.listings.get(listing.id)
    return listing if fresh is None else fresh


def _key(listing: Any) -> tuple[Any, ...]:
    return (listing.id, listing.current_version_id, listing.status, listing.status_changed_at)


def _recent(listing: Any, now: float) -> bool:
    at = _checked.get(_key(listing))
    return at is not None and now - at < LIST_RECHECK_TTL_S


def _mark(listing: Any, now: float) -> None:
    if len(_checked) >= _CHECKED_MAX:
        _checked.clear()
    _checked[_key(listing)] = now


async def recheck_queue(uow: TenantUnitOfWork, principal: Principal) -> None:
    """The Inbox reads (open tasks and issues, first page): up to `LIST_RECHECK_CAP` of the
    review queue's oldest `QUEUE_SCAN` listings not checked lately, so a stale "passed" opens its questions and issues before the
    Inbox answers, even when no listing screen was read first (prod QA 9 Nov, item 9). The
    listings that only wait for a format are left out of the scan itself, or they would fill it."""
    from app.repositories.listings import ListingFilter

    rows: list[Any] = []
    for status in sorted(REVIEWABLE):
        page, _ = await uow.listings.page(
            ListingFilter(status=status, skip_waiting=True), after=None, limit=QUEUE_SCAN
        )
        rows.extend(page)
    # rows checked lately are skipped, so successive reads move on through a longer queue
    await recheck_page(uow, principal, rows, cap=LIST_RECHECK_CAP)


async def recheck_page(
    uow: TenantUnitOfWork, principal: Principal, rows: Sequence[Any], *, cap: int | None
) -> list[Any]:
    """`recheck_stale` on the reviewable rows not checked lately (at most `cap` of them), in
    place of each row."""
    out = list(rows)
    budget = len(out) if cap is None else cap
    now = time.monotonic()
    for i, row in enumerate(out):
        if budget <= 0:
            break
        if _checkable(row) and not _recent(row, now):
            budget -= 1
            out[i] = await recheck_stale(uow, principal, row, wait=False)
            _mark(out[i], now)
    return out
