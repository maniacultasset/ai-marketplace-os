"""W4-P3 PROFIT-11 (v2-6 T34, tier A): the profit check without a database.

- With a listing: the tenant's listing names the pair; a missing (or another tenant's) listing is
  404 before anything else is read.
- With a marketplace and category: the pair must be one the fee-table list shows, else 422 at
  `category` (so the list and the calculate agree).
- Every answer is `fee_source` `none` with `fees_not_set`, and every fee and every amount that
  needs a fee is null, never 0. `price_above_mrp` is the only other warning (it needs no fee).
- Nothing is written: the fake unit of work has only the reads.
- If `resolve_fees` ever gives a source, tier A refuses to make up a number.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from app.api.v1.schemas.profit import ProfitIn, ProfitOut
from app.core.errors import InputError, NotFoundError
from app.repositories.templates import CurrentMapping
from app.services.market_data import profit_check
from app.services.market_data.fee_tables import FeeResolution
from app.services.market_data.profit_check import profit_view

NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
LISTING = uuid.UUID("0b1c2d3e-0000-4000-8000-00000000e001")
MONEY = (
    "fees",
    "payout_paise",
    "profit_paise",
    "margin_bps",
    "break_even_paise",
    "target_price_paise",
    "fee_table_version",
)
BASE: dict[str, Any] = {
    "price_paise": 49_950,
    "cost_paise": 20_000,
    "gst_bps": 500,
    "shipping_paise": 0,
    "packaging_paise": 0,
    "return_bps": 0,
    "ad_bps": 0,
}


class _Listings:
    def __init__(self, row: Any | None) -> None:
        self.row = row
        self.asked: list[uuid.UUID] = []

    async def get(self, listing_id: uuid.UUID) -> Any | None:
        self.asked.append(listing_id)
        return self.row


class _Templates:
    def __init__(self, *pairs: tuple[str, str]) -> None:
        self.pairs = pairs
        self.asked = 0

    async def current_mappings(self) -> list[CurrentMapping]:
        self.asked += 1
        return [CurrentMapping(m, c, 1, "KURTA", None) for m, c in self.pairs]


class _Fake:
    """Only the reads the check may make; any other attribute fails the test."""

    def __init__(self, listing: Any | None = None, *pairs: tuple[str, str]) -> None:
        self.listings = _Listings(listing)
        self.templates = _Templates(*pairs)

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the profit check touched uow.{name}")


def _Uow(listing: Any | None = None, *pairs: tuple[str, str]) -> Any:  # noqa: N802
    return _Fake(listing, *pairs)


def _inputs(**extra: Any) -> dict[str, Any]:
    return ProfitIn.model_validate({**BASE, **extra}).model_dump()


def _assert_unknown(out: dict[str, Any]) -> None:
    ProfitOut.model_validate(out)
    assert out["fee_source"] == "none"
    assert out["warnings"][0] == "fees_not_set"
    for name in MONEY:
        assert out[name] is None, name  # unknown is null, never 0


async def test_a_listing_reads_the_honest_unknown() -> None:
    uow = _Uow(SimpleNamespace(id=LISTING, marketplace="amazon", category="kurta"))
    out = await profit_view(uow, _inputs(listing_id=str(LISTING)), NOW)
    _assert_unknown(out)
    assert out["warnings"] == ["fees_not_set"] and out["reasons"] == []
    assert uow.listings.asked == [LISTING]


async def test_a_missing_listing_is_404_before_any_other_read() -> None:
    uow = _Uow(None, ("amazon", "kurta"))
    with pytest.raises(NotFoundError):
        await profit_view(uow, _inputs(listing_id=str(LISTING)), NOW)
    assert uow.templates.asked == 0


async def test_a_known_pair_reads_the_honest_unknown() -> None:
    uow = _Uow(None, ("amazon", "kurta"), ("flipkart", "kurta"))
    out = await profit_view(uow, _inputs(marketplace="flipkart", category="kurta"), NOW)
    _assert_unknown(out)
    assert uow.listings.asked == []


@pytest.mark.parametrize(
    ("marketplace", "category"),
    [("amazon", "saree"), ("myntra", "kurta"), ("meesho", "saree")],
)
async def test_an_unknown_pair_is_422_at_category(marketplace: str, category: str) -> None:
    uow = _Uow(None, ("amazon", "kurta"), ("flipkart", "kurta"))
    with pytest.raises(InputError) as raised:
        await profit_view(uow, _inputs(marketplace=marketplace, category=category), NOW)
    assert raised.value.field == "category"


@pytest.mark.parametrize(
    ("mrp", "warnings"),
    [
        (None, ["fees_not_set"]),
        (49_950, ["fees_not_set"]),
        (49_951, ["fees_not_set"]),
        (49_949, ["fees_not_set", "price_above_mrp"]),
    ],
)
async def test_price_above_mrp_is_the_only_other_warning(
    mrp: int | None, warnings: list[str]
) -> None:
    uow = _Uow(None, ("amazon", "kurta"))
    extra: dict[str, Any] = {"marketplace": "amazon", "category": "kurta"}
    if mrp is not None:
        extra["mrp_paise"] = mrp
    out = await profit_view(uow, _inputs(**extra), NOW)
    _assert_unknown(out)
    assert out["warnings"] == warnings


async def test_the_costs_never_turn_into_a_number() -> None:
    # every input at its largest still gives no amount: tier A has no formula
    uow = _Uow(None, ("amazon", "kurta"))
    out = await profit_view(
        uow,
        _inputs(
            marketplace="amazon",
            category="kurta",
            cost_paise=0,
            target_margin_bps=2_000,
            return_bps=10_000,
            ad_bps=10_000,
        ),
        NOW,
    )
    _assert_unknown(out)


async def test_tier_a_refuses_a_fee_source(monkeypatch: pytest.MonkeyPatch) -> None:
    async def a_table(*_a: Any, **_k: Any) -> FeeResolution:
        return FeeResolution(source="fee_table", rules={}, version=1)

    monkeypatch.setattr(profit_check, "resolve_fees", a_table)
    uow = _Uow(None, ("amazon", "kurta"))
    with pytest.raises(RuntimeError):
        await profit_view(uow, _inputs(marketplace="amazon", category="kurta"), NOW)
