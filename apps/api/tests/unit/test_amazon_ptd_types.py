"""DW2 T2: the PTD constants and the internal `ProductTypeSchema` / `AdapterListing` types."""

from __future__ import annotations

import dataclasses
import re
import uuid

import pytest
from app.adapters.amazon import constants as c
from app.adapters.base import AdapterListing, ProductTypeSchema
from app.adapters.rates import Rate
from tests.adapters.contract import sample_listing


def _schema(**over: object) -> ProductTypeSchema:
    fields: dict[str, object] = {
        "definition_id": uuid.uuid4(),
        "product_type": "KURTA",
        "product_type_version": "U1",
        "requirements": "LISTING_PRODUCT_ONLY",
        "enforced": True,
        "digest": b"\x01" * 32,
    }
    fields.update(over)
    return ProductTypeSchema(**fields)  # type: ignore[arg-type]


def test_schema_ref_valid() -> None:
    ref = _schema()
    assert ref.validator is None
    assert {f.name for f in dataclasses.fields(ref)} == {
        "definition_id",
        "product_type",
        "product_type_version",
        "requirements",
        "enforced",
        "digest",
        "validator",
    }


@pytest.mark.parametrize(
    "over",
    [
        {"digest": b"\x01" * 31},
        {"digest": b"\x01" * 33},
        {"digest": "x" * 32},
        {"product_type": ""},
        {"product_type": "  "},
        {"product_type_version": ""},
    ],
)
def test_schema_ref_refused(over: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        _schema(**over)


def test_adapter_listing_default_has_no_schema() -> None:
    listing_id = uuid.uuid4()
    body = sample_listing()
    plain = AdapterListing(listing_id, "SKU-1", "key-1", body)
    assert plain.product_type_schema is None
    assert plain == AdapterListing(listing_id, "SKU-1", "key-1", body, product_type_schema=None)
    names = [f.name for f in dataclasses.fields(AdapterListing)]
    # SI2 appends its keyword-defaulted fields after the DW2 schema, SI9 its `live` flag, SI11
    # its `repairs`, 18 Nov its `current_template`, the updates what one leaves out (`held`)
    assert names[-8:] == [
        "product_type_schema",
        "unit_facts",
        "parent_type_schema",
        "allow_http_images",
        "live",
        "repairs",
        "current_template",
        "held",
    ]


def test_ptd_constants() -> None:
    assert c.PTD_PATH == "/definitions/2020-09-01/productTypes"
    assert c.PTD_REQUIREMENTS == c.REQUIREMENTS_SELLABLE == "LISTING"  # SI2 D3
    assert c.PTD_PARENT_REQUIREMENTS == c.REQUIREMENTS_PARENT == "LISTING_PRODUCT_ONLY"
    assert c.PTD_LOCALE == "en_IN"
    assert set(c.PTD_RATES) == set(c.PTD_OPERATIONS) == {"ptd_get"}
    # item-call operations and rates: the three item calls, plus SI11's dry-run bucket
    assert c.OPERATIONS == (
        "put",
        "patch",
        "get",
        "put_preview",
        "catalog_search",  # SI13
        "restrictions_get",  # SI13
        "listings_search",  # v2-1 T3: searchListingsItems by SKU
        "report_create",  # v2-1 T3: createReport (merchant listings)
        "report_get",  # v2-1 T3: getReport
        "report_document_get",  # v2-1 T3: getReportDocument
        "catalog_keyword_search",  # v2-1 T3: searchCatalogItems by keywords
        "catalog_item_get",  # v2-6 W3CA-16: getCatalogItem (GET)
        "pricing_competitive_get",  # v2-6 W3CA-16: getCompetitivePricing (GET)
        "pricing_item_offers_get",  # V2 week 2 T01: getItemOffers (GET)
    )
    assert dict(c.RATES) == {
        "put": 1,
        "patch": 1,
        "get": 1,
        "put_preview": 1,
        "catalog_search": 1,
        "restrictions_get": 1,
        "listings_search": 1,
        "report_create": Rate(1, 60),
        "report_get": 1,
        "report_document_get": Rate(1, 60),
        "catalog_keyword_search": 1,
        "catalog_item_get": 1,
        "pricing_competitive_get": Rate(1, 3, spaced=True),
        "pricing_item_offers_get": Rate(1, 3, spaced=True),
    }
    pattern = re.compile(c.PRODUCT_TYPE_PATTERN)
    assert pattern.fullmatch("KURTA") and pattern.fullmatch("A" * 64)
    for bad in ("kurta", "A" * 65, "", "KURTA/..", "KÜRTA"):
        assert not pattern.fullmatch(bad)
