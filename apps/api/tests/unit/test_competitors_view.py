"""W3CA-29 (v2-6 T30, T32): the competitor read, without a database.

- A missing listing is 404 before any set is read.
- A listing not on Amazon reads `comparables: null` with `marketplace_unsupported` (the closed
  `CannotMeasure` list; v2-6's `flipkart_no_api` is not in it) and reads no set.
- No stored set reads `comparables: null`.
- A stored set is returned as stored, with the price position recomputed from `own` and `items`
  exactly as the refresh computed it (the lower middle median, the own price's place); none when
  the pricing role is missing, there is no own price, or fewer than 2 prices.
- A set with no stored `own` (an item with no ASIN yet) is placed by the product's selling price,
  the anchor item's own product first; `price` then leaves the reasons. The stored row is never
  changed, and the item and products are read only in that case.
- Every answer validates as `CompetitorsOut`."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from app.api.v1.schemas.competitors import CompetitorsOut, ProductResearchOut
from app.core.errors import NotFoundError
from app.services.market_data.competitors import competitors_view, product_research_view

LISTING = uuid.uuid4()
PRODUCT = uuid.uuid4()
SIZE = uuid.uuid4()
AT = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
SAVED = "2026-12-18T08:30:00.000000Z"
CATALOG = {"source": "amazon_catalog", "at": AT}
PRICE_READ = {"source": "amazon_price", "at": AT}
FIVE = ("499.00", "599.00", "649.00", "749.00", "899.00")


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
    anchor_asin: str | None = "B0OWNKURTA",
    own_price: dict[str, str] | None = None,
) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        fetched_at=AT,
        anchor_asin=anchor_asin,
        anchor_sku="SKU-1",
        query=["cotton kurta"],
        own=None if own == "none" else _item("B0OWNKURTA", own),
        items=[_item(f"B0KURTA{i:03d}", p) for i, p in enumerate(prices)],
        pricing=pricing,
        partial=False,
        cannot_measure=list(reasons),
        own_price=own_price,
    )


class _Sets:
    def __init__(self, row: Any) -> None:
        self.row = row
        self.asked = 0

    async def latest(self, listing_id: uuid.UUID) -> Any:
        self.asked += 1
        return self.row


def _entry(
    role: str = "standalone",
    sku: str = "SKU-1",
    product: uuid.UUID = PRODUCT,
    asin: str | None = None,
) -> Any:
    return SimpleNamespace(item_role=role, seller_sku=sku, external_id=asin, product_id=product)


class _Entries:
    def __init__(self, entries: tuple[Any, ...]) -> None:
        self.entries = entries
        self.asked = 0

    async def for_listing(self, listing_id: uuid.UUID) -> Any:
        self.asked += 1
        return list(self.entries)


class _Products:
    """Live products by id with their selling price; one not listed is deleted."""

    def __init__(self, prices: dict[uuid.UUID, str | None]) -> None:
        self.prices = prices
        self.asked = 0

    async def get_by_id(self, id: uuid.UUID) -> Any:
        self.asked += 1
        if id not in self.prices:
            return None
        price = self.prices[id]
        return SimpleNamespace(
            id=id,
            selling_price=None if price is None else Decimal(price),
            provenance={"selling_price": {"source": "seller", "updated_at": SAVED}},
            updated_at=AT,
        )


def _uow(
    row: Any,
    marketplace: str | None = "amazon",
    *,
    entries: tuple[Any, ...] = (_entry(),),
    prices: dict[uuid.UUID, str | None] | None = None,
) -> Any:
    listing = (
        None
        if marketplace is None
        else SimpleNamespace(id=LISTING, marketplace=marketplace, product_id=PRODUCT)
    )

    async def get(listing_id: uuid.UUID) -> Any:
        return listing

    async def newest(*_a: Any) -> Any:
        return None

    return SimpleNamespace(
        listings=SimpleNamespace(get=get),
        comparables=_Sets(row),
        job_runs=SimpleNamespace(newest_for_entity=newest),
        listing_items=_Entries(entries),
        products=_Products({PRODUCT: None} if prices is None else prices),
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
    assert got["items"] == [
        {**i, "facts_source": CATALOG, "price_source": PRICE_READ} for i in row.items
    ]
    # a set from before the source was kept: its own price has none, and none is made up
    assert got["own"] == {**row.own, "facts_source": CATALOG, "price_source": None}
    assert got["cannot_measure"] == ["reviews", "ratings"]
    assert got["price_position"] == {
        "min": {"amount": "799.00", "currency": "INR"},
        "median": {"amount": "849.00", "currency": "INR"},  # the lower middle of 4
        "max": {"amount": "1099.00", "currency": "INR"},
        "own": "within",
        "own_price": {"amount": "899.00", "currency": "INR"},
        "own_source": None,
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


# ---- no stored own item: the product's selling price is placed ----


def _draft(prices: tuple[str | None, ...] = FIVE, **over: Any) -> Any:
    """A stored set of a listing whose item has no ASIN yet."""
    values: dict[str, Any] = {"reasons": ("reviews", "ratings", "price"), **over}
    return _row(own="none", prices=prices, anchor_asin=None, **values)


async def test_the_products_price_is_placed_without_an_own_amazon_item() -> None:
    row = _draft()
    out = (await _view(_uow(row, prices={PRODUCT: "699.00"})))["comparables"]
    assert out["price_position"] == {
        "min": {"amount": "499.00", "currency": "INR"},
        "median": {"amount": "649.00", "currency": "INR"},
        "max": {"amount": "899.00", "currency": "INR"},
        "own": "within",
        "own_price": {"amount": "699.00", "currency": "INR"},
        "own_source": {"source": "kuinn", "at": datetime(2026, 12, 18, 8, 30, tzinfo=UTC)},
    }
    assert out["cannot_measure"] == ["reviews", "ratings"]
    assert out["own"] is None  # the place only: no own item is made up
    # the stored row stays as the refresh wrote it
    assert row.own is None and row.cannot_measure == ["reviews", "ratings", "price"]


@pytest.mark.parametrize(
    ("price", "place"),
    [
        ("450.00", "below"),
        ("499.00", "within"),
        ("899.00", "within"),
        ("950.00", "above"),
    ],
)
async def test_the_products_place(price: str, place: str) -> None:
    out = await _view(_uow(_draft(), prices={PRODUCT: price}))
    assert out["comparables"]["price_position"]["own"] == place


@pytest.mark.parametrize(
    ("sizes", "place"),
    [
        ({SIZE: "450.00", PRODUCT: "950.00"}, "below"),  # the size's own price first
        ({SIZE: None, PRODUCT: "950.00"}, "above"),  # else the style's
        ({PRODUCT: "950.00"}, "above"),  # the size was deleted
    ],
    ids=["size", "style", "size_deleted"],
)
async def test_a_size_is_placed_by_its_own_price_first(
    sizes: dict[uuid.UUID, str | None], place: str
) -> None:
    entries = (_entry("parent", "SKU-0"), _entry("child", "SKU-1", SIZE))
    out = await _view(_uow(_draft(), entries=entries, prices=sizes))
    assert out["comparables"]["price_position"]["own"] == place


@pytest.mark.parametrize(
    ("row", "price"),
    [
        (_draft(), None),
        (_draft(prices=("499.00",), reasons=("price", "too_few_prices")), "699.00"),
        (_draft(prices=(), reasons=("price", "too_few_prices")), "699.00"),
        (_draft(pricing="role_missing", reasons=("pricing_role_missing", "price")), "699.00"),
    ],
    ids=["no_selling_price", "one_price", "no_prices", "role_missing"],
)
async def test_no_place_without_an_own_item_keeps_the_reasons(row: Any, price: str | None) -> None:
    out = (await _view(_uow(row, prices={PRODUCT: price})))["comparables"]
    assert out["price_position"] is None
    assert out["cannot_measure"] == row.cannot_measure


async def test_an_item_on_amazon_that_was_not_returned_has_no_place() -> None:
    """Its price on Amazon can differ from the product's selling price, so nothing is claimed."""
    row = _row(own="none", prices=FIVE, reasons=("price",))
    uow = _uow(row, prices={PRODUCT: "699.00"})
    out = (await _view(uow))["comparables"]
    assert out["anchor_asin"] == "B0OWNKURTA" and out["own"] is None
    assert out["price_position"] is None and out["cannot_measure"] == ["price"]
    assert uow.listing_items.asked == 0 and uow.products.asked == 0


async def test_a_stored_set_keeps_the_size_it_was_made_for() -> None:
    """Another size got its ASIN after the refresh: the place stays that of the set's own size."""
    entries = (
        _entry("parent", "SKU-0"),
        _entry("child", "SKU-1", SIZE),
        _entry("child", "SKU-2", PRODUCT, asin="B0SECONDSZ"),
    )
    prices: dict[uuid.UUID, str | None] = {SIZE: "450.00", PRODUCT: "950.00"}
    out = await _view(_uow(_draft(), entries=entries, prices=prices))
    assert out["comparables"]["price_position"]["own"] == "below"
    gone = await _view(_uow(_draft(), entries=entries[2:], prices=prices))
    assert gone["comparables"]["price_position"] is None


async def test_no_item_has_no_place() -> None:
    out = (await _view(_uow(_draft(), entries=(), prices={PRODUCT: "699.00"})))["comparables"]
    assert out["price_position"] is None and "price" in out["cannot_measure"]


async def test_a_foreign_price_left_out_stays_named_beside_the_place() -> None:
    row = _draft(reasons=("price", "currency"))
    row.items.append(_item("B0KURTA099", "5.00", "USD"))
    out = (await _view(_uow(row, prices={PRODUCT: "450.00"})))["comparables"]
    assert out["price_position"]["own"] == "below"
    assert out["cannot_measure"] == ["currency"]


@pytest.mark.parametrize(
    "row",
    [_row(), _row(own=None), _draft(pricing="role_missing")],
    ids=["own", "own_unpriced", "role_missing"],
)
async def test_the_product_is_read_only_when_it_can_place(row: Any) -> None:
    uow = _uow(row, prices={PRODUCT: "699.00"})
    await _view(uow)
    assert uow.listing_items.asked == 0 and uow.products.asked == 0


# ---- the source and the time of each fact (T14) ----


def _without_source(answer: dict[str, Any]) -> list[str]:
    """The facts of an answer with no source or no time, by place. It walks the JSON a client
    gets, so a null counts as missing."""
    found = CompetitorsOut.model_validate(answer).model_dump(mode="json")["comparables"]
    missing: list[str] = []

    def check(name: str, source: Any) -> None:
        if not source or not source["source"] or not source["at"]:
            missing.append(name)

    for item in [*found["items"], *([found["own"]] if found["own"] else [])]:
        check(f"{item['asin']} facts", item["facts_source"])
        if item["price"] is not None:
            check(f"{item['asin']} price", item["price_source"])
    if found["price_position"] is not None:
        if found["price_position"]["own_price"] is None:
            missing.append("own_price")
        check("own_price", found["price_position"]["own_source"])
    return missing


OFFER = {
    "amount": "450.00",
    "currency": "INR",
    "source": "amazon_listing",
    "at": "2026-12-18T04:30:00+00:00",
}


async def test_every_fact_has_a_source_and_a_time() -> None:
    row = _row(own="450.00", prices=FIVE, own_price=OFFER)
    out = await _view(_uow(row))
    assert _without_source(out) == []
    offer = {"source": "amazon_listing", "at": datetime(2026, 12, 18, 4, 30, tzinfo=UTC)}
    assert out["comparables"]["own"]["price_source"] == offer
    place = out["comparables"]["price_position"]
    assert (place["own"], place["own_source"]) == ("below", offer)
    assert place["own_price"] == {"amount": "450.00", "currency": "INR"}

    draft = await _view(_uow(_draft(), prices={PRODUCT: "699.00"}))
    assert _without_source(draft) == []
    source = draft["comparables"]["price_position"]["own_source"]
    assert source == {"source": "kuinn", "at": datetime(2026, 12, 18, 8, 30, tzinfo=UTC)}


async def test_an_old_row_has_no_source_for_its_own_price_and_no_guess() -> None:
    out = await _view(_uow(_row()))
    assert _without_source(out) == ["B0OWNKURTA price", "own_price"]


@pytest.mark.parametrize(
    "kept", [{**OFFER, "amount": "451.00"}, {**OFFER, "at": "soon"}, {**OFFER, "source": " "}]
)
async def test_a_source_that_is_not_of_the_shown_price_is_not_used(kept: dict[str, str]) -> None:
    out = await _view(_uow(_row(own="450.00", own_price=kept)))
    assert out["comparables"]["own"]["price_source"] is None
    assert out["comparables"]["price_position"]["own_source"] is None


async def test_an_item_without_a_price_has_no_price_source() -> None:
    row = _row(prices=("799.00", None, "999.00"))
    items = (await _view(_uow(row)))["comparables"]["items"]
    assert [i["price_source"] for i in items] == [PRICE_READ, None, PRICE_READ]
    assert "facts_source" not in row.items[0]  # the stored item keeps the keys of 3.0.0


# ---- the range of the prices alone ----


async def test_the_range_needs_no_own_price() -> None:
    out = (await _view(_uow(_draft(), prices={PRODUCT: None})))["comparables"]
    assert out["price_position"] is None and "price" in out["cannot_measure"]
    assert out["price_range"] == {
        "min": {"amount": "499.00", "currency": "INR"},
        "median": {"amount": "649.00", "currency": "INR"},
        "max": {"amount": "899.00", "currency": "INR"},
    }


async def test_the_range_and_the_place_agree() -> None:
    out = (await _view(_uow(_row())))["comparables"]
    place = out["price_position"]
    assert out["price_range"] == {k: place[k] for k in ("min", "median", "max")}


@pytest.mark.parametrize(
    "row",
    [_row(prices=("799.00", None)), _row(prices=()), _row(pricing="role_missing")],
    ids=["one_price", "none", "role_missing"],
)
async def test_no_range(row: Any) -> None:
    assert (await _view(_uow(row)))["comparables"]["price_range"] is None


# ---- a product with no listing (T15) ----


def _research(
    row: Any = None,
    *,
    price: str | None = "699.00",
    category: str | None = "tshirts",
    job: Any = None,
    deleted: bool = False,
) -> Any:
    product = SimpleNamespace(
        id=PRODUCT,
        parent_product_id=None,
        variation_theme=None,
        category=category,
        selling_price=None if price is None else Decimal(price),
        provenance={"selling_price": {"source": "seller", "updated_at": SAVED}},
        updated_at=AT,
    )
    size = SimpleNamespace(id=SIZE, parent_product_id=PRODUCT)
    rows = {} if deleted else {PRODUCT: product, SIZE: size}

    async def get_by_id(id: uuid.UUID) -> Any:
        return rows.get(id)

    async def latest_for_product(product_id: uuid.UUID) -> Any:
        assert product_id == PRODUCT
        return row

    async def newest(_kind: Any, _entity: str, entity_id: uuid.UUID) -> Any:
        assert entity_id == PRODUCT
        return job

    async def product_type(marketplace: str, slug: str) -> str | None:
        return "SHIRT" if slug == "tshirts" else None

    return SimpleNamespace(
        products=SimpleNamespace(get_by_id=get_by_id),
        comparables=SimpleNamespace(latest_for_product=latest_for_product),
        job_runs=SimpleNamespace(newest_for_entity=newest),
        templates=SimpleNamespace(product_type=product_type),
    )


async def _research_view(uow: Any, product_id: uuid.UUID = PRODUCT) -> dict[str, Any]:
    out = await product_research_view(uow, product_id)
    ProductResearchOut.model_validate(out)
    return out


async def test_a_product_before_the_first_research() -> None:
    assert await _research_view(_research()) == {
        "product_id": PRODUCT,
        "comparables": None,
        "cannot_measure": [],
        "last_refresh": None,
    }


@pytest.mark.parametrize("category", [None, "other_clothing"])
async def test_a_product_with_no_amazon_type_says_so_before_a_press(category: str | None) -> None:
    out = await _research_view(_research(category=category))
    assert out["cannot_measure"] == ["product_type"]


async def test_a_deleted_product_is_404() -> None:
    with pytest.raises(NotFoundError):
        await product_research_view(_research(_draft(), deleted=True), PRODUCT)


async def test_a_products_research_and_every_source() -> None:
    row = _draft()
    out = await _research_view(_research(row))
    found = out["comparables"]
    assert found["price_position"]["own"] == "within"
    assert found["price_position"]["own_price"] == {"amount": "699.00", "currency": "INR"}
    assert found["price_range"]["median"] == {"amount": "649.00", "currency": "INR"}
    assert found["cannot_measure"] == ["reviews", "ratings"]
    assert _without_source({"listing_id": PRODUCT, "comparables": found}) == []
    assert row.cannot_measure == ["reviews", "ratings", "price"]  # the stored row is not changed


async def test_a_size_answers_with_its_styles_research() -> None:
    out = await _research_view(_research(_draft()), SIZE)
    assert out["product_id"] == PRODUCT and out["comparables"]["items"]


async def test_a_product_without_a_price_has_the_range_and_no_place() -> None:
    found = (await _research_view(_research(_draft(), price=None)))["comparables"]
    assert found["price_position"] is None and found["price_range"] is not None
    assert "price" in found["cannot_measure"]


async def test_nothing_found_is_empty_and_does_not_blame_the_product() -> None:
    row = _draft(prices=(), reasons=("reviews", "ratings", "price", "too_few_prices"))
    found = (await _research_view(_research(row)))["comparables"]
    assert found["items"] == [] and found["query"] == ["cotton kurta"]
    # the product has a price: `price` was only the job saying that it stored no own item
    assert found["cannot_measure"] == ["reviews", "ratings", "too_few_prices"]


@pytest.mark.parametrize("status", ["failed", "dead_letter", "cancelled"])
async def test_a_refresh_that_ended_badly_leaves_the_earlier_research(status: str) -> None:
    job = SimpleNamespace(id=uuid.uuid4(), status=status, result_json=None, finished_at=AT)
    out = await _research_view(_research(_draft(), job=job))
    assert out["last_refresh"]["status"] == status and out["comparables"] is not None
