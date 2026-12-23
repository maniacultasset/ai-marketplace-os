"""W3CA-29 (v2-6 T30, T32): the competitor read, without a database.

- A missing listing is 404 before any set is read.
- A listing not on Amazon reads `comparables: null` with `marketplace_unsupported` (the closed
  `CannotMeasure` list; v2-6's `flipkart_no_api` is not in it) and reads no set.
- No stored set reads `comparables: null`.
- A stored set is returned as stored, with the price position recomputed from `own` and `items`
  exactly as the refresh computed it (the lower middle median, the own price's place); none when
  the pricing role is missing, there is no own price, or fewer than 2 prices.
- Every answer validates as `CompetitorsOut`."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from app.api.v1.schemas.competitors import CompetitorsOut
from app.core.errors import NotFoundError
from app.services.market_data.competitors import competitors_view

LISTING = uuid.uuid4()
AT = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)


def _item(asin: str, amount: str | None, currency: str = "INR") -> dict[str, Any]:
    out: dict[str, Any] = {"asin": asin, "title": f"Kurta {asin}", "product_type": "KURTA"}
    if amount is not None:
        out["price"] = {"amount": amount, "currency": currency}
    return out


def _row(
    *,
    own: str | None = "899.00",
    prices: tuple[str | None, ...] = ("799.00", "999.00", "849.00", "1099.00"),
    pricing: str = "ok",
    reasons: tuple[str, ...] = ("reviews", "ratings"),
) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        fetched_at=AT,
        anchor_asin="B0OWNKURTA",
        query=["cotton kurta"],
        own=None if own == "none" else _item("B0OWNKURTA", own),
        items=[_item(f"B0KURTA{i:03d}", p) for i, p in enumerate(prices)],
        pricing=pricing,
        partial=False,
        cannot_measure=list(reasons),
    )


class _Sets:
    def __init__(self, row: Any) -> None:
        self.row = row
        self.asked = 0

    async def latest(self, listing_id: uuid.UUID) -> Any:
        self.asked += 1
        return self.row


def _uow(row: Any, marketplace: str | None = "amazon") -> Any:
    listing = None if marketplace is None else SimpleNamespace(id=LISTING, marketplace=marketplace)

    async def get(listing_id: uuid.UUID) -> Any:
        return listing

    async def newest(*_a: Any) -> Any:
        return None

    return SimpleNamespace(
        listings=SimpleNamespace(get=get),
        comparables=_Sets(row),
        job_runs=SimpleNamespace(newest_for_entity=newest),
    )


async def _view(uow: Any) -> dict[str, Any]:
    out = await competitors_view(uow, LISTING)
    CompetitorsOut.model_validate(out)
    return out


async def test_missing_listing_is_404() -> None:
    uow = _uow(_row(), marketplace=None)
    with pytest.raises(NotFoundError):
        await competitors_view(uow, LISTING)
    assert uow.comparables.asked == 0


async def test_a_flipkart_listing_reads_unsupported_and_no_set() -> None:
    uow = _uow(_row(), marketplace="flipkart")
    out = await _view(uow)
    assert out == {
        "listing_id": LISTING,
        "comparables": None,
        "cannot_measure": ["marketplace_unsupported"],
    }
    assert uow.comparables.asked == 0


async def test_no_set_reads_null() -> None:
    out = await _view(_uow(None))
    assert out["comparables"] is None and out["cannot_measure"] == []


async def test_a_set_with_its_position() -> None:
    row = _row()
    out = await _view(_uow(row))
    got = out["comparables"]
    assert got["items"] == row.items and got["own"] == row.own
    assert got["cannot_measure"] == ["reviews", "ratings"]
    assert got["price_position"] == {
        "min": {"amount": "799.00", "currency": "INR"},
        "median": {"amount": "849.00", "currency": "INR"},  # the lower middle of 4
        "max": {"amount": "1099.00", "currency": "INR"},
        "own": "within",
    }


@pytest.mark.parametrize(
    ("own", "place"), [("700", "below"), ("1099.00", "within"), ("1200", "above")]
)
async def test_the_own_place(own: str, place: str) -> None:
    out = await _view(_uow(_row(own=own)))
    assert out["comparables"]["price_position"]["own"] == place


@pytest.mark.parametrize(
    "row",
    [
        _row(pricing="role_missing", prices=(None, None)),
        _row(pricing="role_missing"),  # guard: never a position without the role
        _row(own="none"),
        _row(own=None),
        _row(prices=("799.00",)),
        _row(prices=("799.00", None)),
    ],
    ids=[
        "role_missing",
        "role_missing_with_prices",
        "no_own",
        "own_unpriced",
        "one_price",
        "one_priced",
    ],
)
async def test_no_position(row: Any) -> None:
    out = await _view(_uow(row))
    assert out["comparables"]["price_position"] is None


async def test_a_foreign_comparable_price_is_never_compared() -> None:
    row = _row(prices=("799.00", "999.00"))
    row.items.append(_item("B0KURTA099", "5.00", "USD"))
    out = await _view(_uow(row))
    assert out["comparables"]["price_position"]["min"]["amount"] == "799.00"
