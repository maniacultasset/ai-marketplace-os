"""T10 (0054): the one stored shape of the own price: `{amount, currency, source, at}`, written
and read by one module. The amount is the text as given, the time is UTC, and what cannot be
read is no price: a source or a time is never guessed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters.market import MarketAmount
from app.services.market_data.own_price import (
    OWN_FROM_AMAZON,
    OWN_FROM_KUINN,
    OwnPrice,
    read_own_price,
    saved_price,
    stored_own_price,
)

AT = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
IST = timezone(timedelta(hours=5, minutes=30))
STORED: dict[str, Any] = {
    "amount": "450.00",
    "currency": "INR",
    "source": "amazon_listing",
    "at": "2026-12-28T10:00:00+00:00",
}


def test_the_stored_shape() -> None:
    price = OwnPrice(MarketAmount("450.00", "INR"), OWN_FROM_AMAZON, AT)
    assert stored_own_price(price) == STORED
    assert stored_own_price(None) is None


def test_what_is_stored_reads_back_the_same() -> None:
    for source in (OWN_FROM_AMAZON, OWN_FROM_KUINN):
        price = OwnPrice(MarketAmount("699", "INR"), source, AT)
        assert read_own_price(stored_own_price(price)) == price


def test_the_time_is_stored_in_utc() -> None:
    price = OwnPrice(MarketAmount("699", "INR"), OWN_FROM_KUINN, AT.astimezone(IST))
    assert stored_own_price(price) == {**STORED, "amount": "699", "source": "kuinn"}


@pytest.mark.parametrize("source", ["", " ", "x" * 65, None])
def test_a_price_without_a_source_is_refused(source: Any) -> None:
    with pytest.raises(ValueError, match="source"):
        OwnPrice(MarketAmount("699", "INR"), source, AT)


@pytest.mark.parametrize("at", [datetime(2026, 12, 28, 10, 0), None, "2026-12-28"])
def test_a_price_without_a_time_with_its_zone_is_refused(at: Any) -> None:
    with pytest.raises(ValueError, match="time"):
        OwnPrice(MarketAmount("699", "INR"), OWN_FROM_KUINN, at)


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        "450.00",
        {},
        {**STORED, "amount": 450.0},
        {**STORED, "amount": "-1"},
        {**STORED, "currency": "rupees"},
        {**STORED, "source": None},
        {**STORED, "at": "yesterday"},
        {**STORED, "at": "2026-12-28T10:00:00"},
        {**STORED, "at": None},
        {k: v for k, v in STORED.items() if k != "source"},
    ],
)
def test_what_cannot_be_read_is_no_price(value: Any) -> None:
    assert read_own_price(value) is None


def test_a_source_added_later_still_reads() -> None:
    """After a way back to an older image, a source it does not know is kept as text."""
    found = read_own_price({**STORED, "source": "typed_target", "note": "new"})
    assert found == OwnPrice(MarketAmount("450.00", "INR"), "typed_target", AT)


def test_the_stored_shape_fits_the_database_check() -> None:
    """`ck_comparables_own_price` allows 1 KiB."""
    import json

    longest = OwnPrice(MarketAmount("9" * 12 + ".999999", "INR"), "x" * 64, AT)
    assert len(json.dumps(stored_own_price(longest))) < 512


# ---- the price saved on a product (T14) ----

TYPED = "2026-12-28T09:00:00.000000Z"
CHANGED = AT + timedelta(hours=3)


def _product(price: str | None = "699.00", fact: object = None) -> Any:
    return SimpleNamespace(
        selling_price=None if price is None else Decimal(price),
        provenance={"title": {"updated_at": "2026-12-01T00:00:00Z"}, "selling_price": fact},
        updated_at=CHANGED,
    )


def test_a_saved_price_has_the_time_it_was_saved() -> None:
    price = saved_price(_product(fact={"source": "seller", "updated_at": TYPED}), "INR")
    assert price == OwnPrice(
        MarketAmount("699.00", "INR"), OWN_FROM_KUINN, datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
    )


@pytest.mark.parametrize(
    "fact",
    [None, {}, "x", {"updated_at": None}, {"updated_at": "soon"}, {"updated_at": "2026-12-28"}],
)
def test_without_its_own_time_it_has_the_products_last_change(fact: object) -> None:
    price = saved_price(_product(fact=fact), "INR")
    assert price is not None and price.at == CHANGED and price.source == OWN_FROM_KUINN


def test_no_price_or_no_currency_is_none() -> None:
    assert saved_price(_product(None), "INR") is None
    assert saved_price(_product(), None) is None
    assert saved_price(None, "INR") is None
