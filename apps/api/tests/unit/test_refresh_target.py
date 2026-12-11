"""W1 audit P0-3: the staff snapshot refresh's target (`scans.refresh_target`) and the one
`refreshable` rule it shares with the scan job's fresh read (`scan_refresh.plan_refresh`)."""

from __future__ import annotations

import types
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from app.core.errors import ConflictError, NotFoundError
from app.services.listing_health.scans import ScanTargetIn, refresh_target, refreshable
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
