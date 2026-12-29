"""v2-6 W3CA-26 (PLAN AC7; CODE-PLAN T22, T24, CD2): the competitor refresh's reads and the row
it builds, on a scripted reader (no database, no network), plus the reader view itself.

The full job through the real wrapper, the database and the fake marketplace is
`tests/integration/test_competitor_refresh.py`."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from app.adapters.base import (
    AuthExpired,
    CatalogItemNotFound,
    MarketplaceUnavailable,
    RateLimited,
    marketplace_failure,
)
from app.adapters.capabilities import CapabilityMatrix
from app.adapters.market import CatalogItemRead, MarketAmount, MarketRead, PriceRead
from app.api.v1.schemas.competitors import ComparableSetOut
from app.services.market_data.own_price import OwnPrice
from app.services.market_data.title_facts import TitleFacts
from app.workers import market_data as job
from app.workers.market_readers import (
    AccountInactive,
    AnchorMissing,
    MarketReaderView,
    ReadFailed,
)
from app.workers.registry import JobContext
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind, Marketplace
from mkos_schemas.marketplace_config import CapabilityRow

ANCHOR = "B0ANCHOR01"
NODE = "1968255031"
INR = "INR"
OFFER_AT = datetime(2026, 12, 18, 4, 30, tzinfo=UTC)


def matrix() -> CapabilityMatrix:
    rows = {
        c: CapabilityRow(capability=c, access="yes", status="api_validated")
        for c in ("catalog_search", "read_offer")
    }
    return CapabilityMatrix(Marketplace.AMAZON, rows)


def item(asin: str, rank: int | None = 1, *, ptype: str = "SHIRT", **over: Any) -> CatalogItemRead:
    values: dict[str, Any] = {
        "asin": asin,
        "title": f"Shirt {asin}",
        "brand": "Other",
        "product_type": ptype,
        "browse_node": NODE,
        "sales_rank": rank,
        **over,
    }
    return CatalogItemRead(**values)


def asins(n: int, prefix: str = "B0COMP") -> list[str]:
    return [f"{prefix}{i:04d}" for i in range(n)]


def priced(*codes: str, amount: str = "499.00") -> dict[str, PriceRead]:
    return {a: PriceRead(a, MarketAmount(amount, INR)) for a in codes}


class Reader:
    """A scripted `MarketReaderView`, recording each read in order."""

    def __init__(
        self,
        *,
        anchor: Any = None,
        searches: list[Any] | None = None,
        pricing: Any = None,
    ) -> None:
        self.anchor = anchor if anchor is not None else MarketRead(item(ANCHOR, 5))
        self.searches = list(
            searches or [MarketRead(tuple(item(a, i + 1) for i, a in enumerate(asins(12))))]
        )
        self.pricing = pricing
        self.calls: list[tuple[str, Any]] = []

    async def read_catalog_item(self, asin: str, *, capabilities: Any) -> Any:
        self.calls.append(("catalog_item", asin))
        if isinstance(self.anchor, BaseException):
            raise self.anchor
        return self.anchor

    async def search_comparables(
        self,
        keywords: Sequence[str],
        *,
        capabilities: Any,
        classification_id: str | None = None,
        rank_node: str | None = None,
    ) -> Any:
        self.calls.append(("search", classification_id))
        found = self.searches.pop(0) if len(self.searches) > 1 else self.searches[0]
        if isinstance(found, BaseException):
            raise found
        return found

    async def read_competitive_pricing(self, codes: Sequence[str], *, capabilities: Any) -> Any:
        self.calls.append(("pricing", tuple(codes)))
        script = self.pricing
        if callable(script):
            return await script(codes)
        if isinstance(script, BaseException):
            raise script
        if script is not None:
            return script
        return MarketRead(priced(*codes))

    async def aclose(self) -> None:
        self.calls.append(("close", None))


def plan(**over: Any) -> job.Plan:
    values: dict[str, Any] = {
        "listing_id": uuid.uuid4(),
        "account_id": uuid.uuid4(),
        "anchor_sku": "SKU-1",
        "anchor_asin": ANCHOR,
        "own_asins": (ANCHOR,),
        "own_brand": "Acme",
        "own_price": OwnPrice(MarketAmount("450.00", INR), "amazon_listing", OFFER_AT),
        "currency": INR,
        "title": "Linen shirt for men",
        "search_terms": ("linen", "shirt"),
        "clusters": (),
        "template_type": None,
        "capabilities": matrix(),
        **over,
    }
    return job.Plan(**values)


def ctx() -> JobContext:
    return JobContext(uuid.uuid4(), uuid.uuid4(), JobKind.BULK_IMPORT, "req", {})


async def gather(reader: Reader, p: job.Plan | None = None, budget_s: float = 300.0) -> Any:
    return await job._read(reader, p or plan(), time.monotonic() + budget_s)  # type: ignore[arg-type]


def as_out(row: Any) -> ComparableSetOut:
    """The stored row read back through the frozen API model (position recomputed)."""
    return ComparableSetOut.model_validate(
        {
            "id": uuid.uuid4(),
            "fetched_at": row.fetched_at,
            "anchor_asin": row.anchor_asin,
            "query": row.query,
            "own": row.own,
            "items": row.items,
            "pricing": row.pricing,
            "partial": row.partial,
            "cannot_measure": row.cannot_measure,
        }
    )


# ---- the reads ----


async def test_full_refresh_reads_in_order_and_stores_10_items_ok() -> None:
    reader = Reader()
    found = await gather(reader)
    kinds = [k for k, _ in reader.calls]
    assert kinds == ["catalog_item", "search", "pricing"]
    assert reader.calls[1] == ("search", NODE)  # the anchor's node narrows the first search
    priced_codes = reader.calls[2][1]
    assert priced_codes[0] == ANCHOR and len(priced_codes) == 11  # own + 10, one call
    row = job._row(ctx(), plan(), found)
    assert len(row.items) == 10 and row.pricing == "ok" and row.partial is False
    assert [i["asin"] for i in row.items] == asins(10)  # best sales rank first
    assert row.own is not None and row.own["asin"] == ANCHOR
    assert row.own["price"] == {"amount": "450.00", "currency": "INR"}  # the seller's own price
    assert row.cannot_measure == ["reviews", "ratings"]
    out = as_out(row)
    assert out.items[0].price is not None and out.items[0].price.amount == "499.00"


async def test_fewer_than_10_after_the_node_search_runs_one_search_without_it() -> None:
    few = MarketRead(tuple(item(a) for a in asins(4)))
    more = MarketRead(tuple(item(a) for a in asins(12, "B0MORE")))
    reader = Reader(searches=[few, more, more])
    found = await gather(reader)
    searches = [c for c in reader.calls if c[0] == "search"]
    assert searches == [("search", NODE), ("search", None)]  # at most 2 searches
    assert len(found.items) == 10


OWN_FACTS = TitleFacts(gender="men", fit="oversized", fabric="cotton")


async def test_the_products_facts_choose_what_is_stored_and_priced() -> None:
    """V2 week 2 T12: the most similar first, no other gender, one of each product's sizes."""
    found_items = (
        item("B0WOMEN001", 1, title="Women's Oversized Cotton Shirt"),
        item("B0PLAIN001", 2, title="Men's Shirt"),
        item("B0SIZE0001", 30, title="Men's Oversized Cotton Shirt (M)"),
        item("B0SIZE0002", 31, title="Men's Oversized Cotton Shirt (L)"),
    )
    reader = Reader(
        anchor=MarketRead(item(ANCHOR, browse_node=None)), searches=[MarketRead(found_items)]
    )
    p = plan(own_facts=OWN_FACTS)
    row = job._row(ctx(), p, await gather(reader, p))
    assert [i["asin"] for i in row.items] == ["B0SIZE0001", "B0PLAIN001"]
    # the other size is asked for in the same call, in case the first has no price
    assert reader.calls[-1] == ("pricing", (ANCHOR, "B0SIZE0001", "B0PLAIN001", "B0SIZE0002"))
    as_out(row)


async def test_the_attributes_choose_what_is_stored_and_are_stored_with_it() -> None:
    """V2 week 2 T20, T27: no title says a fact. What the seller has not said is no fact of the
    seller's: the stored attributes stay with the found item."""

    def shirt(asin: str, rank: int, **says: str) -> CatalogItemRead:
        return item(asin, rank, attributes=tuple(says.items()))

    found = (
        shirt("B0WOMEN001", 1, gender="women", fabric="Cotton", fit="Oversized"),
        shirt("B0SLIM0001", 2, gender="men", fabric="Polyester", fit="Slim", image_count="9"),
        shirt("B0OURS0001", 90, gender="men", fabric="100% Cotton", fit="Oversized"),
    )
    p = plan(own_facts=TitleFacts(gender="men", fit="oversized", fabric="cotton"))
    reader = Reader(searches=[MarketRead(found)])
    row = job._row(ctx(), p, await gather(reader, p))
    assert [i["asin"] for i in row.items] == ["B0OURS0001", "B0SLIM0001"]
    assert row.items[1]["attributes"][-1] == {"name": "image_count", "value": "9"}
    assert row.own is not None and row.own["attributes"] == []
    as_out(row)


async def test_a_family_of_the_marketplace_is_one_row_and_its_parent_is_not_stored() -> None:
    page = (
        item("B0BLACK001", 1, title="Men's Shirt Black", parent_asin="B0PARENT01"),
        item("B0NAVY0001", 2, title="Navy Shirt for Men", parent_asin="B0PARENT01"),
        item("B0PLAIN001", 3, title="Men's Linen Shirt"),
    )
    reader = Reader(
        anchor=MarketRead(item(ANCHOR, browse_node=None, parent_asin="B0OWNPAR01")),
        searches=[MarketRead(page)],
    )
    p = plan(own_facts=TitleFacts(gender="men"))
    row = job._row(ctx(), p, await gather(reader, p))
    assert [i["asin"] for i in row.items] == ["B0BLACK001", "B0PLAIN001"]
    assert reader.calls[-1] == ("pricing", (ANCHOR, "B0BLACK001", "B0PLAIN001", "B0NAVY0001"))
    as_out(row)
    stored = repr((row.own, row.items, row.query, row.cannot_measure))
    assert "B0PARENT01" not in stored and "B0OWNPAR01" not in stored and "parent" not in stored


def sized(asin: str, name: str, size: str, rank: int | None) -> CatalogItemRead:
    return item(asin, rank, title=f"Women's {name} Kurta ({size})")


def only(prices: dict[str, str], currency: str = INR) -> Any:
    """The pricing script: these ASINs have a price, every other one has none."""

    async def script(codes: Sequence[str]) -> Any:
        return MarketRead(
            {
                a: (
                    PriceRead(a, MarketAmount(prices[a], currency))
                    if a in prices
                    else PriceRead(a, None, ("price",))
                )
                for a in codes
            }
        )

    return script


async def _facts_row(found_items: Sequence[CatalogItemRead], pricing: Any) -> tuple[Any, Reader]:
    reader = Reader(
        anchor=MarketRead(item(ANCHOR, browse_node=None)),
        searches=[MarketRead(tuple(found_items))],
        pricing=pricing,
    )
    p = plan(own_facts=TitleFacts(gender="women"))
    row = job._row(ctx(), p, await gather(reader, p))
    as_out(row)
    return row, reader


async def test_a_product_keeps_the_price_any_of_its_sizes_has() -> None:
    """The best placed size has no price: the next size that has one stands for the product, in
    its place, with its own ASIN and price. No size becomes a row of its own."""
    names = ("Blue", "Red", "Green")
    page = [
        sized(f"B0KURTA{k}0{s}", name, size, 10 * k + s + 1)
        for k, name in enumerate(names)
        for s, size in enumerate(("S", "M", "L", "XL"))
    ]
    prices = {
        "B0KURTA002": "799", "B0KURTA003": "899",
        "B0KURTA101": "999", "B0KURTA203": "1299",
    }  # fmt: skip
    row, reader = await _facts_row(page, only(prices))
    assert [(i["asin"], i["price"]["amount"]) for i in row.items] == [
        ("B0KURTA002", "799"),
        ("B0KURTA101", "999"),
        ("B0KURTA203", "1299"),
    ]
    assert row.items[0]["title"] == "Women's Blue Kurta (L)"
    assert "too_few_prices" not in row.cannot_measure
    assert [k for k, _ in reader.calls] == ["catalog_item", "search", "pricing"]


async def test_an_entry_without_a_price_gives_way_to_a_size_that_has_one() -> None:
    page = [
        item("B0PARENT01", 7, title="Women's Blue Kurta"),
        sized("B0SIZE0001", "Blue", "M", 7),
        sized("B0SIZE0002", "Red", "M", 8),
    ]
    row, _ = await _facts_row(page, only({"B0SIZE0001": "799"}))
    assert [i["asin"] for i in row.items] == ["B0SIZE0001", "B0SIZE0002"]
    assert "price" not in row.items[1]  # no size of it has a price: it stays, unpriced


async def test_a_priced_product_is_never_swapped_for_another_size() -> None:
    page = [sized("B0SIZE0001", "Blue", "M", 1), sized("B0SIZE0002", "Blue", "L", 2)]
    row, _ = await _facts_row(page, only({"B0SIZE0001": "799", "B0SIZE0002": "99"}))
    assert [i["asin"] for i in row.items] == ["B0SIZE0001"]


async def test_a_size_priced_in_another_currency_does_not_stand_for_the_product() -> None:
    page = [sized("B0SIZE0001", "Blue", "M", 1), sized("B0SIZE0002", "Blue", "L", 2)]
    row, _ = await _facts_row(page, only({"B0SIZE0002": "9"}, "USD"))
    assert [i["asin"] for i in row.items] == ["B0SIZE0001"] and "price" not in row.items[0]
    assert "currency" not in row.cannot_measure


async def test_spare_sizes_fill_only_the_free_places_of_the_one_price_read() -> None:
    """The own ASIN and 10 products leave 9 places: one more size of each of the first nine,
    never a third size of one product before a second size of the next."""
    page = [
        sized(f"B0KURTA{k}0{s}", f"No {k}", size, 10 * k + s + 1)
        for k in range(10)
        for s, size in enumerate(("S", "M", "L"))
    ]
    row, reader = await _facts_row(page, None)
    codes = [c[1] for c in reader.calls if c[0] == "pricing"]
    kept = tuple(f"B0KURTA{k}00" for k in range(10))
    assert codes == [(ANCHOR, *kept, *(f"B0KURTA{k}01" for k in range(9)))]
    assert len(codes[0]) == job.PRICE_BATCH
    assert [i["asin"] for i in row.items] == list(kept)


async def test_too_few_products_after_the_facts_run_the_second_search() -> None:
    """A full page of the other gender leaves too few for a price range: the search without the
    node is run, once, and only when there was a node."""
    page = tuple(item(a, i + 1, title=f"Women Shirt {a}") for i, a in enumerate(asins(11)))
    man = item("B0MAN00001", 50, title="Men Shirt")
    more = MarketRead(tuple(item(a, title=f"Men Shirt {a}") for a in asins(3, "B0MORE")))
    reader = Reader(searches=[MarketRead((*page, man)), more, more])
    found = await gather(reader, plan(own_facts=OWN_FACTS))
    searches = [c for c in reader.calls if c[0] == "search"]
    assert searches == [("search", NODE), ("search", None)]
    assert [i.asin for i in found.items] == [*asins(3, "B0MORE"), "B0MAN00001"]
    # still too few after the second search: never a third
    reader = Reader(searches=[MarketRead((*page, man))] * 3)
    found = await gather(reader, plan(own_facts=OWN_FACTS))
    assert [k for k, _ in reader.calls] == ["catalog_item", "search", "search", "pricing"]
    # no node: one search
    reader = Reader(
        anchor=MarketRead(item(ANCHOR, browse_node=None)), searches=[MarketRead((*page, man))]
    )
    await gather(reader, plan(own_facts=OWN_FACTS))
    assert [k for k, _ in reader.calls] == ["catalog_item", "search", "pricing"]


async def test_the_products_facts_add_no_search() -> None:
    """A page with 10 comparable products is enough, also when the facts keep fewer of them: the
    second search stands for a page that found too little, not for one that found others."""
    page = tuple(
        item(a, i + 1, title=f"{'Women' if i % 2 else 'Men'} Shirt {a}")
        for i, a in enumerate(asins(12))
    )
    reader = Reader(searches=[MarketRead(page)])
    found = await gather(reader, plan(own_facts=OWN_FACTS))
    assert [k for k, _ in reader.calls] == ["catalog_item", "search", "pricing"]
    assert [i.asin for i in found.items] == asins(12)[::2]


async def test_no_node_means_one_search_only() -> None:
    reader = Reader(
        anchor=MarketRead(item(ANCHOR, browse_node=None)),
        searches=[MarketRead(tuple(item(a) for a in asins(3)))],
    )
    await gather(reader)
    assert [c for c in reader.calls if c[0] == "search"] == [("search", None)]


async def test_draft_without_asin_reads_no_catalog_item_and_uses_the_template_type() -> None:
    reader = Reader()
    p = plan(anchor_asin=None, own_asins=(), template_type="SHIRT")
    found = await gather(reader, p)
    assert [k for k, _ in reader.calls] == ["search", "pricing"]
    assert reader.calls[0] == ("search", None)
    assert ANCHOR not in reader.calls[1][1] and len(reader.calls[1][1]) == 10
    row = job._row(ctx(), p, found)
    assert row.own is None and row.anchor_asin is None and len(row.items) == 10
    assert row.query == ["linen", "shirt"]
    # no stored own item, so no reader can place an own price: `price`, never a silent position
    assert row.cannot_measure == ["reviews", "ratings", "price"]
    assert as_out(row).own is None


async def test_no_target_type_searches_nothing() -> None:
    reader = Reader()
    p = plan(anchor_asin=None, own_asins=(), template_type=None)
    found = await gather(reader, p)
    assert [k for k, _ in reader.calls] == []
    row = job._row(ctx(), p, found)
    assert row.items == [] and "product_type" in row.cannot_measure
    assert "too_few_prices" in row.cannot_measure


async def test_only_same_type_other_brand_items_are_kept() -> None:
    mixed = (
        item("B0COMP0001"),
        item("B0COMP0002", ptype="KURTA"),
        item("B0COMP0003", brand=" acme "),
        item(ANCHOR),
        item("B0COMP0004", title=None),
    )
    reader = Reader(searches=[MarketRead(mixed)])
    found = await gather(reader)
    assert [i.asin for i in found.items] == ["B0COMP0001"]


async def test_pricing_role_missing_stores_no_position() -> None:
    reader = Reader(pricing=MarketRead(reason="pricing_role_missing"))
    found = await gather(reader)
    row = job._row(ctx(), plan(), found)
    assert row.pricing == "role_missing" and row.partial is False
    assert "pricing_role_missing" in row.cannot_measure
    assert "too_few_prices" not in row.cannot_measure  # no position is attempted
    assert all("price" not in i for i in row.items)
    assert as_out(row).price_position is None


async def test_pricing_access_pending_is_partial_pricing_with_its_reason() -> None:
    reader = Reader(pricing=MarketRead(reason="marketplace_access_pending"))
    row = job._row(ctx(), plan(), await gather(reader))
    assert row.pricing == "partial" and row.partial is False
    assert "marketplace_access_pending" in row.cannot_measure


async def test_failed_price_read_ends_partial() -> None:
    reader = Reader(pricing=ReadFailed("RateLimited"))
    row = job._row(ctx(), plan(), await gather(reader))
    assert row.pricing == "partial" and row.partial is True
    assert len(row.items) == 10 and all("price" not in i for i in row.items)
    assert "too_few_prices" in row.cannot_measure


async def test_prices_are_read_in_batches_of_at_most_price_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(job, "PRICE_BATCH", 4)
    reader = Reader()
    found = await gather(reader)
    calls = [c[1] for c in reader.calls if c[0] == "pricing"]
    assert [len(c) for c in calls] == [4, 4, 3]
    assert sum(calls, ()) == (ANCHOR, *asins(10))  # every ASIN once
    assert len(found.prices) == 11


def test_price_batch_is_amazons_cap() -> None:
    from app.adapters.amazon import constants as c

    assert job.PRICE_BATCH == c.COMPETITIVE_PRICE_MAX_ASINS == 20


async def test_a_gone_anchor_stores_product_type_and_reads_nothing_more() -> None:
    reader = Reader(anchor=AnchorMissing("CatalogItemNotFound"))
    found = await gather(reader)
    assert found is None and [k for k, _ in reader.calls] == ["catalog_item"]
    row = job._row(ctx(), plan(), found)
    assert row.items == [] and row.own is None and row.anchor_asin == ANCHOR
    assert row.cannot_measure == ["reviews", "ratings", "product_type"]
    as_out(row)


async def test_a_failed_catalog_read_raises_for_the_retry() -> None:
    reader = Reader(anchor=ReadFailed("MarketplaceUnavailable"))
    with pytest.raises(ReadFailed):
        await gather(reader)


async def test_a_failed_search_raises_for_the_retry() -> None:
    reader = Reader(searches=[ReadFailed("MarketplaceUnavailable")])
    with pytest.raises(ReadFailed):
        await gather(reader)


async def test_gate_reasons_are_listed_and_nothing_is_called() -> None:
    reader = Reader(
        anchor=MarketRead(reason="marketplace_unsupported"),
        searches=[MarketRead(reason="marketplace_unsupported")],
        pricing=MarketRead(reason="marketplace_unsupported"),
    )
    p = plan(template_type="SHIRT")
    row = job._row(ctx(), p, await gather(reader, p))
    assert "marketplace_unsupported" in row.cannot_measure
    assert row.items == [] and row.own is None


async def test_catalog_role_refusal_is_stored_as_access_pending() -> None:
    """W3 post-review fix 3: a seller without the catalog role gets a 403 on both catalog reads,
    which the adapter answers as `marketplace_access_pending`: the set is stored with that reason
    (no item, no anchor), never raised for a retry."""
    reader = Reader(
        anchor=MarketRead(reason="marketplace_access_pending"),
        searches=[MarketRead(reason="marketplace_access_pending")],
    )
    p = plan(template_type="SHIRT")
    row = job._row(ctx(), p, await gather(reader, p))
    assert [k for k, _ in reader.calls] == ["catalog_item", "search"]  # nothing to price
    assert row.cannot_measure.count("marketplace_access_pending") == 1
    assert row.items == [] and row.own is None and row.partial is False


async def test_a_hanging_price_read_ends_partial_inside_the_budget() -> None:
    """Guard-must-fail: without the deadline this test hangs until pytest's timeout."""

    async def hang(codes: Sequence[str]) -> Any:
        await asyncio.sleep(3600)

    reader = Reader(pricing=hang)
    started = time.monotonic()
    found = await gather(reader, budget_s=0.2)
    assert time.monotonic() - started < 1.2
    row = job._row(ctx(), plan(), found)
    assert row.partial is True and row.pricing == "partial" and len(row.items) == 10


async def test_a_read_past_the_budget_is_never_started() -> None:
    reader = Reader()
    found = await gather(reader, budget_s=-1.0)
    assert reader.calls == [] and found.partial is True


async def test_amounts_are_stored_exactly_as_given() -> None:
    odd = {a: PriceRead(a, MarketAmount("1299.500000", INR)) for a in [ANCHOR, *asins(10)]}
    reader = Reader(pricing=MarketRead(odd))
    row = job._row(ctx(), plan(), await gather(reader))
    assert {i["price"]["amount"] for i in row.items} == {"1299.500000"}


async def test_a_foreign_currency_price_is_kept_and_named() -> None:
    usd = {a: PriceRead(a, MarketAmount("9.99", "USD"), ("currency",)) for a in asins(10)}
    reader = Reader(pricing=MarketRead(usd))
    row = job._row(ctx(), plan(), await gather(reader))
    assert row.items[0]["price"] == {"amount": "9.99", "currency": "USD"}
    assert "currency" in row.items[0]["cannot_measure"]
    assert {"currency", "too_few_prices"} <= set(row.cannot_measure)


async def test_row_holds_no_seller_or_offer_id() -> None:
    reader = Reader()
    row = job._row(ctx(), plan(), await gather(reader))
    text = repr((row.own, row.items, row.query))
    assert "seller" not in text.lower() and "offer" not in text.lower()


def test_result_holds_ids_and_counts_only() -> None:
    from app.db.models.market import Comparable

    row = Comparable(
        id=uuid.uuid4(),
        items=[{"asin": "B0COMP0001"}],
        pricing="ok",
        partial=False,
        fetched_at=datetime.now(UTC),
    )
    assert set(job._result(row)) == {"op", "comparables_id", "items", "pricing", "partial"}


# ---- the reader view (CODE-PLAN T22) ----


def test_view_exposes_only_the_market_reads() -> None:
    public = {n for n in dir(MarketReaderView) if not n.startswith("_")}
    assert public == {
        "read_catalog_item",
        "search_comparables",
        "read_competitive_pricing",
        "aclose",
    }
    assert "__getattr__" not in vars(MarketReaderView)
    assert MarketReaderView.__slots__ == ("__adapter",)


def _fail(cls: type[Exception]) -> Exception:
    return cls(marketplace_failure("amazon", ErrorCode.MARKETPLACE_UNAVAILABLE, "x"))


@pytest.mark.parametrize(
    ("raised", "signal"),
    [
        (_fail(AuthExpired), AccountInactive),
        (_fail(CatalogItemNotFound), AnchorMissing),
        (_fail(MarketplaceUnavailable), ReadFailed),
        (_fail(RateLimited), ReadFailed),
    ],
)
async def test_view_maps_adapter_errors_to_signals(raised: Exception, signal: type) -> None:
    class Adapter:
        async def read_catalog_item(self, *_a: Any, **_k: Any) -> Any:
            raise raised

        async def search_comparables(self, *_a: Any, **_k: Any) -> Any:
            raise raised

        async def read_competitive_pricing(self, *_a: Any, **_k: Any) -> Any:
            raise raised

    view = MarketReaderView(Adapter())  # type: ignore[arg-type]
    with pytest.raises(signal):
        await view.read_catalog_item(ANCHOR, capabilities=matrix())
    with pytest.raises(signal):
        await view.search_comparables(["linen"], capabilities=matrix())
    with pytest.raises(signal):
        await view.read_competitive_pricing([ANCHOR], capabilities=matrix())


def test_a_stored_item_holds_only_the_keys_an_older_image_reads() -> None:
    """The answer models refuse an unknown key inside `items` and `own`, so a source (3.1.0) is
    added when the answer is made and never stored there: after a way back every row still reads."""
    known = {
        "asin", "title", "brand", "product_type", "sales_rank", "browse_node", "price",
        "attributes", "cannot_measure",
    }  # fmt: skip
    price = PriceRead("B0ITEM0001", MarketAmount("499.00", INR))
    facts = (("fabric", "100% Cotton"), ("image_count", "6"))
    stored = job._item(item("B0ITEM0001", attributes=facts), price)
    # what a found item says of itself (T20) is a name and a value, and nothing beside them
    assert stored["attributes"] == [{"name": n, "value": v} for n, v in facts]
    own = job._item(item(ANCHOR), None, own=MarketAmount("450.00", INR), is_own=True)
    assert stored["price"] and own["price"]
    assert set(stored) <= known and set(own) <= known


# ---- where the own price came from (T14) ----

KEYS_3_0_0 = {
    "asin", "title", "brand", "product_type", "sales_rank", "browse_node", "price", "attributes",
    "cannot_measure",
}  # fmt: skip


@pytest.mark.parametrize("source", ["amazon_listing", "kuinn"])
async def test_the_row_keeps_where_the_own_price_came_from(source: str) -> None:
    p = plan(own_price=OwnPrice(MarketAmount("450.00", INR), source, OFFER_AT))
    row = job._row(ctx(), p, await gather(Reader(), p))
    assert row.own_price == {
        "amount": "450.00",
        "currency": INR,
        "source": source,
        "at": "2026-12-18T04:30:00+00:00",
    }
    # beside the items, never inside: an older image refuses an unknown key there
    assert row.own is not None and set(row.own) <= KEYS_3_0_0
    assert all(set(i) <= KEYS_3_0_0 for i in row.items)


async def test_the_own_price_is_kept_with_no_own_item_and_with_none_it_is_null() -> None:
    draft = plan(anchor_asin=None, own_asins=(), template_type="SHIRT")
    row = job._row(ctx(), draft, await gather(Reader(), draft))
    assert row.own is None and (row.own_price or {})["source"] == "amazon_listing"
    gone = job._row(ctx(), plan(), None)  # the anchor is gone
    assert (gone.own_price or {})["amount"] == "450.00"
    bare = plan(own_price=None)
    assert job._row(ctx(), bare, await gather(Reader(), bare)).own_price is None


# ---- a product with no listing (T15) ----


async def test_a_product_reads_one_search_and_one_price_call_and_stores_its_own_row() -> None:
    product = uuid.uuid4()
    p = plan(
        listing_id=None,
        product_id=product,
        anchor_asin=None,
        own_asins=(),
        search_terms=(),
        fact_terms=("men oversized cotton t-shirts", "men black t-shirts"),
        template_type="SHIRT",
        own_price=OwnPrice(MarketAmount("699.00", INR), "kuinn", OFFER_AT),
    )
    few = MarketRead(tuple(item(a, i + 1) for i, a in enumerate(asins(3))))
    reader = Reader(searches=[few])
    row = job._row(ctx(), p, await gather(reader, p))
    assert reader.calls == [("search", None), ("pricing", tuple(asins(3)))]
    assert row.product_id == product and row.listing_id is None
    assert row.own is None and row.anchor_asin is None and row.anchor_sku == "SKU-1"
    assert row.query == ["men oversized cotton t-shirts", "men black t-shirts"]
    assert (row.own_price or {})["source"] == "kuinn"
    as_out(row)


async def test_nothing_found_costs_one_call_and_stores_an_empty_set() -> None:
    p = plan(
        listing_id=None, product_id=uuid.uuid4(), anchor_asin=None, own_asins=(), template_type="X"
    )
    reader = Reader(searches=[MarketRead(())])
    row = job._row(ctx(), p, await gather(reader, p))
    assert [k for k, _ in reader.calls] == ["search"]
    assert row.items == [] and "product_type" not in row.cannot_measure and row.query
