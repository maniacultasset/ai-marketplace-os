"""A scan of a live listing of a product with variants (24 Dec): the family's main row carries no
colour or size of its own, each size and colour is its own row on the marketplace, and the report
said "colour is missing" on the main row.

The rules view of the main row now reads the family Kuinn holds. Nothing else moves: a variant's
own row, a single product and an imported row are read as before, so their scans keep their input
digest, and claims are still judged on what the live listing says."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.resolved_facts import CellFacts, FamilySummary
from app.services.listing_health import inputs as inputs_module
from app.services.listing_health.inputs import (
    evaluate_request,
    rules_view,
    snapshot_scan_inputs,
)
from app.services.listing_health.seller_truth import SellerTruth
from app.services.listing_health.store import input_digest
from app.services.rules_loader import LoadedRules
from tests.rules_engine_builders import rule, ruleset, template
from tests.unit.test_health_scan_inputs import KURTA, LISTING, SNAPSHOT, _Row, _Uow, patched
from tests.unit.test_seller_overlay import facts

__all__ = ["patched"]
STYLE, CHILD, SINGLE = (uuid.UUID(int=n) for n in (0xA1, 0xA2, 0xA3))
ITEMS = [
    SimpleNamespace(seller_sku="FAM", item_role="parent", product_id=STYLE),
    SimpleNamespace(seller_sku="FAM-M-BLUE", item_role="child", product_id=CHILD),
    SimpleNamespace(seller_sku="ONE", item_role="standalone", product_id=SINGLE),
]
HELD = (("blue", "M"), ("blue", "L"), ("green", "M"))
COLOUR = {
    "type": "required_attribute",
    "attribute": "color",
    "message": "the color attribute is required for this category",
}
CLAIM = {
    "type": "claim_requires_attribute",
    "claim": "certification",
    "terms": ["organic"],
    "requires": {"attribute": "certifications"},
}


def _style(*cells: tuple[str | None, str]) -> Any:
    family = FamilySummary(
        theme="size_color",
        cells=[
            CellFacts(colour_key=colour, size_key=size, variant_product_id=uuid.uuid4())
            for colour, size in cells
        ],
    )
    return facts(level="style", family=family)


class _World(_Uow):
    """The scan's unit of work with the listing's items and the products' facts."""

    def __init__(self, row: _Row, product: Any = None) -> None:
        super().__init__(row)
        counter = self.counter

        async def for_listing(listing_id: uuid.UUID) -> list[Any]:
            counter.hit("items")
            assert listing_id == LISTING
            return ITEMS

        async def resolve(product_id: uuid.UUID) -> Any:
            counter.hit("facts")
            return product if product_id == STYLE else facts()

        items: Any = SimpleNamespace(for_listing=for_listing)
        self.listing_items = items
        self.product_facts = SimpleNamespace(resolve=resolve)


@pytest.fixture
def real_rules(patched: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The real Rules Engine on a template and a category rule that both ask for a colour."""
    scope = {"marketplace": "amazon", "category": KURTA}
    loaded = LoadedRules(
        ruleset=ruleset(
            rule(COLOUR, field="attributes.color"),
            rule(CLAIM, field="*"),
            **scope,
        ),
        template=template(required_attributes=["color", "size"], **scope),
    )

    async def load(uow: Any, **kw: Any) -> LoadedRules:
        return loaded

    monkeypatch.setattr(inputs_module, "load_rules", load)
    monkeypatch.setattr(inputs_module, "rules_view", rules_view)
    # the raw marketplace names are Kuinn's own here
    monkeypatch.setattr(
        inputs_module,
        "snapshot_index",
        lambda m, t: {k: (f"attributes.{k}",) for k in ("color", "size", "certifications")},
    )
    return patched


def _row(sku: str, *, listing_id: uuid.UUID | None = LISTING, **attributes: str) -> _Row:
    return _Row(
        listing_id=listing_id,
        seller_sku=sku,
        attributes={k: [{"value": v}] for k, v in attributes.items()},
    )


async def _found(uow: Any) -> dict[str, Any]:
    got = await snapshot_scan_inputs(uow, SNAPSHOT)
    assert got is not None
    return {f.check_id: f for f in got.finding_set.findings}


def _lines(finding: Any) -> str:
    return " ".join(e.text for e in finding.evidence)


async def test_the_main_row_is_not_missing_what_its_variants_hold(
    real_rules: dict[str, Any],
) -> None:
    a01 = (await _found(_World(_row("FAM"), _style(*HELD))))["A01"]
    assert (a01.status, a01.score) == ("pass", 100), _lines(a01)


async def test_a_colour_one_variant_lacks_is_still_missing(real_rules: dict[str, Any]) -> None:
    a01 = (await _found(_World(_row("FAM"), _style(*HELD, (None, "L")))))["A01"]
    assert a01.status == "fail" and "color" in _lines(a01) and "size" not in _lines(a01)


async def test_a_deleted_product_gives_no_help(real_rules: dict[str, Any]) -> None:
    assert (await _found(_World(_row("FAM"), None)))["A01"].status == "fail"


async def test_a_variant_shown_live_without_its_colour_still_fails(
    real_rules: dict[str, Any],
) -> None:
    """The variant's own row: Kuinn's family holds the colour, but the live row does not show it,
    and that is the finding."""
    a01 = (await _found(_World(_row("FAM-M-BLUE", size="M"), _style(*HELD))))["A01"]
    assert a01.status == "fail" and "color" in _lines(a01)
    shown = await _found(_World(_row("FAM-M-BLUE", size="M", color="blue"), _style(*HELD)))
    assert shown["A01"].status == "pass"


@pytest.mark.parametrize("sku", ["ONE", "FAM-M-BLUE", "NOT-IN-KUINN"])
async def test_only_the_main_row_reads_the_product(real_rules: dict[str, Any], sku: str) -> None:
    uow = _World(_row(sku), _style(*HELD))
    assert (await _found(uow))["A01"].status == "fail"
    assert "facts" not in uow.counter.calls


async def test_an_imported_row_reads_no_item_and_no_product(real_rules: dict[str, Any]) -> None:
    uow = _World(_row("FAM", listing_id=None), _style(*HELD))
    assert (await _found(uow))["A01"].status == "fail"
    assert not {"items", "facts"} & set(uow.counter.calls)


@pytest.mark.parametrize("backed", [False, True])
async def test_a_claim_is_still_judged_on_the_live_listing(
    real_rules: dict[str, Any], backed: bool
) -> None:
    """The product is read for its family only: with it or without it, a claim passes when the live
    listing carries its attribute, and fails when it does not."""
    row = _row("FAM", certifications="GOTS") if backed else _row("FAM")
    row.content = {**row.content, "title": "Organic Kurta"}
    with_family = (await _found(_World(row, _style(*HELD))))["C03"]
    without = (await _found(_World(row, None)))["C03"]
    assert with_family == without
    assert with_family.status == ("pass" if backed else "fail")


async def _digest(uow: Any) -> bytes:
    got = await snapshot_scan_inputs(uow, SNAPSHOT)
    assert got is not None
    return input_digest(
        evaluate_request(got, request_id="r", tenant_id=uuid.UUID(int=1), as_of=datetime.now(UTC))
    )


async def test_only_a_main_row_whose_answer_changes_gets_a_new_digest(
    real_rules: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`before`: the same row with no family to read, as every scan was sent until now."""

    async def pair(row: _Row) -> tuple[bytes, bytes]:
        after = await _digest(_World(row, _style(*HELD)))
        with monkeypatch.context() as m:
            m.setattr(inputs_module, "_family_of_row", _nothing)
            before = await _digest(_World(row, _style(*HELD)))
        return before, after

    for same in (
        _row("ONE"),
        _row("FAM-M-BLUE", color="blue", size="M"),
        _row("FAM-M-BLUE"),
        _row("FAM", listing_id=None),
        _row("FAM", color="Multicolor", size="M"),  # a main row that shows its own values
    ):
        before, after = await pair(same)
        assert before == after, same
    before, after = await pair(_row("FAM"))
    assert before != after


async def _nothing(*_a: Any) -> None:
    return None


@pytest.mark.parametrize(
    ("sku", "sent"),
    [("FAM", ["color", "size"]), ("FAM-M-BLUE", None), ("UNKNOWN", None)],
)
async def test_only_the_main_row_says_what_the_variants_differ_in(
    real_rules: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    sku: str,
    sent: list[str] | None,
) -> None:
    """A variant's own title names its colour, so a scan of its row is asked for it as before."""
    truth = SellerTruth({"color": "Blue"}, varies_by=("color", "size"))

    async def load(*_a: Any, **_k: Any) -> SellerTruth:
        return truth

    monkeypatch.setattr(inputs_module, "load_seller_truth", load)
    world: Any = _World(_row(sku), _style(*HELD))
    got = await snapshot_scan_inputs(world, SNAPSHOT)
    assert got is not None
    assert (got.listing.varies_by, got.listing.facts) == (sent, {"color": "Blue"})
