"""v2-6 (Week 2; CODE-PLAN CD7): the keyword reads, without a database. A set is `stale` exactly
when the version it was read from is not the listing's current version (a listing with no
current version reads every set as stale); no set reads `keyword_set: null`; a missing listing is
404 before any set is read."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.errors import NotFoundError
from app.services.market_data import views

LISTING = uuid.uuid4()
CURRENT = uuid.uuid4()
OLDER = uuid.uuid4()
AT = datetime(2026, 12, 9, 9, 0, tzinfo=UTC)


def _set(version: uuid.UUID) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        scan_id=uuid.uuid4(),
        listing_version_id=version,
        engine_version="health-1.0",
        created_at=AT,
        clusters=[{"kind": "primary", "terms": []}],
        coverage=[{"kind": "primary", "covered_in": []}],
    )


class _Sets:
    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.asked: list[Any] = []

    async def latest(self, listing_id: uuid.UUID) -> Any:
        self.asked.append(("latest", listing_id))
        return self.rows[0] if self.rows else None


class _Listings:
    def __init__(self, listing: Any) -> None:
        self.listing = listing

    async def get(self, listing_id: uuid.UUID) -> Any:
        return self.listing if self.listing and self.listing.id == listing_id else None


def _uow(rows: list[Any], current: uuid.UUID | None = CURRENT, listing: bool = True) -> Any:
    found = SimpleNamespace(id=LISTING, current_version_id=current) if listing else None
    return SimpleNamespace(listings=_Listings(found), keyword_sets=_Sets(rows))


@pytest.mark.parametrize(
    ("version", "current", "stale"),
    [(CURRENT, CURRENT, False), (OLDER, CURRENT, True), (CURRENT, None, True)],
)
async def test_latest_is_stale_only_off_the_current_version(
    version: uuid.UUID, current: uuid.UUID | None, stale: bool
) -> None:
    row = _set(version)
    out = await views.keywords_view(_uow([row], current), LISTING)
    assert out["listing_id"] == LISTING
    assert out["keyword_set"]["id"] == row.id and out["keyword_set"]["stale"] is stale
    assert out["keyword_set"]["clusters"] == row.clusters
    assert out["keyword_set"]["coverage"] == row.coverage


async def test_no_set_reads_null() -> None:
    assert (await views.keywords_view(_uow([]), LISTING))["keyword_set"] is None


async def test_a_missing_listing_is_404_before_any_set_is_read() -> None:
    uow = _uow([_set(CURRENT)], listing=False)
    with pytest.raises(NotFoundError):
        await views.keywords_view(uow, LISTING)
    assert uow.keyword_sets.asked == []
