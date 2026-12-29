"""The photo check before a product is saved (`app.services.photo_draft`): the pure rules. When an
earlier answer still answers, what the read says, and which stored answers move to the product."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.services.photo_draft import (
    DraftCheck,
    answer_from_job,
    asked_of,
    asked_type,
    draft_payload,
    keep_counts,
    still_answers,
    verdict_of,
)

TENANT = uuid.UUID("70000000-0000-4000-8000-000000000001")
PRODUCT = uuid.UUID("70000000-0000-4000-8000-000000000002")
IMAGE = uuid.UUID("70000000-0000-4000-8000-00000000000a")
FORM = uuid.UUID("70000000-0000-4000-8000-00000000000f")
JOB = uuid.UUID("70000000-0000-4000-8000-000000000003")
KEY = f"{TENANT}/{PRODUCT}/images/{IMAGE}"
SHA = "a" * 64


def _asked(**changed: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "form_id": FORM,
        "storage_key": KEY,
        "title": "Slim jeans",
        "category": "jeans",
        "colour": "Magenta",
        **changed,
    }
    return draft_payload(DraftCheck(**fields))


def _verdict(status: str = "mismatch", **changed: Any) -> dict[str, Any]:
    return {
        "status": status,
        "product_match": 0.9,
        "colour_match": 0.05,
        "seen_colour": "blue",
        "reason": "The photo shows blue jeans.",
        "question": "Is this photo the Magenta Slim jeans?",
        "checked_at": "2026-12-28T10:00:00+00:00",
        **changed,
    }


def _result(**changed: Any) -> dict[str, Any]:
    return {"status": "checked", "sha256": SHA, "photo_match": _verdict(**changed)}


def _still(asked: dict[str, Any], verdict: dict[str, Any], **now: Any) -> bool:
    today = {"colour": "Magenta", "category": "jeans", "title": "Slim jeans", **now}
    return still_answers(asked, verdict, **today)


# ---- when an earlier answer still answers ----


def test_the_same_colour_and_type_are_answered_whatever_the_case_and_spacing() -> None:
    asked = _asked(colour="  Bottle   Green ")
    assert asked["colour"] == "Bottle Green"
    assert _still(asked, _verdict("match"), colour="bottle green")


@pytest.mark.parametrize("changed", [{"colour": "Blue"}, {"category": "jackets"}])
def test_another_colour_or_type_is_a_new_check(changed: dict[str, str]) -> None:
    assert not _still(_asked(), _verdict(), **changed)
    assert not _still(_asked(), _verdict("match"), **changed)


def test_a_new_name_asks_again_only_while_the_product_is_in_question() -> None:
    renamed = {"title": "Denim jacket"}
    assert _still(_asked(), _verdict("match"), **renamed)
    assert _still(_asked(), _verdict(), **renamed)  # the colour alone
    other_product = _verdict(product_match=0.1)
    assert _still(_asked(), other_product)
    assert not _still(_asked(), other_product, **renamed)
    # a photo the seller kept is kept under any name
    assert _still(_asked(), {**other_product, "kept_at": "2026-12-28T10:01:00+00:00"}, **renamed)


def test_own_words_are_the_type_in_the_general_category_only() -> None:
    general = {"category": "other_clothing"}
    jacket = _asked(**general, product_type="jacket")
    assert asked_type(jacket) == "jacket"
    assert _still(jacket, _verdict("match"), category="jacket")
    # other words are another type, whatever the category says
    assert not _still(jacket, _verdict("match"), category="jeans")
    assert not _still(jacket, _verdict("match"), category="other_clothing")
    assert asked_type(_asked(**general)) == "other_clothing"
    # a listed type is the type: words beside it change nothing
    assert _asked(product_type="jacket") == _asked()


# ---- no colour chosen ----


def test_with_no_colour_the_one_the_name_says_counts_as_for_a_saved_product() -> None:
    assert _asked(colour=None)["colour"] is None
    assert _asked(colour=None, title="Blue slim jeans")["colour"] == "blue"
    assert _asked(colour=None, title="Blue and red jeans")["colour"] is None
    # the chosen colour goes before the name's
    assert _asked(title="Blue slim jeans")["colour"] == "Magenta"


def test_no_colour_is_answered_by_no_colour_only() -> None:
    product_only = _verdict("match", colour_match=None)
    assert _still(_asked(colour=None), product_only, colour=None)
    assert not _still(_asked(colour=None), product_only)
    assert not _still(_asked(), _verdict("match"), colour=None)


@pytest.mark.parametrize(
    ("product", "colour", "counts"),
    [
        (0.05, 0.95, True),
        (0.05, None, True),  # the model left the colour out: only the product is in question
        (0.05, 0.04, False),  # the colour is a question of its own, which nobody answered
        (0.9, 0.04, False),
        (0.5, 0.5, False),  # unsure asks nobody before the save, and only warns at approval
    ],
)
def test_a_product_kept_with_no_colour_known_is_kept_in_a_colour_that_is_not_in_question(
    product: float, colour: float | None, counts: bool
) -> None:
    kept = _asked(colour=None)
    found = _verdict(product_match=product, colour_match=colour)
    assert keep_counts(kept, found, colour="Magenta", kind="jeans") is counts
    assert not keep_counts(kept, found, colour="Magenta", kind="jackets")
    # a keep given for one colour is of that colour
    assert not keep_counts(_asked(colour="Blue"), found, colour="Magenta", kind="jeans")
    assert keep_counts(_asked(), found, colour="magenta", kind="jeans")


# ---- what a stored job says ----


def test_only_a_finished_check_with_a_verdict_has_an_answer() -> None:
    assert verdict_of("succeeded", _result()) == (SHA, _verdict())
    assert verdict_of("running", None) is None
    assert verdict_of("failed", _result()) is None
    assert verdict_of("succeeded", {"status": "unavailable"}) is None
    assert verdict_of("succeeded", _result(status="failed")) is None
    assert verdict_of("succeeded", {**_result(), "sha256": None}) is None


def test_the_read_says_queued_checked_failed_or_unavailable_and_never_a_false_verdict() -> None:
    asked = _asked()
    assert answer_from_job(JOB, "queued", asked, None) == {
        "check_id": str(JOB),
        "status": "queued",
        "photo_match": None,
    }
    checked = answer_from_job(JOB, "succeeded", asked, _result())
    assert checked["status"] == "checked"
    assert checked["photo_match"]["status"] == "mismatch"
    assert checked["photo_match"]["colour"] == "Magenta"
    assert checked["photo_match"]["seen_colour"] == "blue"
    assert checked["photo_match"]["kept"] is False
    for status, result, said in (
        ("failed", None, "failed"),
        ("cancelled", None, "failed"),
        ("dead_letter", None, "failed"),
        ("succeeded", None, "failed"),
        ("succeeded", {"status": "failed"}, "failed"),
        ("succeeded", {"status": "unavailable"}, "unavailable"),
        ("succeeded", _result(status="failed"), "failed"),
    ):
        body = answer_from_job(JOB, status, asked, result)
        assert (body["status"], body["photo_match"]) == (said, None), (status, result)


def test_a_job_that_is_no_draft_check_is_not_read_as_one() -> None:
    assert asked_of({"photo_draft": _asked()}) == _asked()
    assert asked_of({"photo_match": True, "image_id": str(IMAGE)}) is None
    assert asked_of({"photo_draft": "x"}) is None
    assert asked_of(None) is None
