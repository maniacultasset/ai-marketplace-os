"""Tech-lead doc v1.1 2.13: the four safety checks of a proposed fix (`fix_checks`), pure.

The reports are stand-ins with the fields `report_fields` reads (checks with scores, issues,
hard gates), so each rule is pinned without the whole `HealthReport` validator chain.
"""

from __future__ import annotations

import types
from typing import Any

import pytest
from app.services.listing_health import fix_checks as fc
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.health import FIX_CHECK_ORDER, FixValidation


def _report(
    scores: dict[str, int],
    issues: tuple[tuple[str, tuple[str, ...], str], ...] = (),
    gates: tuple[str, ...] = (),
) -> Any:
    checks = [types.SimpleNamespace(id=k, score=v) for k, v in scores.items()]
    return types.SimpleNamespace(
        dimensions=[types.SimpleNamespace(checks=checks)],
        issues=[
            types.SimpleNamespace(issue_key=k, check_ids=list(c), severity=s) for k, c, s in issues
        ],
        hard_gates=list(gates),
        keywords=None,
    )


def _rules(*items: tuple[str, Severity]) -> ErrorReport:
    errors = [
        ErrorItem(
            field=f,
            error_code=ErrorCode.VALIDATION_FAILED,
            message="Too long.",
            severity=s,
            source=ErrorSource.SCHEMA,
            retryable=False,
        )
        for f, s in items
    ]
    blocking = any(s is Severity.ERROR for _f, s in items)
    return ErrorReport(
        status="failed" if blocking else "passed",
        error_code=ErrorCode.VALIDATION_FAILED if blocking else None,
        errors=errors,
    )


def _none(_path: str) -> str | None:
    return None


# ---- 1. deterministic ----


def test_deterministic_passes_a_clean_change() -> None:
    check = fc.deterministic_check(
        _rules(), ["content.title"], critical={"fabric"}, claim_before=_none, claim_after=_none
    )
    assert check.outcome == "passed"


def test_an_error_on_a_changed_path_fails() -> None:
    check = fc.deterministic_check(
        _rules(("content.title", Severity.ERROR)),
        ["content.title"],
        critical=set(),
        claim_before=_none,
        claim_after=_none,
    )
    assert check.outcome == "failed" and check.reasons[0].startswith("content.title")


def test_an_error_elsewhere_or_a_warning_does_not_fail() -> None:
    check = fc.deterministic_check(
        _rules(("content.description", Severity.ERROR), ("content.title", Severity.WARNING)),
        ["content.title"],
        critical=set(),
        claim_before=_none,
        claim_after=_none,
    )
    assert check.outcome == "passed"


def test_a_changed_critical_fact_fails() -> None:
    check = fc.deterministic_check(
        _rules(),
        ["attributes.fabric"],
        critical={"fabric"},
        claim_before=_none,
        claim_after=_none,
    )
    assert check.outcome == "failed" and "critical" in check.reasons[0]


def test_a_new_unbacked_claim_fails_but_an_old_one_does_not() -> None:
    claims = {"content.title": "fabric"}
    new = fc.deterministic_check(
        _rules(), ["content.title"], critical=set(), claim_before=_none, claim_after=claims.get
    )
    old = fc.deterministic_check(
        _rules(),
        ["content.title"],
        critical=set(),
        claim_before=claims.get,
        claim_after=claims.get,
    )
    assert new.outcome == "failed" and "fabric" in new.reasons[0]
    assert old.outcome == "passed"  # the fix did not introduce it


# ---- 3. re-score ----


def test_a_resolved_issue_passes() -> None:
    before = _report({"T03": 40}, (("t:1", ("T03",), "medium"),))
    after = _report({"T03": 90})
    assert fc.rescore_check(before, after, ["t:1"]).outcome == "passed"


def test_an_improved_issue_passes() -> None:
    before = _report({"T03": 40}, (("t:1", ("T03",), "medium"),))
    after = _report({"T03": 60}, (("t:1", ("T03",), "medium"),))
    assert fc.rescore_check(before, after, ["t:1"]).outcome == "passed"


def test_a_milder_issue_passes() -> None:
    before = _report({}, (("t:1", ("T03",), "high"),))
    after = _report({}, (("t:1", ("T03",), "low"),))
    assert fc.rescore_check(before, after, ["t:1"]).outcome == "passed"


@pytest.mark.parametrize("after_scores", [{}, {"T03": None}, {"T05": 90}])
def test_a_targeted_check_not_measured_again_is_not_verified(after_scores: dict[str, Any]) -> None:
    """A judge that timed out (no_data) or a check left out raises no issue, so the issue only
    looks resolved: the fix is not verified, never passed."""
    before = _report({"T03": 40}, (("t:1", ("T03",), "medium"),))
    after = _report(after_scores)
    check = fc.rescore_check(before, after, ["t:1"])
    assert check.outcome == "failed"
    assert check.reasons == ["t:1: T03 could not be measured again, so the fix is not verified."]


@pytest.mark.parametrize("after_score", [40, 30])
def test_an_unchanged_or_worse_issue_fails(after_score: int) -> None:
    before = _report({"T03": 40}, (("t:1", ("T03",), "medium"),))
    after = _report({"T03": after_score}, (("t:1", ("T03",), "medium"),))
    check = fc.rescore_check(before, after, ["t:1"])
    assert check.outcome == "failed" and check.reasons[0].startswith("t:1")


# ---- 4. regression ----


def _regression(
    before: Any,
    after: Any,
    paths: tuple[str, ...] = ("content.title",),
    targets: tuple[str, ...] = ("content.title",),
) -> Any:
    return fc.regression_check(before, after, ["t:1"], list(paths), list(targets))


BEFORE = _report({"T03": 40, "S01": 80}, (("t:1", ("T03",), "medium"),))


def test_no_regression_passes() -> None:
    assert _regression(BEFORE, _report({"T03": 90, "S01": 75})).outcome == "passed"  # -5 is ok


def test_another_check_dropping_more_than_5_fails() -> None:
    check = _regression(BEFORE, _report({"T03": 90, "S01": 74}))
    assert check.outcome == "failed" and check.reasons == ["S01 dropped by 6 points."]


def test_the_targeted_check_may_move_freely() -> None:
    assert _regression(BEFORE, _report({"T03": 10, "S01": 80})).outcome == "passed"


@pytest.mark.parametrize(("severity", "outcome"), [("medium", "failed"), ("low", "passed")])
def test_a_new_medium_or_worse_issue_fails(severity: str, outcome: str) -> None:
    after = _report({"T03": 90, "S01": 80}, (("s:9", ("S01",), severity),))
    assert _regression(BEFORE, after).outcome == outcome


@pytest.mark.parametrize(
    ("was", "now", "outcome"),
    [("low", "medium", "failed"), ("medium", "high", "failed"), ("high", "medium", "passed")],
)
def test_an_untargeted_issue_that_worsens_to_medium_or_worse_fails(
    was: str, now: str, outcome: str
) -> None:
    before = _report({"T03": 40, "S01": 80}, (("t:1", ("T03",), "medium"), ("s:9", ("S01",), was)))
    after = _report({"T03": 90, "S01": 80}, (("s:9", ("S01",), now),))
    check = _regression(before, after)
    assert check.outcome == outcome
    if outcome == "failed":
        assert check.reasons == [f"s:9: an issue the fix did not target got worse ({now})."]


def test_a_targeted_issue_that_stays_is_the_rescore_checks_call() -> None:
    before = _report({"T03": 40, "S01": 80}, (("t:1", ("T03",), "low"),))
    after = _report({"T03": 90, "S01": 80}, (("t:1", ("T03",), "medium"),))
    assert _regression(before, after).outcome == "passed"


# T06 with S07 is one issue; when one clears, the other is listed on its own key
PAIR = ("wrong_fact", ("S07", "T06"), "high")


def _regrouped(
    now: int = 40, severity: str = "high", was: str = "high", checks: tuple[str, ...] = ("T06",)
) -> Any:
    before = _report(
        {"T03": 40, "T06": 40, "S07": 0, "S01": 60},
        (("t:1", ("T03",), "medium"), (PAIR[0], PAIR[1], was)),
    )
    after = _report(
        {"T03": 90, "T06": now, "S07": 100, "S01": 60}, (("t06:fail", checks, severity),)
    )
    return _regression(before, after)


@pytest.mark.parametrize("now", [40, 60])
def test_an_old_problem_on_a_new_key_is_not_a_new_issue(now: int) -> None:
    assert _regrouped(now).reasons == []


@pytest.mark.parametrize("targeted", [True, False])
def test_a_check_lifted_from_fail_to_warn_is_not_a_new_issue(targeted: bool) -> None:
    """A single check's key holds its status (`t01:fail`, then `t01:warn`), so an improvement
    changes the key too. The re-score calls it improved; the regression check must agree."""
    before = _report({"T01": 20, "T03": 40}, (("t01:fail", ("T01",), "high"),))
    after = _report({"T01": 60, "T03": 90}, (("t01:warn", ("T01",), "medium"),))
    keys, paths = ["t01:fail"] if targeted else [], ["content.title"]
    assert fc.rescore_check(before, after, keys).outcome == "passed"
    assert fc.regression_check(before, after, keys, paths, paths).reasons == []


def test_an_old_problem_that_fell_at_all_is_a_new_issue() -> None:
    assert _regrouped(39).reasons == ["t06:fail: a new high issue."]  # within the 5 point limit


def test_an_old_problem_now_more_severe_is_a_new_issue() -> None:
    assert _regrouped(severity="high", was="medium").reasons == ["t06:fail: a new high issue."]


def test_an_issue_with_a_check_no_issue_named_before_is_new() -> None:
    assert _regrouped(checks=("S01", "T06")).reasons == ["t06:fail: a new high issue."]


def test_a_targeted_group_whose_other_check_fell_is_still_refused() -> None:
    """The re-score reads the group's key as gone, and the drop rule skips a targeted check."""
    before = _report({"S07": 0, "T06": 40}, (PAIR,))
    after = _report({"S07": 100, "T06": 30}, (("t06:fail", ("T06",), "high"),))
    paths = ["content.title", "content.description"]
    assert fc.rescore_check(before, after, ["wrong_fact"]).outcome == "passed"
    check = fc.regression_check(before, after, ["wrong_fact"], paths, paths)
    assert check.reasons == ["t06:fail: a new high issue."]


def test_a_new_hard_gate_fails() -> None:
    check = _regression(BEFORE, _report({"T03": 90, "S01": 80}, gates=("C01",)))
    assert check.outcome == "failed" and "C01" in check.reasons[0]


def test_a_preserved_field_changed_fails() -> None:
    check = _regression(
        BEFORE, _report({"T03": 90, "S01": 80}), paths=("content.title", "content.description")
    )
    assert check.outcome == "failed" and check.reasons[0].startswith("content.description")


def test_a_list_target_covers_its_items() -> None:
    check = _regression(
        BEFORE,
        _report({"T03": 90, "S01": 80}),
        paths=("content.bullets[1]",),
        targets=("content.bullets",),
    )
    assert check.outcome == "passed"


# ---- the FixValidation of a round ----


def test_a_full_pass_is_a_valid_passing_fix_validation() -> None:
    validation = fc.validation_of(
        [
            fc.passed("deterministic"),
            fc.passed("marketplace"),
            fc.passed("rescore"),
            fc.passed("regression"),
        ]
    )
    assert validation.passed
    assert FixValidation.model_validate(validation.model_dump(mode="json")) == validation


def test_not_marketplace_validated_still_passes() -> None:
    from mkos_schemas.health import FixCheck

    market = FixCheck(check="marketplace", outcome="not_validated", reasons=["no dry run"])
    validation = fc.validation_of(
        [fc.passed("deterministic"), market, fc.passed("rescore"), fc.passed("regression")]
    )
    assert validation.passed and validation.checks[1].outcome == "not_validated"


def test_a_stop_marks_the_rest_not_run() -> None:
    validation = fc.validation_of([fc.passed("deterministic"), fc.failed("marketplace", ["x"])])
    assert not validation.passed
    assert tuple(c.check for c in validation.checks) == FIX_CHECK_ORDER
    assert [c.outcome for c in validation.checks] == ["passed", "failed", "not_run", "not_run"]
    assert fc.failure_reasons(validation) == ["x"]


def test_an_unavailable_rescore_stops_the_fix() -> None:
    validation = fc.validation_of(
        [fc.passed("deterministic"), fc.passed("marketplace"), fc.unavailable_rescore()]
    )
    assert not validation.passed and validation.checks[2].outcome == "unavailable"
    assert validation.model_dump(mode="json")["passed"] is False  # the 0046 CHECK's boolean


def test_a_failed_check_always_says_why() -> None:
    assert fc.failed("regression", []).reasons == ["The regression check failed."]


def test_reasons_are_capped_and_deduplicated() -> None:
    check = fc.failed("deterministic", ["a" * 400, "a" * 400, *[str(i) for i in range(30)]])
    assert len(check.reasons) == fc.MAX_REASONS and len(check.reasons[0]) == fc.REASON_MAX


def test_the_round_cap_is_the_first_try_and_two_retries() -> None:
    assert fc.MAX_FIX_ROUNDS == 3 and fc.REGRESSION_DROP_POINTS == 5


# ---- 4. regression: a judge's score noise on copy the fix left alone ----

JUDGES = {
    "K03": ("title",),  # as if only the title were declared: the search terms never are
    "T05": ("title",),
    "S01": ("description", "bullets"),
    "T04": ("title", "keyword_clusters"),
}


def _judged(
    check_id: str,
    found: tuple[tuple[str | None, bool], ...],
    severity: str | None = None,
    score: int = 80,
) -> tuple[Any, Any]:
    """Before and after reports where only `check_id` fell, 100 to `score`, with these findings."""
    before = _report({"T03": 40, check_id: 100}, (("t:1", ("T03",), "medium"),))
    issues = () if severity is None else ((f"{check_id}:new", (check_id,), severity),)
    after = _report({"T03": 90, check_id: score}, issues)
    for check in after.dimensions[0].checks:
        check.evidence = [
            types.SimpleNamespace(field_path=f, penalised=p)
            for f, p in (found if check.id == check_id else ())
        ]
    return before, after


def _description_fix(before: Any, after: Any, *paths: str, judges: Any = JUDGES) -> Any:
    changed = list(paths or ("content.description",))
    return fc.regression_check(before, after, ["t:1"], changed, changed, judges=judges)


@pytest.mark.parametrize("severity", [None, "high"])
def test_a_title_judge_falling_on_an_unchanged_title_is_not_a_regression(
    severity: str | None,
) -> None:
    before, after = _judged("T05", (("content.title", True),), severity)
    assert _description_fix(before, after).outcome == "passed"
    assert _description_fix(before, after, judges=None).outcome == "failed"  # the guard


@pytest.mark.parametrize(
    ("check_id", "found", "paths"),
    [
        # the title check faults the new description
        ("T05", (("content.description", True),), ("content.description",)),
        ("T05", (("content.title", True), ("content.description", True)), ("content.description",)),
        ("T05", ((None, True),), ("content.description",)),  # no field named
        ("T05", (), ("content.description",)),  # no finding to explain the drop
        ("T05", (("content.description", False),), ("content.description",)),  # none penalised
        ("T05", (("content.title", True),), ("content.title",)),  # the title is what changed
        ("T05", (("content.title", True),), ("content.description", "attributes.fit")),
        ("S01", (("content.bullets[1]", True),), ("content.description",)),  # an input changed
        ("S01", (("content.description", True),), ("content.bullets[0]",)),
        ("T04", (("content.title", True),), ("content.description",)),  # reads the keywords too
        ("T01", (("content.title", True),), ("content.description",)),  # not declared a judge
        # K03 judges the search terms too, though its row does not declare them
        ("K03", (("content.title", True),), ("keywords.search_terms",)),
        ("K03", (("content.title", True),), ("keywords.hidden_terms",)),
    ],
)
def test_a_drop_the_fix_may_have_caused_still_fails(
    check_id: str, found: tuple[tuple[str | None, bool], ...], paths: tuple[str, ...]
) -> None:
    before, after = _judged(check_id, found, "medium")
    check = _description_fix(before, after, *paths)
    assert check.outcome == "failed"
    assert check.reasons[0] == f"{check_id} dropped by 20 points."


def test_a_title_judge_that_reads_the_keywords_is_noise_only_when_they_are_the_same() -> None:
    """T04 gave an unchanged title 100, then 80, after a new description (a recorded draft)."""
    before, after = _judged("T04", (("content.title", True),))
    before.keywords = after.keywords = {"clusters": ["t-shirt"]}
    assert _description_fix(before, after).outcome == "passed"
    assert _description_fix(before, after, "content.title").outcome == "failed"
    assert _description_fix(before, after, "attributes.fit").outcome == "failed"
    after.keywords = {"clusters": ["kurta"]}
    assert _description_fix(before, after).outcome == "failed"
    before.keywords = after.keywords = None  # nothing shows that they are the same
    assert _description_fix(before, after).outcome == "failed"


def test_a_new_hard_gate_is_never_noise() -> None:
    before, after = _judged("T05", (("content.title", True),))
    after.hard_gates = ["T05"]
    assert _description_fix(before, after).reasons == ["T05: a new hard gate."]


def test_a_fall_of_more_than_one_finding_is_never_noise() -> None:
    """The new description contradicts the title and the judge blames the unchanged title."""
    before, after = _judged("T05", (("content.title", True),), "high", score=79)
    assert _description_fix(before, after).reasons == [
        "T05 dropped by 21 points.",
        "T05:new: a new high issue.",
    ]


def test_a_check_with_no_score_before_is_never_noise() -> None:
    before, after = _judged("T05", (("content.title", True),), "medium")
    del before.dimensions[0].checks[1]
    assert _description_fix(before, after).reasons == ["T05:new: a new medium issue."]


@pytest.mark.parametrize(
    "restored", ["attributes.sleeve", "content.title", "keywords.hidden_terms"]
)
def test_published_text_put_back_counts_as_changed(restored: str) -> None:
    before, after = _judged("T05", (("content.title", True),))
    paths = ["content.description"]
    check = fc.regression_check(
        before, after, ["t:1"], paths, paths, judges=JUDGES, restored=[restored]
    )
    assert check.reasons == ["T05 dropped by 20 points."]  # and the path itself is no complaint
