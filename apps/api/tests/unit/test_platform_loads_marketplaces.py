"""The platform loaders refuse a marketplace with no adapter (3.0.0 adds myntra, meesho, nykaa).

The DB CHECKs on `category_templates` and `marketplace_error_map` still allow only amazon and
flipkart, so a seed naming a new marketplace is refused cleanly before any write.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.cli import ERROR_MAP_AMAZON_PATH, PLATFORM_TEMPLATES_PATH
from app.db.platform_loads import (
    ErrorMapIn,
    TemplateLoad,
    load_error_map_file,
    load_template_file,
)
from mkos_schemas.enums import ADAPTER_MARKETPLACES, Marketplace
from pydantic import ValidationError

NEW = [m for m in Marketplace if m not in ADAPTER_MARKETPLACES]


def test_three_marketplaces_have_no_adapter() -> None:
    assert {m.value for m in NEW} == {"myntra", "meesho", "nykaa"}


@pytest.mark.parametrize("market", NEW)
def test_error_map_row_for_a_new_marketplace_is_refused(market: Marketplace) -> None:
    raw: dict[str, Any] = load_error_map_file(ERROR_MAP_AMAZON_PATH)[0].model_dump(mode="json")
    raw["marketplace"] = market.value
    with pytest.raises(ValidationError, match="has no adapter yet"):
        ErrorMapIn.model_validate(raw)


@pytest.mark.parametrize("market", NEW)
def test_template_for_a_new_marketplace_is_refused(market: Marketplace) -> None:
    raw: dict[str, Any] = load_template_file(PLATFORM_TEMPLATES_PATH)[0].model_dump(mode="json")
    raw["template"]["marketplace"] = market.value
    with pytest.raises(ValidationError, match="has no adapter yet"):
        TemplateLoad.model_validate(raw)
