"""DOC 2.13 "couldn't fix this safely" and why: the seller's words for the stored reasons
(`fix_reasons`). The reasons come from the real checks (`fix_checks`, `fix_market`,
`health_fix_job`, `adapters.base`), so a reworded producer fails here."""

from __future__ import annotations

import copy
import json
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from app.adapters import base as adapter
from app.adapters.amazon import constants, schema_check
from app.adapters.base import ProductTypeSchema
from app.services.listing_health import fix_checks as fc
from app.services.listing_health.fix_reasons import (
    _FIXED,
    _GENERAL,
    CHECK_NAMES,
    field_name,
    seller_reasons,
)
from app.workers import fix_market, health_fix_job
from hypothesis import given
from hypothesis import strategies as st
from mkos_schemas.enums import Severity
from tests.unit.test_fix_safety_checks import _none, _report, _rules

KEY = "t03:title_missing_fit"
REPORT = {
    "issues": [
        {"issue_key": KEY, "recommendation": "Add the fit to the title"},
        {"issue_key": "a03:material_value", "recommendation": "Use an allowed material value."},
        {"issue_key": "t06:claim", "recommendation": "Fix what fails T06: content.title"},
    ]
}
RAW = re.compile(
    r"(?i:\bschemas?\b)|oneOf|\b[TSAKC]\d\d\b|\b[a-z]\d\d:|\w_\w|\b(content|attributes|keywords|facts|variants)[.\[]"
)


def say(check: Any, report: Any = REPORT) -> list[str]:
    raw = check if isinstance(check, dict) else check.model_dump(mode="json")
    [out] = seller_reasons([raw], report)
    assert (out["check"], out["outcome"]) == (raw["check"], raw["outcome"])
    assert not [r for r in out["reasons"] if RAW.search(r)]
    return list(out["reasons"])


def raw_check(name: str, *reasons: str, outcome: str = "failed") -> dict[str, Any]:
    return {"check": name, "outcome": outcome, "reasons": list(reasons)}


def test_an_issue_that_stays_reads_its_recommendation() -> None:
    still = _report({"T03": 40}, ((KEY, ("T03",), "medium"),))
    stays = fc.rescore_check(still, still, [KEY])
    assert say(stays) == ["The fix did not solve this: Add the fit to the title."]
    assert say(stays, None) == ["The fix did not solve this: Key details in the title."]
    unlisted = fc.rescore_check(_report({"T03": 40}), still, [KEY])
    assert say(unlisted) == ["The fix did not solve this: Add the fit to the title."]


def test_a_recommendation_with_a_code_in_it_reads_as_the_check() -> None:
    before = _report({"T06": 40}, (("t06:claim", ("T06",), "medium"),))
    assert say(fc.rescore_check(before, before, ["t06:claim"])) == [
        "The fix did not solve this: Title claims."
    ]


def test_a_check_not_measured_again_is_named() -> None:
    before = _report({"T03": 40, "S02": 40}, ((KEY, ("T03", "S02"), "medium"),))
    assert say(fc.rescore_check(before, _report({}), [KEY])) == [
        "Kuinn could not check this again, so it cannot confirm the fix: "
        "Key details in the title; Key details in the description."
    ]


def test_every_regression_reads_plainly() -> None:
    before = _report({"S04": 90, "T03": 40}, ((KEY, ("T03",), "low"),))
    after = _report(
        {"S04": 82, "T03": 40},
        ((KEY, ("T03",), "high"), ("a03:material_value", ("A03",), "medium")),
        gates=("T06",),
    )
    check = fc.regression_check(before, after, [], ["content.bullets[1]"], ["content.title"])
    assert say(check) == [
        "Uses and buying questions: the score went down by 8 points.",
        "This got worse after the fix: Add the fit to the title.",
        "A new problem showed up after the fix: Use an allowed material value.",
        "A must-pass check now fails: Title claims.",
        "Bullet point 2: the fix had to keep this as it was, but it changed.",
    ]


def test_the_rules_and_facts_check_names_the_field() -> None:
    check = fc.deterministic_check(
        _rules(("content.title", Severity.ERROR)),
        ["content.title", "attributes.fit_type"],
        critical={"fit_type"},
        claim_before=_none,
        claim_after=lambda path: "fit_type" if path == "content.title" else None,
    )
    assert say(check) == [
        "Title: Too long.",
        "Fit type: the fix changed an important product fact.",
        "Title: the new text says something about fit type that your product facts do not.",
    ]


@pytest.mark.parametrize(
    ("reason", "worded"),
    [
        (
            "attributes.fit_type: Required attribute fit_type is missing",
            "Fit type: Required attribute fit type is missing.",
        ),
        (
            "attributes.fabric: Amazon fabric_type (Fabric Type): is required."
            " Schema SHIRT version LA_x=.",
            "Fabric Type is required.",
        ),
        (
            "listing: Amazon color: the value is not one Amazon allows. Schema SHIRT version L=.",
            "Color: the value is not one Amazon allows.",
        ),
        (
            "The title is too long. Marketplace message: [90220] item_name invalid",
            "The title is too long.",
        ),
        ("content.title: bad value_code", "Title: this did not pass the check."),
        ("attributes.fabric: Off the Schema", "Fabric: this did not pass the check."),
        (
            "listing: The stored Amazon schema is for SHIRT, not KURTA; the listing was not checked"
            " against it.",
            "This listing: this did not pass the check.",
        ),
        ("The product type schema link was refused.", _GENERAL["marketplace"]),
        ("Error 90220", _GENERAL["marketplace"]),
        ("INVALID_VALUE", _GENERAL["marketplace"]),
    ],
)
def test_a_marketplace_message_keeps_its_plain_part(reason: str, worded: str) -> None:
    assert say(raw_check("marketplace", reason)) == [worded]


def _schema_says(schema: dict[str, Any] | None, attributes: dict[str, Any]) -> list[str]:
    """The real schema check's errors of an item, as `fix_market` stores them, in the seller's
    words. `schema` None: the stored definition was not prepared."""
    ref = ProductTypeSchema(
        definition_id=uuid.uuid4(),
        product_type="SHIRT",
        product_type_version="LA_x=",
        requirements="LISTING",
        enforced=True,
        digest=b"d" * 32,
        validator=None if schema is None else schema_check.compile_schema(schema),
    )
    index = {"fabric_type": ("attributes.fabric",)}
    found = schema_check.check_item(attributes, ref, index)
    assert found
    return say(raw_check("marketplace", *(f"{e.field}: {e.message}" for e in found)))


def test_a_schema_rule_the_check_has_no_words_for_reads_plainly() -> None:
    one_of = {"oneOf": [{"type": "string"}, {"type": "string", "minLength": 1}]}
    for title, name in (({"title": "Fabric Type"}, "Fabric Type"), ({}, "Fabric type")):
        schema = {"properties": {"fabric_type": {**title, **one_of}}}
        said = _schema_says(schema, {"fabric_type": "Cotton"})
        assert said == [f"{name}: Amazon does not accept this value."]
    # a rule over the whole item names no attribute
    whole = {"not": {"required": ["fabric_type"]}}
    assert _schema_says(whole, {"fabric_type": "Cotton"}) == [
        "This listing: Amazon does not accept these details."
    ]


def test_a_schema_that_cannot_be_used_says_nothing_was_checked() -> None:
    said = "Kuinn did not have the marketplace's format rules, so it could not check them."
    assert _schema_says(None, {}) == [said]  # not prepared
    assert _schema_says({"type": 7}, {}) == [said]  # did not compile
    before = f"{fix_market.PRE_EXISTING}: listing: The stored Amazon schema for SHIRT could not"
    reason = f"{before} be used (not prepared). Schema SHIRT version LA_x=."
    assert say(raw_check("marketplace", reason, outcome="not_validated")) == [
        f"Already there before this fix. {said}"
    ]


@pytest.mark.parametrize(
    ("extra", "said"),
    [
        (1, "1 more problem with Amazon's format."),
        (3, "3 more problems with Amazon's format."),
    ],
)
def test_the_errors_over_the_limit_read_as_a_count(
    monkeypatch: pytest.MonkeyPatch, extra: int, said: str
) -> None:
    monkeypatch.setattr(constants, "MAX_SCHEMA_ERRORS", 2)
    schema = {"required": [f"detail{n}" for n in range(2 + extra)]}
    assert _schema_says(schema, {})[-1] == said


def test_a_long_message_is_cut_with_a_mark() -> None:
    [said] = say(raw_check("marketplace", "Too long " * 60))
    assert len(said) == 300 and said.endswith("…")


def test_an_unmeasured_check_with_no_name_reads_generally() -> None:
    reason = f"{KEY}: Z09 could not be measured again, so the fix is not verified."
    assert say(raw_check("rescore", reason)) == [_GENERAL["rescore"]]


def test_a_problem_the_listing_already_had_says_so() -> None:
    reason = f"{fix_market.PRE_EXISTING}: variants[SKU-1].facts.identifier: No barcode."
    assert say(raw_check("marketplace", reason, outcome="not_validated")) == [
        "Already there before this fix. Identifier: No barcode."
    ]


@pytest.mark.parametrize("name", ["deterministic", "rescore", "regression", "a_new_check"])
@pytest.mark.parametrize("outcome", ["failed", "unavailable", "passed"])
def test_unknown_shapes_read_as_one_general_sentence(name: str, outcome: str) -> None:
    odd = ("zz: k91 went odd", "Z09 dropped by 9 points.", "t: no", "SOME_CODE")
    [said] = say(raw_check(name, *odd, outcome=outcome))
    assert said[0].isupper() and said.endswith(".") and "odd" not in said


def test_a_marketplace_code_reads_as_one_general_sentence() -> None:
    odd = ("SOME_CODE", "item_name is off", "T09_X")
    assert say(raw_check("marketplace", *odd)) == [_GENERAL["marketplace"]]
    assert say(raw_check("marketplace", *odd, outcome="not_validated")) == [
        "The marketplace did not test this fix."
    ]


def test_a_check_that_failed_without_a_reason_reads_plainly() -> None:
    for name, general in _GENERAL.items():
        assert say(fc.failed(name, [])) == [general]  # type: ignore[arg-type]


OLD_NO_CHANGE = "Kuinn found nothing to change."  # stored by fixes before engine 0.14.0


@pytest.mark.parametrize("stored", [OLD_NO_CHANGE, health_fix_job.NO_CHANGE])
def test_no_change_says_what_to_do_next(stored: str) -> None:
    """The engine also sends no change when it held its text back, so "nothing to change" is untrue."""
    [said] = say(fc.failed("deterministic", [stored]))
    assert said == health_fix_job.NO_CHANGE and "Review" in said and "scan again" in said


def test_every_fixed_sentence_the_checks_store_is_known() -> None:
    stored = [
        health_fix_job.NO_CHANGE,
        OLD_NO_CHANGE,
        health_fix_job.OFF_CONTRACT,
        health_fix_job.OVER_CAP,
        health_fix_job.REPEATED,
        *fc.unavailable_rescore().reasons,
        fix_market.NO_DRY_RUN,
        fix_market.NO_ACCOUNT,
        fix_market.COULD_NOT_RUN,
        fix_market.DRY_RUN_OFF,
        fix_market.PUBLISH_PAUSED,
        fix_market.DRY_RUN_STOPPED,
        adapter.NO_DRY_RUN,
        adapter.DRY_RUN_OFF,
        adapter.DRY_RUN_FAILED,
        adapter.DRY_RUN_INVALID,
        adapter.DRY_RUN_UNREAD,
        adapter.DRY_RUN_APPLIED,
        adapter.SCHEMA_NOT_CHECKED,
        adapter.UNMAPPABLE,
        adapter.SNAPSHOT_REFUSED,
    ]
    assert set(stored) == set(_FIXED)
    assert not [s for s in _FIXED.values() if "dry run" in s or "schema" in s or RAW.search(s)]


def test_every_seeded_check_has_a_name() -> None:
    seed = Path(fc.__file__).parents[2] / "db" / "seed_data" / "evaluation_checks.json"
    ids = {c["check_id"] for s in json.loads(seed.read_text())["sets"] for c in s["checks"]}
    assert ids == set(CHECK_NAMES)
    assert len(set(CHECK_NAMES.values())) == len(CHECK_NAMES)


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("content.title", "Title"),
        ("content.bullets", "Bullet points"),
        ("content.bullets[0]", "Bullet point 1"),
        ("keywords.search_terms[3]", "Search terms"),
        ("attributes.fit_type", "Fit type"),
        ("images[0]", "Image 1"),
        ("facts.brand_name", "Brand name"),
        ("brand.voice", "Voice"),
        ("attributes", "Product attributes"),
        ("variants[SKU-1]", "Product variants"),
        ("listing", "This listing"),
        ("request", None),
        ("t03:title_missing_fit", None),
    ],
)
def test_a_field_path_reads_as_its_name(path: str, name: str | None) -> None:
    assert field_name(path) == name


@pytest.mark.parametrize("report", [None, [], {}, {"issues": None}, {"issues": ["x", {}]}])
def test_a_missing_or_odd_report_never_fails_the_read(report: Any) -> None:
    reason = f"{KEY}: the fix did not resolve or improve the issue."
    assert say(raw_check("rescore", reason), report) == [
        "The fix did not solve this: Key details in the title."
    ]


_JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=40),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=8), inner),
    max_leaves=12,
)
_ODD_PATHS = ["images[0].url", "images[x]", "variants[0]", "variants[1].", "content.bullets[9]"]
_ODD_PATHS += ["attributes.", "keywords.x[", "facts.", "brand.", "listing", "t03:", "T99"]
_REASON = st.one_of(
    st.text(max_size=120),
    st.builds(
        "{}{}: {}".format,
        st.sampled_from(["", "Already on the listing, not changed by this fix: "]),
        st.sampled_from(_ODD_PATHS),
        st.text(max_size=60),
    ),
)


@given(
    checks=st.lists(
        st.one_of(
            _JSON,
            st.fixed_dictionaries(
                {
                    "check": st.sampled_from(
                        ["deterministic", "marketplace", "rescore", "regression", "new", None]
                    ),
                    "outcome": st.sampled_from(["passed", "failed", "unavailable", "odd", None]),
                    "reasons": st.one_of(_JSON, st.lists(_REASON, max_size=4)),
                }
            ),
        ),
        max_size=5,
    ),
    report=_JSON,
)
def test_any_stored_value_reads_as_sentences_and_never_fails(checks: Any, report: Any) -> None:
    out = seller_reasons(checks, report)
    assert len(out) == len(checks)
    for one in out:
        assert all(isinstance(r, str) and r for r in one["reasons"])


def test_a_reason_the_wording_cannot_read_gets_the_general_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.listing_health import fix_reasons

    def boom(*_a: Any) -> str:
        raise ValueError("odd")

    monkeypatch.setattr(fix_reasons, "_worded", boom)
    assert say(raw_check("rescore", "anything")) == ["Kuinn could not confirm that the fix helped."]


def test_the_stored_checks_are_not_changed() -> None:
    stored = [raw_check("rescore", f"{KEY}: the issue is still there.")]
    kept = copy.deepcopy(stored)
    assert seller_reasons(stored, REPORT) != stored
    assert stored == kept
