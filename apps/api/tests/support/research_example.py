"""The client's own example of a research (V2 week 2 T22 to T32), as Kuinn stores it: a men's
oversized cotton T-shirt, 240 GSM, black, 699 rupees, and five similar products priced 499 to 899
with 649 in the middle, 6 pictures as the usual number, and fit, fabric, sleeve and pattern as the
facts most of them show. All titles and brands are made up."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from app.core.resolved_facts import Classification, Identity, ProductFacts, ResolvedFact

AT = datetime(2026, 12, 29, 9, 30, tzinfo=UTC)
TOLD = "2026-12-28T08:00:00Z"
TOLD_AT = datetime(2026, 12, 28, 8, 0, tzinfo=UTC)
ASINS = tuple(f"B0SHIRT00{n}" for n in range(1, 6))


def item(
    n: int, title: str, brand: str | None, price: str | None = None, **says: str
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "asin": ASINS[n - 1],
        "title": title,
        "product_type": "SHIRT",
        "attributes": [{"name": name, "value": value} for name, value in says.items()],
        "cannot_measure": [],
    }
    if brand is not None:
        out["brand"] = brand
    if price is not None:
        out["price"] = {"amount": price, "currency": "INR"}
    return out


def five() -> list[dict[str, Any]]:
    return [
        item(
            1,
            "RiverTee Men's Oversized Cotton T-Shirt Half Sleeve Solid",
            "RiverTee",
            "649.00",
            fit="Oversized",
            fabric="100% Cotton",
            sleeve="Half Sleeve",
            pattern="Solid",
            image_count="6",
        ),
        item(
            2,
            "Northlane Oversized Fit Printed Tee for Men",
            "Northlane",
            "499.00",
            fit="Oversized",
            fabric="Cotton",
            pattern="Printed",
            image_count="6",
        ),
        item(
            3,
            "Bluefinch Men Cotton T Shirt with Half Sleeves",
            "Bluefinch",
            "599.00",
            fabric="Cotton",
            sleeve="Half Sleeve",
            pattern="Solid",
            image_count="5",
        ),
        item(
            4,
            "Oakmark Premium Oversized Tshirt for Men",
            "Oakmark",
            "749.00",
            fit="Oversized",
            sleeve="Short Sleeve",
            pattern="Solid",
            gsm="240",
            image_count="7",
        ),
        item(
            5,
            "Saltroad Premium Heavy Cotton Tee",
            "Saltroad",
            "899.00",
            fit="Relaxed Fit",
            fabric="Cotton",
            sleeve="Half Sleeve",
            neck="Crew Neck",
            color="White",
            image_count="8",
        ),
    ]


def told(value: Any, **fields: Any) -> ResolvedFact:
    return ResolvedFact(key="x", value=value, **{"source": "seller", "updated_at": TOLD, **fields})


def product_facts(
    gender: str | None = "men", brand: str | None = "Kapda Lane", **attributes: Any
) -> ProductFacts:
    """The seller's product; with no `attributes` it is the client's example."""
    given = attributes or {
        "fit": "Oversized",
        "fabric_type": "Cotton",
        "gsm": 240,
        "color": "Black",
    }
    return ProductFacts(
        product_id=uuid.UUID(int=7),
        sku="TEE-1",
        level="standalone",
        identity=Identity(gender=gender, brand_name=brand),
        classification=Classification(category="tshirts"),
        attributes={
            key: value if isinstance(value, ResolvedFact) else told(value)
            for key, value in given.items()
        },
    )
