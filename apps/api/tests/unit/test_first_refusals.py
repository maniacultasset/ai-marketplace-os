"""The words and the lane of the refusals a new seller is likely to meet first: the weekly limit
for new products (8571), approval for one item (18299), a barcode Amazon does not accept for the
brand (4005007, 4005008), a code Amazon does not document (8541), and two catalogue conflicts
(4005011, 4005039). A barcode is never answered with "request approval for the category"."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.adapters.error_map import ErrorMapper, ErrorMapRow
from app.cli import ERROR_MAP_AMAZON_PATH
from app.db.platform_loads import load_error_map_file
from app.services.auto_fix.text import marketplace_step
from app.services.resolution.plan import AUTOMATIC, IssueView, PlanContext, plan
from app.services.resolution.read import ReadFacts, next_step
from mkos_schemas.errors import ErrorItem

NAMES = (
    "match_on", "raw_value", "version", "error_code", "error_class", "retry_class", "severity",
    "auto_fixable", "fix_action", "field_hint", "plain_text", "seller_action", "enabled",
)  # fmt: skip
OWN_WORDS = "Amazon's own words about this item."


def _item(code: str, field: str | None = None) -> ErrorItem:
    rows = [
        ErrorMapRow(marketplace=r.marketplace.value, **{n: getattr(r, n) for n in NAMES})
        for r in load_error_map_file(ERROR_MAP_AMAZON_PATH)
    ]
    return ErrorMapper(rows).to_item(raw_code=code, raw_message=OWN_WORDS, field=field)


def _lane(code: str, field: str | None = None) -> tuple[str, str]:
    item = _item(code, field)
    view = IssueView(
        uuid.uuid4(),
        "amazon_adapter",
        item.field,
        item.error_code.value,
        "unknown" if item.error_class is None else item.error_class.value,
        "error",
        marketplace_code=code,
    )
    (step,) = plan([view], PlanContext())
    return step.lane, step.action


def _step(code: str) -> str:
    _target, question, reason = marketplace_step(code, "ethnic_wear_kurta_sets")
    return f"{question} {reason}"


@pytest.mark.parametrize("code", ["8571", "18299", "4005007", "4005008"])
def test_the_step_is_outside_kuinn_and_never_automatic(code: str) -> None:
    lane, _action = _lane(code)
    assert lane == "marketplace"
    assert lane not in AUTOMATIC
    item = _item(code)
    assert item.message.endswith(f"Marketplace message: {OWN_WORDS}")
    assert item.suggestion


@pytest.mark.parametrize("code", ["4005007", "4005008"])
def test_a_refused_barcode_leads_to_the_barcode_and_the_proof(code: str) -> None:
    text = _step(code)
    assert "barcode" in text and "GS1 certificate" in text and code in text
    assert "close this task" in text and "send the listing again" in text
    # an update never carries a barcode, so a change in Kuinn does not reach a listing Amazon has
    assert "If Amazon already has the listing, correct it in Seller Central instead." in text
    assert "pproval" not in text and "category" not in text


def test_the_weekly_limit_says_when_it_ends() -> None:
    for text in (_step("8571"), _item("8571").suggestion or ""):
        assert "Sunday" in text and "5:30 am India time" in text
        assert "send the listing again" in text
        assert "pproval" not in text and "category" not in text


def test_item_approval_is_for_the_item_not_the_category() -> None:
    for text in (_step("18299"), _item("18299").suggestion or ""):
        assert "approval" in text and "this item" in text and "Seller Central" in text
        assert "category" not in text


def test_a_category_or_brand_refusal_keeps_its_step() -> None:
    target, question, _reason = marketplace_step("99320", "ethnic_wear_kurta_sets")
    assert target == "account.category_approvals.ethnic_wear_kurta_sets"
    assert question.startswith("Request approval in Seller Central")
    assert question.endswith(AGAIN)


AGAIN = "edit the text and save it as a new version, then approve and send it."


def test_a_step_at_the_marketplace_names_the_way_for_a_version_that_cannot_go_again() -> None:
    for code in ("99320", "8571", "18299", "4005007", "4005008"):
        question = marketplace_step(code, "ethnic_wear_kurta_sets")[1]
        assert question.endswith(AGAIN) and len(question) <= 500
        assert "was on sale, send nothing until the stop is over." in question


def test_the_link_of_a_step_is_never_the_part_left_out() -> None:
    for length in (40, 200, 330):
        link = "https://sellercentral.amazon.in/".ljust(length, "x")
        question = marketplace_step("99320", "ethnic_wear_kurta_sets", link)[1]
        assert question.endswith(f" See {link}") and len(question) <= 500


@pytest.mark.parametrize("code", ["8571", "18299", "4005007", "4005008"])
def test_each_code_has_its_own_task(code: str) -> None:
    target, question, reason = marketplace_step(code, "ethnic_wear_kurta_sets")
    assert target.startswith("account.") and target.endswith(f".{code}")
    assert 5 <= len(question) <= 500 and 5 <= len(reason) <= 500


def test_a_code_amazon_does_not_document_goes_to_a_person_with_amazons_words() -> None:
    assert _lane("8541") == ("staff", "review")
    assert OWN_WORDS in _item("8541").message


@pytest.mark.parametrize("field", [None, "facts.identifier"])
@pytest.mark.parametrize("code", ["4005011", "4005039"])
def test_a_catalogue_conflict_gives_no_barcode_advice(code: str, field: str | None) -> None:
    assert _lane(code, field) == ("staff", "catalog_record")
    item = _item(code, field)
    assert item.message.endswith(f"Marketplace message: {OWN_WORDS}")
    assert "barcode" not in f"{item.message} {item.suggestion}".lower()


def test_the_next_step_does_not_always_say_brand_or_category() -> None:
    facts: Any = ReadFacts(status="blocked", marketplace_tasks=(uuid.uuid4(),))
    step = next_step("needs_marketplace", facts)
    assert step["kind"] == "marketplace"
    assert "category" not in step["text"] and "task" in step["text"]
