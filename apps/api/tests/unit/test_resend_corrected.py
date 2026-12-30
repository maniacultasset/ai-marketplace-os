"""Which refused listings a corrected price, MRP, country or barcode gives a new version: a `failed` one, or
one whose version was approved already, whose open refusal names that value, for the size it belongs
to; never a family the marketplace took only a part of, where no later send can add a size."""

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
    code: str | None = None,
    state: str = "live",
    marketplace: str = "amazon",
    accepted: frozenset[str] = frozenset(),
) -> list[list[str]]:
    listing = SimpleNamespace(
        id=uuid.uuid4(),
        marketplace=marketplace,
        status=status,
        status_reason=reason,
        marketplace_state=state,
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
            return [SimpleNamespace(field_path=path, marketplace_code=code)]

    class Versions:
        async def current(self, row: Any) -> Any:
            return SimpleNamespace(approved_at="2026-01-01" if approved else None)

    class Items:
        async def for_listing(self, listing_id: uuid.UUID) -> list[Any]:
            skus = ("FAM", "FAM-S", "FAM-M")[:items]
            roles = ("parent" if items > 1 else "standalone", "child", "child")
            return [
                SimpleNamespace(seller_sku=s, item_role=r)
                for s, r in zip(skus, roles, strict=False)
            ]

    class Submissions:
        async def listing_has_outcome(self, listing_id: uuid.UUID, outcomes: Any) -> bool:
            assert outcomes == ("partially_accepted",)
            return partial

        async def accepted_skus(self, listing_id: uuid.UUID) -> frozenset[str]:
            return accepted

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


@pytest.mark.parametrize("state", ["inactive", "live", "partially_live", "processing"])
async def test_a_published_listing_only_while_it_is_not_for_sale(
    monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    seen: dict[str, Any] = {"status": "published", "reason": None, "published": True}
    made = await _resent(monkeypatch, SMALL, {"mrp"}, SMALL_PRICE, state=state, **seen)
    assert made == ([["facts.mrp"]] if state == "inactive" else [])
    same = await _resent(monkeypatch, SMALL, {"identifier"}, SMALL_BARCODE, state=state, **seen)
    assert same == []


SMALL_BARCODE = "variants[FAM-S].facts.identifier"
ACTION = "marketplace_action_required"


@pytest.mark.parametrize(
    ("product", "path", "code", "status", "reason", "made"),
    [
        (SMALL, SMALL_BARCODE, "100980", "failed", "publish_failed", True),
        (STYLE_ROW, SMALL_BARCODE, "100980", "failed", "publish_failed", True),  # an exemption
        (MEDIUM, SMALL_BARCODE, "100980", "failed", "publish_failed", False),
        (SMALL, "listing", "8560", "failed", "publish_failed", True),
        (SMALL, "listing", "4005011", "failed", "publish_failed", True),
        (SMALL, "listing", "4005008", "blocked", ACTION, True),
        (SMALL, "listing", "18299", "blocked", ACTION, False),  # the item needs an approval
        (SMALL, "listing", None, "failed", "publish_failed", False),
        (SMALL, "listing", "4005008", "blocked", "validation_errors", False),
        (SMALL, "listing", "4005008", "published", None, False),
        (SMALL, "listing", "4005008", "publishing", None, False),
    ],
)
async def test_a_barcode_corrects_a_refusal_about_the_barcode(
    monkeypatch: pytest.MonkeyPatch,
    product: Any,
    path: str,
    code: str | None,
    status: str,
    reason: Any,
    made: bool,
) -> None:
    found = await _resent(
        monkeypatch, product, {"identifier"}, path, code=code, status=status, reason=reason
    )
    assert found == ([["facts.identifier"]] if made else [])


@pytest.mark.parametrize(("published", "partial"), [(True, False), (False, True)])
async def test_a_barcode_is_left_out_once_the_marketplace_took_the_item(
    monkeypatch: pytest.MonkeyPatch, published: bool, partial: bool
) -> None:
    """An update carries the price and never the barcode."""
    seen: dict[str, Any] = {"published": published, "partial": partial}
    assert await _resent(monkeypatch, SMALL, {"identifier"}, SMALL_BARCODE, **seen) == []
    both = await _resent(monkeypatch, SMALL, {"identifier", "mrp"}, SMALL_PRICE, **seen)
    assert both == [["facts.mrp"]]


@pytest.mark.parametrize(
    ("product", "accepted", "made"),
    [
        (SMALL, {"FAM", "FAM-M"}, True),
        (SMALL, {"FAM", "FAM-S"}, False),  # taken: only the other size is missing
        (STYLE_ROW, {"FAM", "FAM-M"}, True),  # its missing size still takes the style's value
        (STYLE_ROW, {"FAM", "FAM-S", "FAM-M"}, False),
    ],
)
async def test_the_barcode_of_a_family_is_decided_by_size(
    monkeypatch: pytest.MonkeyPatch, product: Any, accepted: set[str], made: bool
) -> None:
    found = await _resent(
        monkeypatch,
        product,
        {"identifier"},
        SMALL_BARCODE,
        items=3,
        partial=True,
        accepted=frozenset(accepted),
    )
    assert found == ([["facts.identifier"]] if made else [])


@pytest.mark.parametrize("changed", ["mrp", "country_of_origin"])
async def test_another_value_never_corrects_a_refusal_about_the_barcode(
    monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    for status, reason in (("failed", "publish_failed"), ("blocked", ACTION)):
        found = await _resent(
            monkeypatch, SMALL, {changed}, "listing", code="4005008", status=status, reason=reason
        )
        assert found == []


async def test_a_price_with_a_barcode_never_takes_a_listing_off_its_own_step(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = await _resent(
        monkeypatch, SMALL, {"identifier", "mrp"}, SMALL_PRICE, status="blocked", reason=ACTION
    )
    assert found == []


@pytest.mark.parametrize(
    ("published", "state", "made"),
    [(True, "rejected", True), (True, "removed", False), (False, "rejected", False)],
)
async def test_a_price_refused_beside_an_approval_after_the_marketplace_took_the_listing(
    monkeypatch: pytest.MonkeyPatch, published: bool, state: str, made: bool
) -> None:
    """The approval alone never sends that version again, so the corrected price gets its own."""
    seen: dict[str, Any] = {"published": published, "state": state, "reason": ACTION}
    found = await _resent(monkeypatch, SMALL, {"mrp"}, SMALL_PRICE, status="blocked", **seen)
    assert found == ([["facts.mrp"]] if made else [])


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


@pytest.mark.parametrize("marketplace", ["flipkart", "amazon"])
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
async def test_a_family_taken_only_in_part_is_left_alone_where_no_size_can_be_added(
    monkeypatch: pytest.MonkeyPatch,
    marketplace: str,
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
        marketplace=marketplace,
    )
    assert bool(found) is (made or marketplace == "amazon")
