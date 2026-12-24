"""W1 audit P0-3: the staff snapshot refresh's target (`scans.refresh_target`) and the one
`refreshable` rule it shares with the scan job's fresh read (`scan_refresh.plan_refresh`); and what
a scan of a listing reads (`_resolve`), by the rule the fix request and the fix job share (`live_is_base`).
"""

from __future__ import annotations

import types
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from app.core.errors import ConflictError, NotFoundError
from app.services.listing_health import scans
from app.services.listing_health.scans import ScanTargetIn, refresh_target, refreshable
from app.workers.health_fix_job import _base_ok
from mkos_schemas.codes import ErrorCode

NOW = datetime(2026, 12, 11, tzinfo=UTC)


def _listing(**over: Any) -> Any:
    values: dict[str, Any] = {
        "id": uuid.uuid4(),
        "status": "published",
        "status_reason": None,
        "marketplace_state": "live",
        "paused_at": None,
        "archived_at": None,
    }
    return types.SimpleNamespace(**{**values, **over})


class _Rows:
    def __init__(self, found: dict[uuid.UUID, Any]) -> None:
        self.found = found

    async def get(self, row_id: uuid.UUID) -> Any:
        return self.found.get(row_id)

    async def latest_for_listing(self, listing_id: uuid.UUID) -> Any:
        return self.found.get(listing_id)


def _uow(listing: Any | None, snapshot: Any | None) -> Any:
    listings = {} if listing is None else {listing.id: listing}
    latest = {} if listing is None or snapshot is None else {listing.id: snapshot}
    return types.SimpleNamespace(listings=_Rows(listings), listing_snapshots=_Rows(latest))


REMOVED: dict[str, Any] = {
    "status": "blocked",
    "status_reason": "marketplace_action_required",
    "marketplace_state": "removed",
}


@pytest.mark.parametrize(
    ("over", "expected"),
    [
        ({}, True),
        # the marketplace removed it: no status sync reads it again, so a scan has to
        (REMOVED, True),
        ({**REMOVED, "paused_at": NOW}, False),
        ({**REMOVED, "archived_at": NOW}, False),
        # the other blocks with this reason: inactive, never confirmed, not permitted
        ({**REMOVED, "marketplace_state": "inactive"}, False),
        ({**REMOVED, "marketplace_state": "processing"}, False),
        ({**REMOVED, "marketplace_state": "rejected"}, False),
        # blocked or edited since for another reason
        ({**REMOVED, "status_reason": "corrections_exhausted"}, False),
        ({**REMOVED, "status": "needs_review", "status_reason": None}, False),
        ({"status": "approved"}, False),
        ({"status": "partially_published"}, False),
        ({"paused_at": NOW}, False),
        ({"archived_at": NOW}, False),
    ],
)
def test_refreshable_is_published_not_paused_not_archived(
    over: dict[str, Any], expected: bool
) -> None:
    assert refreshable(_listing(**over)) is expected


@pytest.mark.parametrize("over", [{}, REMOVED])
async def test_a_published_or_removed_listing_targets_its_latest_snapshot(
    over: dict[str, Any],
) -> None:
    listing = _listing(**over)
    snapshot = types.SimpleNamespace(id=uuid.uuid4())
    got = await refresh_target(_uow(listing, snapshot), listing.id)
    assert got == ScanTargetIn(snapshot_id=snapshot.id)


async def test_a_missing_listing_is_not_found() -> None:
    with pytest.raises(NotFoundError):
        await refresh_target(_uow(None, None), uuid.uuid4())


@pytest.mark.parametrize("over", [{"status": "approved"}, {"paused_at": NOW}, {"archived_at": NOW}])
async def test_a_listing_that_is_not_refreshable_is_a_conflict(over: dict[str, Any]) -> None:
    listing = _listing(**over)
    with pytest.raises(ConflictError) as raised:
        await refresh_target(_uow(listing, types.SimpleNamespace(id=uuid.uuid4())), listing.id)
    assert raised.value.code is ErrorCode.INVALID_STATUS_TRANSITION


async def test_a_published_listing_never_read_is_a_conflict() -> None:
    listing = _listing()
    with pytest.raises(ConflictError) as raised:
        await refresh_target(_uow(listing, None), listing.id)
    assert raised.value.code is ErrorCode.INVALID_STATUS_TRANSITION


LIVE, DRAFT, EDIT = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
FIXED = [uuid.uuid4() for _ in range(scans.MAX_REJECTED_FIXES)]


def _fixes(chain: dict[uuid.UUID, tuple[str, uuid.UUID]]) -> Any:
    """The fix rows by the version each one wrote; any other version is no fix's."""

    async def by_after_version(version_id: uuid.UUID) -> Any:
        found = chain.get(version_id)
        if found is None:
            return None
        return types.SimpleNamespace(state=found[0], before_version_id=found[1])

    return types.SimpleNamespace(by_after_version=by_after_version)


def _rejected(count: int, base: uuid.UUID) -> dict[uuid.UUID, tuple[str, uuid.UUID]]:
    """`count` rejected fixes in a row on `base`; the newest wrote `DRAFT`."""
    versions = [base, *FIXED[: count - 1], DRAFT]
    return {v: ("rejected", versions[n]) for n, v in enumerate(versions[1:])}


@pytest.mark.parametrize(
    ("chain", "live"),
    [
        (_rejected(2, LIVE), True),
        (_rejected(scans.MAX_REJECTED_FIXES, LIVE), True),
        (_rejected(scans.MAX_REJECTED_FIXES + 1, LIVE), False),  # the bound
        (_rejected(2, EDIT), False),  # a seller's edit under them is kept
        ({**_rejected(2, LIVE), FIXED[0]: ("verify_failed", LIVE)}, False),
        ({DRAFT: ("rejected", FIXED[0]), FIXED[0]: ("rejected", DRAFT)}, False),  # never loops
    ],
)
async def test_rejected_fixes_in_a_row_lead_back_to_what_is_live(
    chain: dict[uuid.UUID, tuple[str, uuid.UUID]], live: bool
) -> None:
    listing = _listing(current_version_id=DRAFT, published_version_id=LIVE)
    uow = types.SimpleNamespace(optimization_versions=_fixes(chain))
    assert await scans.live_is_base(uow, listing) is live  # type: ignore[arg-type]
    assert await _base_ok(uow, listing, LIVE) is live  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("current", "published", "fix", "live"),
    [
        (LIVE, LIVE, None, True),  # what is live is what is reviewed
        (None, None, None, True),  # an imported SKU with nothing drafted
        (DRAFT, LIVE, ("rejected", LIVE), True),  # D23: a rejected fix of the published version
        (DRAFT, LIVE, ("rejected", EDIT), False),  # a rejected fix of an edit: the edit is kept
        (DRAFT, LIVE, None, False),  # edited after publishing
        (DRAFT, LIVE, ("validated", LIVE), False),
        (DRAFT, None, None, False),  # sent, never accepted
        (DRAFT, None, ("rejected", EDIT), False),
    ],
)
async def test_a_scan_reads_what_a_fix_is_built_on(
    current: uuid.UUID | None,
    published: uuid.UUID | None,
    fix: tuple[str, uuid.UUID] | None,
    live: bool,
) -> None:
    listing = _listing(current_version_id=current, published_version_id=published)
    snapshot = types.SimpleNamespace(id=uuid.uuid4())
    uow = _uow(listing, snapshot)

    async def import_rooted(_listing_id: uuid.UUID) -> bool:
        return False

    uow.optimization_versions = _fixes({} if fix is None or current is None else {current: fix})
    uow.listings.import_rooted = import_rooted
    got = await scans._resolve(uow, 0, ScanTargetIn(listing_id=listing.id))
    if live:
        assert (got.snapshot_id, got.version_id) == (snapshot.id, None)
    else:
        assert (got.snapshot_id, got.version_id) == (None, current)
    assert got.lock_key == (snapshot.id if live else listing.id)
    # the fix job accepts the same base: the published version only while the scan reads it
    if published is not None:
        assert await _base_ok(uow, listing, published) is live
    if current is not None:
        assert await _base_ok(uow, listing, current)


async def test_an_edited_adopted_listing_is_scanned_live() -> None:
    """Its draft lacks the seller facts its PATCH never sends, so a draft scan would call a
    missing MRP critical; and its live copy is not what a fix starts from while it is edited."""
    listing = _listing(current_version_id=DRAFT, published_version_id=LIVE)
    snapshot = types.SimpleNamespace(id=uuid.uuid4())
    uow = _uow(listing, snapshot)

    async def none(_version_id: uuid.UUID) -> None:
        return None

    async def import_rooted(listing_id: uuid.UUID) -> bool:
        return bool(listing_id == listing.id)

    uow.optimization_versions = types.SimpleNamespace(by_after_version=none)
    uow.listings.import_rooted = import_rooted
    got = await scans._resolve(uow, 0, ScanTargetIn(listing_id=listing.id))
    assert (got.snapshot_id, got.version_id) == (snapshot.id, None)
    assert not await scans.live_is_base(uow, listing)
