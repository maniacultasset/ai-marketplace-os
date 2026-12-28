"""v2-1 T30 (AC11, AC12; B2): the builder's inputs. `registry.snapshot_index` maps raw marketplace
attributes to Kuinn paths (Amazon: `reverse_index` of the template; any other marketplace none),
and `health_inputs` loads one snapshot (tenant-scoped), resolves its category (a Kuinn row: the
listing's own; an imported row: the one category whose template files its product type, else
None), the template, the index and the price, then builds. A fake unit of work stands in for the
database."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.adapters.amazon.constants import (
    AUDIENCE,
    AUDIENCE_ATTRIBUTES,
    COMPLIANCE_ATTRIBUTES,
)
from app.adapters.amazon.mapping import reverse_index
from app.adapters.registry import snapshot_index
from app.services.listing_health.inputs import health_inputs
from tests.adapters.amazon_support import template

SNAPSHOT = uuid.UUID("00000000-0000-4000-8000-0000000000e1")
LISTING = uuid.UUID("00000000-0000-4000-8000-0000000000e2")
KURTA = "ethnic_wear_kurta_sets"


@dataclass
class _Row:
    id: uuid.UUID = SNAPSHOT
    listing_id: uuid.UUID | None = None
    marketplace: str = "amazon"
    product_type: str | None = "KURTA"
    content: Any = None
    attributes: Any = None
    offers: Any = None
    fetched_at: datetime = datetime(2026, 12, 7, tzinfo=UTC)


@dataclass
class _Current:
    template: Any


class _Snapshots:
    def __init__(self, row: _Row | None) -> None:
        self.row = row

    async def get(self, snapshot_id: uuid.UUID) -> _Row | None:
        return self.row if self.row is not None and self.row.id == snapshot_id else None


class _Listings:
    def __init__(self, category: str) -> None:
        self.category = category

    async def get(self, listing_id: uuid.UUID) -> Any:
        return type("L", (), {"id": listing_id, "category": self.category, "product_id": None})()


class _Templates:
    def __init__(self, by_type: dict[str, list[str]]) -> None:
        self.by_type = by_type
        self.asked: list[tuple[str, str]] = []

    async def categories_for_product_type(self, marketplace: str, product_type: str) -> list[str]:
        return self.by_type.get(product_type, [])

    async def current(self, marketplace: str, category: str) -> _Current | None:
        self.asked.append((marketplace, category))
        return _Current(template().template) if category == KURTA else None


class _Uow:
    def __init__(
        self,
        row: _Row | None,
        *,
        by_type: dict[str, list[str]] | None = None,
        listing_category: str = KURTA,
    ) -> None:
        self.listing_snapshots = _Snapshots(row)
        self.listings = _Listings(listing_category)
        self.templates = _Templates(by_type if by_type is not None else {"KURTA": [KURTA]})


def _row(**over: Any) -> _Row:
    base = _Row(
        content={"title": "Navy Kurta", "bullets": [], "backend_terms": "kurta"},
        attributes={"color": [{"value": "Navy"}], "made_up": [{"value": "x"}]},
        offers=[
            {
                "marketplaceId": "A21TJRUUN4KGV",
                "offerType": "B2C",
                "price": {"currencyCode": "INR", "amount": "499.00"},
            }
        ],
    )
    for key, value in over.items():
        setattr(base, key, value)
    return base


@pytest.mark.parametrize("gender", sorted(AUDIENCE))
async def test_a_live_amazon_item_reads_back_the_gender_kuinn_sent(gender: str) -> None:
    """Kuinn fills three attributes from the one gender fact. Only the department says it back in the
    seller's words: an age range ("Adult") read as the gender would be a wrong-detail issue on every
    live clothing listing."""
    sent = {name: [{"value": value}] for name, value in AUDIENCE[gender].items()}
    built = await health_inputs(_Uow(_row(listing_id=LISTING, attributes=sent)), SNAPSHOT)  # type: ignore[arg-type]
    assert built is not None
    assert str(built[0].attributes["gender"]).casefold() == gender


async def test_an_age_range_alone_is_no_gender() -> None:
    only = {"age_range_description": [{"value": "Adult"}], "target_gender": [{"value": "female"}]}
    built = await health_inputs(_Uow(_row(listing_id=LISTING, attributes=only)), SNAPSHOT)  # type: ignore[arg-type]
    assert built is not None
    assert "gender" not in built[0].attributes


def test_an_amazon_error_on_any_audience_attribute_still_names_the_gender() -> None:
    index = snapshot_index("amazon", None)
    assert {index[name] for name in AUDIENCE_ATTRIBUTES} == {("facts.gender",)}


def test_snapshot_index_by_marketplace() -> None:
    kurta = template().template
    for one in (kurta, None):
        index = reverse_index(one)
        # the packer, the HSN code and the second manufacturer name are never read back
        assert set(index) >= COMPLIANCE_ATTRIBUTES
        read = {name: paths for name, paths in index.items() if name not in COMPLIANCE_ATTRIBUTES}
        assert snapshot_index("amazon", one) == read
    assert snapshot_index("flipkart", kurta) == {}


async def test_unique_product_type_gives_its_category_and_the_template_maps() -> None:
    uow = _Uow(_row())
    got = await health_inputs(uow, SNAPSHOT)  # type: ignore[arg-type]
    assert got is not None
    listing, ref = got
    assert ref.source == "imported" and ref.category == KURTA
    assert listing.attributes.get("color") == "Navy"  # a template field (`attributes.color`)
    assert "made_up" not in listing.attributes
    assert listing.price == Decimal("499.00")
    assert uow.templates.asked == [("amazon", KURTA)]


async def test_ambiguous_product_type_gives_no_category() -> None:
    uow = _Uow(_row(product_type="PANTS"), by_type={"PANTS": ["jeans", "trousers"]})
    got = await health_inputs(uow, SNAPSHOT)  # type: ignore[arg-type]
    assert got is not None
    _, ref = got
    assert ref.category is None
    assert uow.templates.asked == []  # no template without a category


async def test_unknown_product_type_gives_no_category() -> None:
    for product_type in ("UNKNOWN_TYPE", None):
        uow = _Uow(_row(product_type=product_type))
        got = await health_inputs(uow, SNAPSHOT)  # type: ignore[arg-type]
        assert got is not None and got[1].category is None


async def test_kuinn_row_uses_the_listings_category_even_when_ambiguous() -> None:
    uow = _Uow(
        _row(listing_id=LISTING, product_type="PANTS"),
        by_type={"PANTS": ["jeans", "trousers"]},
        listing_category=KURTA,
    )
    got = await health_inputs(uow, SNAPSHOT)  # type: ignore[arg-type]
    assert got is not None
    listing, ref = got
    assert ref.source == "live_snapshot" and ref.listing_id == LISTING
    assert ref.category == KURTA and listing.attributes.get("color") == "Navy"


async def test_another_tenants_snapshot_is_none() -> None:
    """The repository is tenant-scoped: another tenant's id reads as no row."""
    uow = _Uow(None)
    assert await health_inputs(uow, SNAPSHOT) is None  # type: ignore[arg-type]
