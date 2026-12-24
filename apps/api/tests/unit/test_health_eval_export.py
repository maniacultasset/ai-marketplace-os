"""GHEALTH-EXPORT-CLI, pure: what one export line keeps, drops and refuses."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from app.core.resolved_facts import PARTY_ROLES
from app.services.listing_health import eval_export as ex
from app.services.listing_health.findings import SIZE_GONE
from mkos_schemas.health import (
    CheckDef,
    DeterministicFinding,
    DimensionDef,
    EvaluateRequest,
    EvidenceItem,
    HealthListing,
    HealthListingRef,
)

TENANT = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000b4a4d")
NOW = datetime(2026, 12, 20, tzinfo=UTC)


def _request(evidence: list[dict[str, Any]] | None = None, **listing: Any) -> EvaluateRequest:
    items = [EvidenceItem(source_type="kuinn_draft", **e) for e in evidence or []]
    values: dict[str, Any] = {
        "title": "Cotton kurta, 500 g, size 42",
        "price": Decimal("1499.00"),
        "attributes": {
            "color": "Blue",
            "manufacturer": "Asha Rao",
            "packer_contact": {"name": "Asha Rao"},
            "list_price": 1999,
            "bundle": [{"color": "Red", "unit_price": 10}],
        },
        "facts": {"fabric_type": "Cotton", "importer_address": "12 Hill Road", "mrp": "1999"},
        **listing,
    }
    return EvaluateRequest(
        request_id="req-secret-1",
        tenant_id=TENANT,
        as_of=NOW,
        listing=HealthListing(source="kuinn_draft", marketplace="amazon", **values),
        ref=HealthListingRef(
            source="kuinn_draft", listing_version_id=uuid.uuid4(), marketplace="amazon"
        ),
        checks_version=1,
        dimensions=[DimensionDef(dimension="C", name="Compliance", weight=1, effective_from=NOW)],
        checks=[
            CheckDef(check_id="C05", dimension="C", name="Schema", weight=1,
                     check_type="code", effective_from=NOW)
        ],
        deterministic_findings=[
            DeterministicFinding(check_id="C05", result="score", score=0, status="fail",
                                 evidence=items)
        ] if items else [],
    )  # fmt: skip


def test_the_line_is_a_valid_request_without_the_brand_a_price_or_a_person() -> None:
    line = ex.clean(
        _request([{"text": "1499 is above the MRP 1200", "field_path": "facts.selling_price"}]), 7
    )
    body = json.loads(line)
    EvaluateRequest.model_validate(body)
    assert body["tenant_id"] == str(ex.TENANT_PLACEHOLDER)
    assert body["request_id"] == "health-export-007"
    assert body["listing"]["price"] is None
    assert body["listing"]["attributes"] == {"color": "Blue", "bundle": [{"color": "Red"}]}
    assert body["listing"]["facts"] == {"fabric_type": "Cotton"}
    assert body["deterministic_findings"][0]["evidence"][0]["text"] == ex.PRICE_NOTE
    for gone in (str(TENANT), TENANT.hex, "req-secret-1", "1499", "1999", "1200", "Asha", "Hill"):
        assert gone not in line, gone


def test_the_sku_of_a_missing_size_stays_with_the_brand() -> None:
    line = ex.clean(_request([{"text": SIZE_GONE + "OURSKU-9876543210"}]), 1)
    assert "OURSKU" not in line
    body = json.loads(line)
    assert body["deterministic_findings"][0]["evidence"][0]["text"] == ex.SIZE_NOTE


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("Only ₹ 499 today", "money"),
        ("Only Rs. 499 today", "money"),
        ("Was 499/- now less", "money"),
        ("Rs499 today", "money"),
        ("499 Rs only", "money"),
        ("499rs", "money"),
        ("USD 25", "money"),
        ("Was 499 MRP", "money"),
        ("MRP 1999 now 999", "money"),
        ("M.R.P.: 1999", "money"),
        ("MRP (incl. of all taxes): 1999", "money"),
        ("Offer price 499 only", "money"),
        ("Price: 1,499", "money"),
        ("Priced at 499", "money"),
        ("Write to asha@brand.test", "email"),
        ("Call +91 98765 43210", "phone"),
        ("Call 9876543210", "phone"),
        ("987 654 3210", "phone"),
        ("+91-9876-543-210", "phone"),
        ("Call 022-28123456", "phone"),
        ("Call (0120) 456 7890", "phone"),
        ("Call +91 22 2812 3456", "phone"),
        ("Toll free 1800 123 4567", "phone"),
        ("Toll free 1800-11-4000", "phone"),
        ("Call 98765.43210", "phone"),
        ("Call 98 7654 3210", "phone"),
        ("कॉल ९८७६५४३२१०", "phone"),
        ("GSTIN 27ABCDE1234F1Z5", "tax"),
        ("PAN ABCDE1234F", "tax"),
        ("12 Hill Road, PIN code 400 050", "address"),
        ("As in order 402-1234567-7654321", "order"),
        (f"Made for {TENANT}", "brand's id"),
        (f"photos/{TENANT.hex}/a.jpg", "brand's id"),
    ],
)
def test_text_that_names_one_is_refused_wherever_it_is(text: str, why: str) -> None:
    for request in (
        _request(title=text),
        _request(facts={"care": text}),
        _request(brand_profile={"brand_voice": {"notes": text}}),
        _request([{"text": text}]),
    ):
        with pytest.raises(ex.ExportRefusedError, match=why) as refused:
            ex.clean(request, 1)
        assert text not in str(refused.value)


def test_the_listings_own_price_in_evidence_is_refused() -> None:
    for text in ("It is at 1499 today", "It is at 1499.00 today", "It is at 1,499.00 today"):
        with pytest.raises(ex.ExportRefusedError, match="money"):
            ex.clean(_request([{"text": text}]), 1)
    ex.clean(_request([{"text": "The title has 14991 or 21499 or 1499.5 things"}]), 1)


def test_every_party_and_its_contact_is_dropped() -> None:
    keys = [*PARTY_ROLES, "marketed_by", "customer_care", "helpline"]
    keys += ["gst_number", "gstin", "pan", "upi_id", "fssai_license", "brand_owner", "seller_name"]
    line = ex.clean(
        _request(
            attributes=dict.fromkeys(keys, "Asha Rao, 12 Hill Road"),
            facts={"label": {key: {"name": "Asha Rao"} for key in keys}},
        ),
        1,
    )
    listing = json.loads(line)["listing"]
    assert (listing["attributes"], listing["facts"]) == ({}, {"label": {}})


def test_a_phone_stored_as_a_number_is_refused() -> None:
    for request in (
        _request(attributes={"whatsapp": 9876543210}),
        _request(facts={"more": [{"line": 9876543210.0}]}),
    ):
        with pytest.raises(ex.ExportRefusedError, match="phone"):
            ex.clean(request, 1)


@pytest.mark.parametrize(
    "text",
    [
        "Pack of 2, 100% cotton, EAN 8901234567890, 2024 style 40-44",
        "UPC 012345678905, 60 x 90 cm, 800-1000 ml",
        "1800 mAh, 1800-2000 rpm, lasts 24 hrs",
        "Best price 100% cotton, priceless 500 ml jar",
        "Low cost. 12 pieces, fits first 24 months",
    ],
)
def test_ordinary_numbers_stay(text: str) -> None:
    line = ex.clean(
        _request(title=text, attributes={"ean": 8901234567890, "grams": 500, "lined": True}), 1
    )
    listing = json.loads(line)["listing"]
    assert listing["title"] == text
    assert listing["attributes"] == {"ean": 8901234567890, "grams": 500, "lined": True}


async def test_the_count_and_repeats_are_refused_before_any_read() -> None:
    one = uuid.uuid4()
    for ids, why in (
        ([], "1 to 40"),
        ([uuid.uuid4() for _ in range(41)], "1 to 40"),
        ([one, one], "twice"),
    ):
        with pytest.raises(ex.ExportRefusedError, match=why):
            await ex.export(None, ids)  # type: ignore[arg-type]
