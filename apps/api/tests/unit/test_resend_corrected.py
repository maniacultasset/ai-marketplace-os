"""Which refused listings a corrected price, MRP or country gives a new version: a `failed` one, or
one whose version was approved already, whose open refusal names that value, for the size it belongs
to; never a family the marketplace took only a part of."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.services import listing_edit

STYLE = uuid.uuid4()
STYLE_ROW = SimpleNamespace(id=STYLE, sku="FAM", parent_product_id=None)
SMALL = SimpleNamespace(id=uuid.uuid4(), sku="FAM-S", parent_product_id=STYLE)
MEDIUM = SimpleNamespace(id=uuid.uuid4(), sku="FAM-M", parent_product_id=STYLE)
SMALL_PRICE = "variants[FAM-S].facts.selling_price"


async def _resent(
    monkeypatch: pytest.MonkeyPatch,
    product: Any,
    changed: set[str],
    path: str,
    *,
    status: str = "failed",
    adopted: bool = False,
    approved: bool = False,
    items: int = 1,
    partial: bool = False,
    reason: str = "publish_failed",
    published: bool = False,
) -> list[list[str]]:
    listing = SimpleNamespace(
        id=uuid.uuid4(),
        status=status,
        status_reason=reason,
        published_version_id=uuid.uuid4() if published else None,
    )
    made: list[list[str]] = []

    class Listings:
        async def for_product(self, product_id: uuid.UUID) -> list[Any]:
            assert product_id == STYLE  # a size's listing hangs on its style
            return [listing]

        for_product_for_update = for_product

        async def import_rooted(self, listing_id: uuid.UUID) -> bool:
            return adopted

    class Issues:
        async def open_errors(self, *args: Any, **kwargs: Any) -> list[Any]:
            assert kwargs == {"channel": "live"}
            return [SimpleNamespace(field_path=path)]

    class Versions:
        async def current(self, row: Any) -> Any:
            return SimpleNamespace(approved_at="2026-01-01" if approved else None)

    class Items:
        async def for_listing(self, listing_id: uuid.UUID) -> list[Any]:
            return [SimpleNamespace()] * items

    class Submissions:
        async def listing_has_outcome(self, listing_id: uuid.UUID, outcomes: Any) -> bool:
            assert outcomes == ("partially_accepted",)
            return partial

    async def fact_edit(uow: Any, principal: Any, row: Any, paths: list[str]) -> None:
        made.append(paths)

    monkeypatch.setattr(listing_edit, "fact_edit", fact_edit)
    uow: Any = SimpleNamespace(
        listings=Listings(),
        listing_issues=Issues(),
        listing_versions=Versions(),
        listing_items=Items(),
        submissions=Submissions(),
    )
    await listing_edit.resend_corrected(uow, None, product, changed)  # type: ignore[arg-type]
    return made


@pytest.mark.parametrize(
    ("product", "changed", "path", "paths"),
    [
        (SMALL, {"selling_price"}, SMALL_PRICE, ["facts.selling_price"]),
        (STYLE_ROW, {"selling_price"}, SMALL_PRICE, ["facts.selling_price"]),
        (STYLE_ROW, {"mrp", "hsn_code"}, SMALL_PRICE, ["facts.mrp"]),
        (STYLE_ROW, {"country_of_origin"}, "facts.country_of_origin", ["facts.country_of_origin"]),
        (MEDIUM, {"selling_price"}, SMALL_PRICE, None),  # another size's price was refused
        (STYLE_ROW, {"country_of_origin"}, SMALL_PRICE, None),
        (STYLE_ROW, {"selling_price"}, "attributes.color", None),
        (STYLE_ROW, {"selling_price"}, "listing", None),
        (STYLE_ROW, {"hsn_code"}, SMALL_PRICE, None),
    ],
)
async def test_only_the_refused_value_of_that_product(
    monkeypatch: pytest.MonkeyPatch,
    product: Any,
    changed: set[str],
    path: str,
    paths: list[str] | None,
) -> None:
    assert await _resent(monkeypatch, product, changed, path) == ([] if paths is None else [paths])


@pytest.mark.parametrize("status", ["published", "validated", "approved", "publishing", "blocked"])
async def test_only_a_failed_listing(monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    assert await _resent(monkeypatch, SMALL, {"mrp"}, SMALL_PRICE, status=status) == []


async def test_an_adopted_listing_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    assert await _resent(monkeypatch, SMALL, {"mrp"}, SMALL_PRICE, adopted=True) == []


@pytest.mark.parametrize(
    ("status", "made"),
    [
        ("approved", True),
        ("validated", True),
        ("needs_review", True),
        ("published", False),
        ("publishing", False),
        ("blocked", False),
    ],
)
async def test_a_version_approved_already_gets_a_new_one(
    monkeypatch: pytest.MonkeyPatch, status: str, made: bool
) -> None:
    found = await _resent(monkeypatch, SMALL, {"mrp"}, SMALL_PRICE, status=status, approved=True)
    assert found == ([["facts.mrp"]] if made else [])


@pytest.mark.parametrize(
    ("items", "partial", "reason", "published", "made"),
    [
        (3, True, "publish_partial", False, False),
        (3, True, "publish_failed", False, False),  # a later send failed: the size is still missing
        (3, True, "publish_partial", True, False),
        (3, True, "marketplace_rejected", True, True),  # every size was accepted since
        (3, False, "publish_failed", False, True),
        (1, True, "publish_partial", False, True),
    ],
)
async def test_a_family_taken_only_in_part_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
    items: int,
    partial: bool,
    reason: str,
    published: bool,
    made: bool,
) -> None:
    found = await _resent(
        monkeypatch,
        SMALL,
        {"mrp"},
        SMALL_PRICE,
        items=items,
        partial=partial,
        reason=reason,
        published=published,
    )
    assert bool(found) is made
