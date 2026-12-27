"""V2 week 2, T45 part A: what kind of problem an issue is, for each of Amazon's ten issue groups,
and the step a price group or a duplicate group leads to: a person, never an automatic fix, never
a new send and never the barcode step."""

from __future__ import annotations

import uuid
from typing import Any, Final

import pytest
from app.adapters.amazon.mapping import reverse_index
from app.adapters.base import RawIssue
from app.adapters.error_map import ErrorMapper
from app.adapters.normalise import normalise
from app.services.auto_fix.text import staff_step
from app.services.issue_kind import KINDS, issue_kind
from app.services.publish_ledger import route_result
from app.services.resolution.plan import AUTOMATIC, IssueView, PlanContext, plan
from app.services.resolution.read import seller_action
from mkos_schemas.enums import ErrorSource
from mkos_schemas.errors import ErrorItem
from tests.adapters.amazon_support import SELLER, amazon_adapter, template
from tests.support.fake_marketplace import build_fake

from .test_amazon_adapter import _five
from .test_error_map_amazon import _rows
from .test_resend_corrected import STYLE_ROW, _resent

AMAZON: Final = ErrorSource.AMAZON_ADAPTER.value
UNKNOWN_NUMBER: Final = "77777"
OWN_WORDS: Final = "The words Amazon sent."
PRICE_GROUPS: Final = ("INVALID_PRICE", "MISSING_PRICE")
NEW_GROUPS: Final = (*PRICE_GROUPS, "DUPLICATE")
OFFER: Final = "purchasable_offer"


def _item(group: str, field: str | None = None, code: str = UNKNOWN_NUMBER) -> ErrorItem:
    return ErrorMapper(_rows()).to_item(
        raw_code=code, raw_message=OWN_WORDS, field=field, categories=[group]
    )


def _kind(item: ErrorItem, source: str = AMAZON) -> str:
    klass = "unknown" if item.error_class is None else item.error_class.value
    return issue_kind(
        source, item.error_code.value, klass, item.field, marketplace_code=item.raw_code
    )


def _view(item: ErrorItem) -> IssueView:
    return IssueView(
        uuid.uuid4(),
        AMAZON,
        item.field,
        item.error_code.value,
        "unknown" if item.error_class is None else item.error_class.value,
        "error",
        marketplace_code=item.raw_code,
    )


def _wide(view: IssueView) -> PlanContext:
    """The context that lets every automatic lane run: AI on, a repair ready, a text fix ready."""
    ids = frozenset({view.id})
    return PlanContext(ai_allowed=True, repairable=ids, content_fixable=ids)


# ---- the kind ----


@pytest.mark.parametrize(
    ("group", "kind"),
    [
        ("INVALID_IMAGE", "image"),
        ("MISSING_IMAGE", "image"),
        ("INVALID_PRICE", "price"),
        ("MISSING_PRICE", "price"),
        ("DUPLICATE", "other"),  # two product pages that may be one, not a wrong barcode
        ("QUALIFICATION_REQUIRED", "approval"),
        ("MISSING_ATTRIBUTE", "missing"),
        ("INVALID_ATTRIBUTE", "wrong_value"),
        ("PRODUCT", "other"),
        ("LISTING", "other"),
    ],
)
def test_every_amazon_group_has_a_kind(group: str, kind: str) -> None:
    assert kind in KINDS
    assert _kind(_item(group)) == kind


def test_an_unknown_group_is_other() -> None:
    assert _kind(_item("SOMETHING_NEW")) == "other"
    assert issue_kind("", "NOT_A_CODE", "not_a_class", "") == "other"


def test_category_mismatch_is_category() -> None:
    assert _kind(_item("LISTING", code="4000003")) == "category"


@pytest.mark.parametrize(
    ("code", "field", "kind"),
    [
        ("100980", None, "barcode"),
        ("90188", None, "barcode"),
        ("8542", "attributes.color", "other"),  # the same code on a colour is no barcode step
        ("4005011", "facts.identifier", "other"),  # a record in the catalogue
        ("19037", None, "price"),
        ("5886", None, "approval"),
        ("90225", "content.title", "wrong_value"),
        ("4000000", None, "other"),
    ],
)
def test_a_known_number_has_the_kind_of_its_own_row(
    code: str, field: str | None, kind: str
) -> None:
    assert _kind(_item("LISTING", field, code=code)) == kind


def test_a_size_and_kuinns_own_checks_have_a_kind_too() -> None:
    size = "variants[A-1].facts."
    price = ("rules_engine", "PRICE_ABOVE_MRP", "invalid_value", f"{size}selling_price")
    assert issue_kind(*price) == "price"
    assert issue_kind("rules_engine", "MISSING_ATTRIBUTE", "missing_data", "facts.mrp") == "price"
    barcode = ("amazon_adapter", "IDENTIFIER_INVALID", "identifier_error", f"{size}identifier")
    assert issue_kind(*barcode) == "barcode"
    assert issue_kind("vision_model", "FACT_MISMATCH", "invalid_value", "images[1]") == "image"


@pytest.mark.parametrize("source", ["monitor", "health"])
def test_a_row_of_the_monitor_or_the_health_scan_has_no_kind_here(source: str) -> None:
    """Hidden, not for sale, changed: these have their own text. A wrong word is worse than none."""
    assert issue_kind(source, "VALUE_NOT_ALLOWED", "invalid_value", "attributes") == "other"


# ---- the step ----


@pytest.mark.parametrize("group", PRICE_GROUPS)
def test_a_price_group_is_a_persons_step_and_the_correction_is_the_way_back(group: str) -> None:
    item = _item(group)
    assert item.field == "facts.selling_price"
    view = _view(item)
    (step,) = plan([view], PlanContext(ai_allowed=True))
    assert (step.lane, step.action) == ("staff", "refused_price")
    question, reason = staff_step(step.action)
    words = f"{question} {reason}"
    # true for a price: the seller can set it, and the product page is where
    assert "on the product" in question and "approve" in question and "cannot" not in words
    assert "close this task" in question and "\u2014" not in words


@pytest.mark.parametrize("path", ["facts.mrp", "variants[A-1].facts.selling_price"])
def test_a_known_price_number_gives_the_same_step(path: str) -> None:
    view = _view(_item("LISTING", path, code="19038"))
    (step,) = plan([view], PlanContext(ai_allowed=True))
    assert (step.lane, step.action) == ("staff", "refused_price")


@pytest.mark.parametrize("group", PRICE_GROUPS)
async def test_a_corrected_price_gives_the_refused_listing_a_new_version(
    monkeypatch: pytest.MonkeyPatch, group: str
) -> None:
    app, sent = build_fake(), _five()
    app.state.fake.spapi_issues[sent.seller_sku] = [_raw(group)]
    app.state.fake.spapi_invalid.add(sent.seller_sku)
    result = await amazon_adapter(app, rows=_rows()).create_listing(sent)
    decision = route_result(result, attempt=1)
    # `failed`, not `blocked`: only a failed listing takes the corrected price
    assert (decision.listing_to, decision.reason, decision.open_task) == (
        "failed",
        "publish_failed",
        None,
    )
    assert decision.report is not None and decision.report.retryable is False
    (error,) = decision.report.errors
    made = await _resent(monkeypatch, STYLE_ROW, {"selling_price"}, error.field)
    assert made == [["facts.selling_price"]]


@pytest.mark.parametrize("field", [None, "facts.identifier", "attributes.color", "content.title"])
def test_a_possible_duplicate_is_never_the_barcode_step(field: str | None) -> None:
    """Whatever attribute Amazon names, and even with a repair ready: a person reads Amazon's
    words, as for the numbers that name a record in its catalogue."""
    item = _item("DUPLICATE", field)
    view = _view(item)
    (step,) = plan([view], _wide(view))
    assert (step.lane, step.action) == ("staff", "catalog_record")
    row: Any = type("Row", (), {})()
    row.id, row.status, row.severity, row.source = view.id, "open", "error", AMAZON
    row.error_code, row.field_path = view.error_code, view.field_path
    assert seller_action([row], {view.id: ("seller", "seller_fact")}) != "edit_identifier"
    words = f"{item.message} {item.suggestion} {' '.join(staff_step(step.action))}".lower()
    assert "barcode" not in words and "exemption" not in words


# ---- nothing starts by itself ----


def _raw(group: str, *names: str) -> dict[str, Any]:
    return {
        "code": UNKNOWN_NUMBER,
        "message": OWN_WORDS,
        "severity": "ERROR",
        "categories": [group, "LISTING"],
        "attributeNames": list(names),
    }


async def _written(*issues: dict[str, Any], invalid: bool = True) -> Any:
    app, sent = build_fake(), _five()
    app.state.fake.spapi_issues[sent.seller_sku] = list(issues)
    if invalid:
        app.state.fake.spapi_invalid.add(sent.seller_sku)
    return await amazon_adapter(app, rows=_rows()).create_listing(sent)


async def _read(issue: dict[str, Any]) -> list[ErrorItem]:
    app, sent = build_fake(), _five()
    adapter = amazon_adapter(app, rows=_rows())
    await adapter.create_listing(sent)
    app.state.fake.spapi_items[(SELLER, sent.seller_sku)]["issues"] = [issue]
    got = await adapter.get_listing(sent.seller_sku, listing_id=sent.listing_id, with_snapshot=True)
    (seen,) = got.snapshot.normalised_errors
    assert seen["field_hint"] == got.errors[0].field and seen["actor"] == "staff"
    return list(got.errors)


@pytest.mark.parametrize("named", [(), ("color",), ("item_name",), (OFFER,), (OFFER, "color")])
@pytest.mark.parametrize("group", PRICE_GROUPS)
async def test_a_price_group_is_only_ever_about_the_price(
    group: str, named: tuple[str, ...]
) -> None:
    """An odd answer that also names a colour or the title opens no repair of it: a repair would
    send the listing again on its own."""
    result = await _written(_raw(group, *named))
    prices = {"facts.selling_price"} | ({"facts.mrp"} if OFFER in named else set())
    assert {e.field for e in result.error.errors} == prices
    items = [*result.error.errors, *await _read(_raw(group, *named))]
    assert {i.field for i in items} == prices
    for item in items:
        view = _view(item)
        ctx = PlanContext(ai_allowed=True, content_fixable=frozenset({view.id}))
        (step,) = plan([view], ctx)
        assert step.lane == "staff" and step.lane not in AUTOMATIC
        assert item.auto_fixable is False and item.fix_action is None and not item.retryable


@pytest.mark.parametrize("invalid", [True, False])
@pytest.mark.parametrize("group", NEW_GROUPS)
async def test_the_problem_is_never_lost_beside_another_one(group: str, invalid: bool) -> None:
    title = {"code": "90220", "message": "No title.", "severity": "ERROR"}
    title["attributeNames"] = ["item_name"]  # type: ignore[assignment]
    alone = await _written(_raw(group), invalid=invalid)
    both = await _written(_raw(group), title, invalid=invalid)
    assert alone.status != "published"
    assert UNKNOWN_NUMBER in {e.raw_code for e in alone.error.errors}
    assert {e.raw_code for e in both.error.errors} == {UNKNOWN_NUMBER, "90220"}


def test_another_group_keeps_the_attribute_amazon_names() -> None:
    """A guard: only a group row with a field of its own decides the field."""
    assert _item("INVALID_ATTRIBUTE", "attributes.color").field == "attributes.color"


# ---- the words ----


@pytest.mark.parametrize("group", NEW_GROUPS)
def test_the_words_are_short_and_name_a_step(group: str) -> None:
    (row,) = [r for r in _rows() if (r.match_on, r.raw_value) == ("category", group)]
    text = f"{row.plain_text} {row.seller_action}"
    assert "\u2014" not in text and len(row.plain_text) <= 120
    assert "Amazon" in row.plain_text and "then" in (row.seller_action or "")
    low = text.lower()
    for promise in ("team", "we will", "soon", "hours", "days", "kuinn"):
        assert promise not in low
    # the message is searched for attribute names, and a hit can start a repair
    names = set(reverse_index(template().template))
    assert not names & set(low.replace(".", " ").replace(",", " ").split())


async def test_a_refused_price_that_names_the_maker_never_shows_its_address() -> None:
    """A guard: the attribute is left out of the field, not of the check that hides the address."""
    result = await _written(_raw("INVALID_PRICE", "manufacturer_contact_information"))
    (error,) = result.error.errors
    assert error.field == "facts.selling_price" and OWN_WORDS not in error.message


def test_the_common_shape_says_the_same() -> None:
    got = normalise(
        ErrorMapper(_rows()),
        "amazon",
        RawIssue(
            code=UNKNOWN_NUMBER, message=OWN_WORDS, severity="ERROR", categories=("DUPLICATE",)
        ),
    )
    assert (got.actor, got.field_hint, got.raw_text) == ("staff", None, OWN_WORDS)
