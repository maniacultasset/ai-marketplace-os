"""W3C-16: the picker output's new contract fields, additive with defaults that claim nothing
until W3C-22 fills them: `CategoryOut.availability` (`CategoryAvailability`, default
`not_available`) and per marketplace `support_level` (`SupportLevel`, default `unsupported`) and
`publishable` (default false). A body without them still validates; the JSON Schemas of the
contract package do not change (the alias is used only by the API's picker models)."""

from __future__ import annotations

from typing import get_args

import pytest
from app.api.v1.schemas.catalog import CategoryCatalogOut, CategoryOut, MarketplaceCategoryOut
from mkos_schemas.marketplace_config import CategoryAvailability, SupportLevel
from pydantic import BaseModel, ValidationError

OLD_BODY = {
    "items": [
        {
            "category": "tshirts",
            "label": "T-shirts",
            "enabled": True,
            "group": "topwear",
            "marketplaces": [
                {
                    "marketplace": "amazon",
                    "product_type": "SHIRT",
                    "product_type_name": "Shirt",
                    "external_category_id": None,
                    "template_version": 1,
                }
            ],
        }
    ],
    "suggest_enabled": False,
}


def test_the_vocabularies() -> None:
    assert get_args(CategoryAvailability) == ("not_available", "draft", "available")
    assert get_args(SupportLevel)[0] == "unsupported" and get_args(SupportLevel)[-1] == (
        "live_tested"
    )


def test_a_body_without_the_new_fields_reads_with_defaults_that_claim_nothing() -> None:
    body = CategoryCatalogOut.model_validate(OLD_BODY)
    (item,) = body.items
    (amazon,) = item.marketplaces
    assert item.availability == "not_available"
    assert (amazon.support_level, amazon.publishable) == ("unsupported", False)
    dumped = body.model_dump(mode="json")
    assert dumped["items"][0]["availability"] == "not_available"
    assert dumped["items"][0]["marketplaces"][0] | {} == {
        **OLD_BODY["items"][0]["marketplaces"][0],  # type: ignore[index]
        "support_level": "unsupported",
        "publishable": False,
    }


def test_the_fields_take_their_values() -> None:
    m = MarketplaceCategoryOut(
        marketplace="amazon",
        product_type="SHIRT",
        product_type_name="Shirt",
        template_version=1,
        support_level="live_tested",
        publishable=True,
    )
    c = CategoryOut(category="tshirts", label="T-shirts", enabled=True, availability="draft")
    assert (m.support_level, m.publishable, c.availability) == ("live_tested", True, "draft")


@pytest.mark.parametrize(
    ("model", "field", "value"),
    [
        (CategoryOut, "availability", "unknown"),
        (CategoryOut, "availability", "released"),
        (MarketplaceCategoryOut, "support_level", "unknown"),
        (MarketplaceCategoryOut, "support_level", "tested"),
    ],
)
def test_guard_must_fail_a_value_outside_the_vocabulary(
    model: type[BaseModel], field: str, value: str
) -> None:
    base = (
        {"category": "tshirts", "label": "T-shirts", "enabled": True}
        if model is CategoryOut
        else {
            "marketplace": "amazon",
            "product_type": "SHIRT",
            "product_type_name": "Shirt",
            "template_version": 1,
        }
    )
    with pytest.raises(ValidationError):
        model.model_validate({**base, field: value})
