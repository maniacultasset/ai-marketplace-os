"""W3C-22: the picker's availability, support level and publishable flag (`support_of` and the
router's `_category_out`), over the shipped launch matrix, with no database. The choices built by
`build_categories` are unchanged (their bytes are pinned by the registry snapshot)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import MappingProxyType

import pytest
from app.api.v1.routers.catalog import _category_out
from app.core.category_support import NOTHING, Support
from app.services import catalog_categories as cc
from app.services.catalog_categories import CategoryChoice, MarketplaceMapping, support_of

NOW = datetime(2026, 12, 14, tzinfo=UTC)


def _choice(category: str, *, enabled: bool = True) -> CategoryChoice:
    return CategoryChoice(
        category=category,
        label=category,
        enabled=enabled,
        marketplaces=tuple(
            MarketplaceMapping(mp, "PT", "Pt", None, 1) for mp in ("amazon", "flipkart")
        ),
    )


def test_the_v1_categories_today() -> None:
    items = [_choice(c) for c in ("tshirts", "ethnic_wear_kurta_sets", "jeans")]
    got = support_of(items, as_of=NOW)
    for c in ("tshirts", "ethnic_wear_kurta_sets"):
        assert got[c, "amazon"] == Support("draft", "api_validated", True, False)
        assert got[c, "flipkart"] == Support("draft", "unsupported", True, False)
    # the bottomwear Amazon cell is `unknown`: it reads `unsupported`
    assert got["jeans", "amazon"] == Support("draft", "unsupported", True, False)


def test_lamps_and_an_unknown_category_read_as_nothing() -> None:
    """Lamps is not in the launch matrix: not_available, never refused (`enabled` still picks)."""
    got = support_of([_choice("home_decor_lamps"), _choice("new_cat_x")], as_of=NOW)
    assert set(got.values()) == {NOTHING}


def _live(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import support_levels as sl
    from app.services import category_availability as ca

    table = sl.support_levels()
    rows = tuple(
        (
            c.model_copy(
                update={"support": MappingProxyType({**c.support, "amazon": "live_tested"})}
            )
            if c.id == "tshirts"
            else c
        )
        for c in table.categories
    )
    monkeypatch.setattr(ca, "support_levels", lambda: table.model_copy(update={"categories": rows}))


def test_live_tested_is_publishable_only_when_offered(monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch)
    assert support_of([_choice("tshirts")], as_of=NOW)["tshirts", "amazon"].can_publish is True
    off = support_of([_choice("tshirts", enabled=False)], as_of=NOW)
    assert off["tshirts", "amazon"].can_publish is False
    # guard-must-fail: the level alone decides on an offered category
    assert off["tshirts", "amazon"].support_level == "live_tested"


def test_the_router_writes_the_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    _live(monkeypatch)
    item = _choice("tshirts")
    out = _category_out(item, support_of([item], as_of=NOW))
    assert out.availability == "draft"
    assert [(m.marketplace.value, m.support_level, m.publishable) for m in out.marketplaces] == [
        ("amazon", "live_tested", True),
        ("flipkart", "unsupported", False),
    ]


def test_a_missing_support_entry_reads_as_nothing() -> None:
    out = _category_out(_choice("tshirts"), {})
    assert out.availability == "not_available"
    assert {(m.support_level, m.publishable) for m in out.marketplaces} == {("unsupported", False)}


def test_build_categories_is_untouched() -> None:
    """The byte-pinned picker choices carry no support field (they sit beside them)."""
    import dataclasses

    names = {f.name for f in dataclasses.fields(cc.CategoryChoice)}
    assert names == {"category", "label", "enabled", "marketplaces", "group"}
    assert {f.name for f in dataclasses.fields(cc.MarketplaceMapping)} == {
        "marketplace",
        "product_type",
        "product_type_name",
        "external_category_id",
        "template_version",
    }
