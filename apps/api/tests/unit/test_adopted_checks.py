"""v2-5 W2-A review gaps: the pure parts of `adopted_checks` (no database).

- T7 (gap C): `edit_move` counts an item dropped from the marketplace check as one dropped from
  the Rules report, so an adopted listing whose only finding is a dropped adapter item waits in
  `needs_review`, never `validated`.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.services.adopted_checks import edit_move
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport

TITLE_DIFF = frozenset({"content.title"})
CLEAN = ErrorReport(status="passed", errors=[])


def _report(*fields: str, source: ErrorSource = ErrorSource.SCHEMA) -> ErrorReport:
    return ErrorReport(
        status="failed" if fields else "passed",
        errors=[
            ErrorItem(
                field=f,
                error_code=ErrorCode.MISSING_ATTRIBUTE,
                severity=Severity.ERROR,
                message="blocked",
                source=source,
                retryable=False,
            )
            for f in fields
        ],
    )


@pytest.mark.parametrize(
    "fields",
    [("facts.mrp",), ("attributes.color",), ("images[0]",)],
    ids=["seller_fact", "out_of_diff_attribute", "image"],
)
def test_t7_a_dropped_adapter_item_alone_waits_in_needs_review(fields: tuple[str, ...]) -> None:
    assert edit_move(CLEAN, _report(*fields), TITLE_DIFF) == ("needs_review", None)


def test_t7_guard_must_fail_the_same_check_on_a_kuinn_listing_blocks() -> None:
    assert edit_move(CLEAN, _report("facts.mrp"), None) == ("blocked", "validation_errors")


def test_t7_an_in_diff_adapter_item_still_blocks() -> None:
    to, _reason = edit_move(CLEAN, _report("facts.mrp", "content.title"), TITLE_DIFF)
    assert to == "blocked"


def test_t7_nothing_dropped_stays_validated() -> None:
    assert edit_move(CLEAN, CLEAN, TITLE_DIFF) == ("validated", None)
    assert edit_move(CLEAN, None, TITLE_DIFF) == ("validated", None)


def test_t7_a_dropped_rules_item_still_waits_in_needs_review() -> None:
    rules = _report("facts.mrp", source=ErrorSource.RULES_ENGINE)
    assert edit_move(rules, CLEAN, TITLE_DIFF) == ("needs_review", None)


# ---- gap A: a generation job's move on an adopted listing (`adopted_move`) ----


def _rules(*fields: str) -> ErrorReport:
    return _report(*fields, source=ErrorSource.RULES_ENGINE)


def test_a_a_blocked_move_on_unsent_facts_only_waits_in_needs_review() -> None:
    from app.services.adopted_checks import adopted_move
    from app.services.generation_result import BLOCKED, NEEDS_REVIEW

    assert adopted_move(BLOCKED, _rules("facts.mrp", "facts.price"), None, TITLE_DIFF) == (
        NEEDS_REVIEW
    )


def test_a_an_in_diff_rules_error_keeps_the_move_blocked() -> None:
    from app.services.adopted_checks import adopted_move
    from app.services.generation_result import BLOCKED

    assert adopted_move(BLOCKED, _rules("facts.mrp", "content.title"), None, TITLE_DIFF) == (
        BLOCKED
    )


def test_a_a_blocked_move_with_no_blocking_rules_item_stays_blocked() -> None:
    """A `blocked` move the Rules report did not cause is never relaxed."""
    from app.services.adopted_checks import adopted_move
    from app.services.generation_result import BLOCKED

    assert adopted_move(BLOCKED, CLEAN, None, TITLE_DIFF) == BLOCKED
    assert adopted_move(BLOCKED, None, None, TITLE_DIFF) == BLOCKED


def test_a_a_validated_move_with_a_dropped_adapter_error_waits_in_needs_review() -> None:
    from app.services.adopted_checks import adopted_move
    from app.services.generation_result import NEEDS_REVIEW, VALIDATED

    assert adopted_move(VALIDATED, CLEAN, _report("facts.mrp"), TITLE_DIFF) == NEEDS_REVIEW
    assert adopted_move(VALIDATED, CLEAN, CLEAN, TITLE_DIFF) == VALIDATED


# ---- T5: every text field shape the checks emit maps to the diff path its PATCH sends ----

TEXT_ROOTS = ("content.", "keywords.", "attributes.")


def _listing() -> Any:
    from tests.adapters.contract import sample_listing

    base = sample_listing()
    return base.model_copy(
        update={
            "keywords": base.keywords.model_copy(
                update={"search_terms": ["kurta", "cotton"], "hidden_terms": ["ethnic", "straight"]}
            ),
            "attributes": {**base.attributes, "material": "cotton"},
        }
    )


def _changed_at(listing: Any, path: str) -> Any:
    """`listing` with the value at the concrete slot `path` changed."""
    import re

    data = listing.model_dump(mode="json")
    match = re.fullmatch(r"(\w+)\.(\w+)(?:\[(\d+)\])?", path)
    assert match is not None, path
    root, key, index = match.group(1), match.group(2), match.group(3)
    holder = data[root]
    if index is not None:
        holder[key][int(index)] = holder[key][int(index)] + " changed"
    elif isinstance(holder[key], list):
        holder[key] = [*holder[key][:-1], holder[key][-1] + " changed"]
    else:
        holder[key] = f"{holder[key]} changed"
    return type(listing).model_validate(data)


def _emitted_paths(listing: Any) -> set[str]:
    """Every text field path the Rules Engine names an item by (`iter_slots` over each rule
    field, the joined keyword value's path, a template attribute's path)."""
    from app.services.rules_engine.text import iter_slots, submitted_keywords_slot

    fields = (
        "*",
        "content.title",
        "content.description",
        "content.bullets",
        "content.bullets[*]",
        "keywords.search_terms",
        "keywords.hidden_terms",
    )
    out = {
        path
        for field in fields
        for kind in ("text", "length")
        for path, _value in iter_slots(listing, field, kind=kind)
    }
    joined = submitted_keywords_slot(listing)
    assert joined is not None
    out.add(joined[0])
    out |= {f"attributes.{key}" for key in listing.attributes}
    return out


def test_t5_every_text_path_pattern_is_covered_below() -> None:
    """A new text path shape in the vocabulary must be added to the cases here."""
    from mkos_schemas.paths import FIELD_PATH_PATTERNS

    text = {p for p in FIELD_PATH_PATTERNS if p.startswith((r"^content", r"^keywords", r"^attr"))}
    assert text == {
        r"^content\.title$",
        r"^content\.bullets$",
        r"^content\.bullets\[[0-9]{1,3}\]$",
        r"^content\.description$",
        r"^keywords\.search_terms(\[[0-9]{1,3}\])?$",
        r"^keywords\.hidden_terms(\[[0-9]{1,3}\])?$",
        r"^attributes$",
        r"^attributes\.[a-z0-9_]{1,64}$",
    }


def test_t5_an_error_at_any_emitted_slot_blocks_the_patch_that_changes_it() -> None:
    from app.services.publish_rules import adopted_patch_paths, blocks_adopted

    listing = _listing()
    emitted = _emitted_paths(listing)
    assert {"content.bullets[0]", "keywords.search_terms[1]", "keywords.hidden_terms"} <= emitted
    for path in sorted(emitted):
        diff = frozenset(adopted_patch_paths(listing, _changed_at(listing, path)))
        assert diff, path
        assert blocks_adopted(path, diff), (path, diff)
        assert not blocks_adopted(path, frozenset()), path


@pytest.mark.parametrize("changed", ["keywords.search_terms", "keywords.hidden_terms"])
def test_t5_the_joined_keyword_item_blocks_when_either_list_changes(changed: str) -> None:
    """The joined value is reported on `keywords.search_terms` while the PATCH sends both lists
    as one marketplace value: a change of the hidden list alone still carries the error."""
    from app.services.publish_rules import blocks_adopted

    for field in ("keywords.search_terms", "keywords.hidden_terms[0]", "keywords.search_terms[2]"):
        assert blocks_adopted(field, frozenset({changed})), (field, changed)


def test_t5_each_shared_marketplace_attribute_blocks_on_any_of_its_text_paths() -> None:
    """The adapter widens a PATCH to every path feeding the same marketplace attribute
    (`_expand`), so an error on one feed blocks when any feed changes."""
    from app.adapters.amazon.mapping import reverse_index as amazon_index
    from app.adapters.flipkart.mapping import reverse_index as flipkart_index
    from app.db.seed_templates import seed_templates
    from app.services.publish_rules import blocks_adopted

    for seed in seed_templates():
        for index in (amazon_index(seed.template), flipkart_index(seed.template)):
            for name, feeds in index.items():
                text = [p for p in feeds if p.startswith(TEXT_ROOTS)]
                for error in text:
                    for sent in text:
                        assert blocks_adopted(error, frozenset({sent})), (name, error, sent)


def test_t5_unsent_and_whole_listing_shapes() -> None:
    from app.services.publish_rules import blocks_adopted

    everything = frozenset({"content.title", "content.bullets", "keywords.search_terms"})
    assert not blocks_adopted("facts.mrp", everything)
    assert not blocks_adopted("images[3]", everything)
    # fail closed: a bare `attributes` item and whole-listing items always block
    for field in ("attributes", "listing", "variants", "variants[SKU-1]"):
        assert blocks_adopted(field, frozenset()), field
