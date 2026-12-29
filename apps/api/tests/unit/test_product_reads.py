"""V2 week 2 T15: what a research about a product reads of that product. A size is its style; only
a real Amazon type counts; the price of a style with none of its own is its sizes' price when all
of them have the same one, never one of several."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from app.services.market_data.product_reads import (
    amazon_type,
    own_asins,
    product_price,
    research_owner,
)

AT = datetime(2026, 12, 28, 9, 0, tzinfo=UTC)
STYLE = uuid.uuid4()


def _product(price: str | None = None, *, at: datetime = AT, **over: Any) -> Any:
    return SimpleNamespace(
        **{
            "id": uuid.uuid4(),
            "parent_product_id": None,
            "variation_theme": None,
            "category": "tshirts",
            "selling_price": None if price is None else Decimal(price),
            "provenance": {"selling_price": {"updated_at": at.isoformat()}},
            "updated_at": at + timedelta(days=9),
            **over,
        }
    )


def _uow(
    *products: Any, children: tuple[Any, ...] = (), listings: Any = (), items: Any = ()
) -> Any:
    by_id = {p.id: p for p in products}
    asked: list[Any] = []

    async def get_by_id(id: uuid.UUID) -> Any:
        return by_id.get(id)

    async def live_children(style_id: uuid.UUID) -> Any:
        asked.append("children")
        return list(children)

    async def product_type(marketplace: str, category: str) -> str | None:
        asked.append((marketplace, category))
        return "SHIRT" if category == "tshirts" else None

    async def for_product(product_id: uuid.UUID) -> Any:
        return list(listings)

    async def for_listings(ids: Any) -> Any:
        return [i for i in items if i.listing_id in ids]

    return SimpleNamespace(
        asked=asked,
        products=SimpleNamespace(get_by_id=get_by_id, live_children=live_children),
        templates=SimpleNamespace(product_type=product_type),
        listings=SimpleNamespace(for_product=for_product),
        listing_items=SimpleNamespace(for_listings=for_listings),
    )


async def test_a_size_is_its_style_and_a_missing_one_is_none() -> None:
    style = _product(id=STYLE, variation_theme="size_color")
    size = _product(parent_product_id=STYLE)
    alone = _product()
    uow = _uow(style, size, alone)
    assert await research_owner(uow, size.id) is style
    assert await research_owner(uow, STYLE) is style
    assert await research_owner(uow, alone.id) is alone
    assert await research_owner(uow, uuid.uuid4()) is None


@pytest.mark.parametrize(
    ("category", "want"), [("tshirts", "SHIRT"), ("other_clothing", None), (None, None), ("", None)]
)
async def test_only_a_real_amazon_type(category: str | None, want: str | None) -> None:
    assert await amazon_type(_uow(), _product(category=category)) == want


async def test_its_own_price_first_and_no_size_is_read() -> None:
    uow = _uow(children=(_product("499.00"),))
    price = await product_price(uow, _product("699.00", variation_theme="size_color"))
    assert price is not None and (price.price.amount, price.at) == ("699.00", AT)
    assert uow.asked == []


async def test_a_style_has_the_one_price_all_its_sizes_have() -> None:
    later = AT + timedelta(hours=2)
    uow = _uow(children=(_product("699.00", at=later), _product("699.00")))
    price = await product_price(uow, _product(variation_theme="size_color"))
    assert price is not None and price.price.amount == "699.00"
    assert (price.source, price.at) == ("kuinn", later)  # when the last size got it


@pytest.mark.parametrize(
    "sizes",
    [(), ("699.00", "749.00"), ("699.00", None), (None, None)],
    ids=["no_sizes", "two_prices", "one_unpriced", "none"],
)
async def test_one_of_several_prices_is_never_picked(sizes: tuple[str | None, ...]) -> None:
    uow = _uow(children=tuple(_product(s) for s in sizes))
    assert await product_price(uow, _product(variation_theme="size_color")) is None


async def test_a_single_product_without_a_price_has_none() -> None:
    uow = _uow()
    assert await product_price(uow, _product()) is None and uow.asked == []


async def test_its_own_amazon_items_and_no_other() -> None:
    amazon, flipkart = uuid.uuid4(), uuid.uuid4()
    listings = [
        SimpleNamespace(id=amazon, marketplace="amazon"),
        SimpleNamespace(id=flipkart, marketplace="flipkart"),
    ]
    items = [
        SimpleNamespace(listing_id=amazon, external_id="B0OWN00002"),
        SimpleNamespace(listing_id=amazon, external_id="B0OWN00001"),
        SimpleNamespace(listing_id=amazon, external_id=None),
        SimpleNamespace(listing_id=flipkart, external_id="FSN1234567"),
    ]
    uow = _uow(listings=listings, items=items)
    assert await own_asins(uow, _product()) == ("B0OWN00001", "B0OWN00002")
