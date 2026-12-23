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


@pytest.mark.parametrize(
    ("over", "expected"),
    [
        ({}, True),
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


async def test_a_published_listing_targets_its_latest_snapshot() -> None:
    listing = _listing()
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

    async def by_after_version(version_id: uuid.UUID) -> Any:
        assert version_id == current
        if fix is None:
            return None
        return types.SimpleNamespace(state=fix[0], before_version_id=fix[1])

    async def import_rooted(_listing_id: uuid.UUID) -> bool:
        return False

    uow.optimization_versions = types.SimpleNamespace(by_after_version=by_after_version)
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
