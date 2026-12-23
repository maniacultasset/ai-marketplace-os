"""DOC 2.13: a rollback puts back the text a sent fix replaced. Pure: its changes and refusals
(`fix_rollback.rollback_changes`), its last two safety checks (`fix_checks.rollback_checks`), the
seller's words for them, and the job payload that names it."""

from __future__ import annotations

import json
import types
import uuid
from pathlib import Path
from typing import Any

import pytest
from app.services.listing_health import fix_checks as fc
from app.services.listing_health.fix_reasons import seller_reasons
from app.services.listing_health.fix_rollback import (
    RollbackRefusedError,
    rollback_changes,
)
from app.workers.payloads import HealthFixPayload, dump
from mkos_schemas.codes import ErrorCode
from mkos_schemas.listing import CanonicalListing
from pydantic import ValidationError

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"
BEFORE = CanonicalListing.model_validate(
    json.loads((FIXTURES / "CanonicalListing.json").read_text("utf-8"))
)
TITLE, DESCRIPTION = "content.title", "content.description"


def _with(listing: CanonicalListing = BEFORE, **content: Any) -> CanonicalListing:
    return listing.model_copy(update={"content": listing.content.model_copy(update=content)})


AFTER = _with(title="The title the fix wrote")


def _refused(*args: Any, **kwargs: Any) -> RollbackRefusedError:
    with pytest.raises(RollbackRefusedError) as caught:
        rollback_changes(*args, **kwargs)
    assert caught.value.code is ErrorCode.INVALID_STATUS_TRANSITION
    assert caught.value.loc == ("fix", caught.value.cause)
    return caught.value


# ---- the changes ----


def test_every_field_the_fix_changed_gets_its_earlier_text() -> None:
    after = _with(AFTER, description="The description the fix wrote.")
    changes = rollback_changes(after, BEFORE, after, (TITLE, DESCRIPTION))
    assert [(c.field_path, c.before, c.after) for c in changes] == [
        (TITLE, after.content.title, BEFORE.content.title),
        (DESCRIPTION, after.content.description, BEFORE.content.description),
    ]


def test_an_edit_of_another_field_stays() -> None:
    base = _with(AFTER, description="The seller's own words, later.")
    (change,) = rollback_changes(base, BEFORE, AFTER, (TITLE,))
    assert change.field_path == TITLE


def test_a_field_edited_since_is_never_overwritten() -> None:
    base = _with(AFTER, title="The seller's own title, later")
    refused = _refused(base, BEFORE, AFTER, (TITLE,))
    assert refused.cause == "text_changed"
    assert refused.message == (
        "Changed again after this fix: Title. Kuinn does not replace newer text."
    )


def test_the_same_text_again_has_nothing_to_put_back() -> None:
    assert _refused(BEFORE, BEFORE, AFTER, (TITLE,)).cause == "already_back"


def test_a_field_that_was_empty_has_no_earlier_text() -> None:
    before = BEFORE.model_copy(update={"attributes": {}})
    after = BEFORE.model_copy(update={"attributes": {"fit_type": "straight"}})
    refused = _refused(after, before, after, ("attributes.fit_type",))
    assert refused.cause == "was_empty" and "Fit type" in refused.message


def test_a_locked_field_refuses_the_whole_rollback() -> None:
    after = _with(AFTER, description="The description the fix wrote.")
    refused = _refused(after, BEFORE, after, (TITLE, DESCRIPTION), locked=(TITLE,))
    assert refused.cause == "locked"
    assert refused.message == "Locked now: Title. Unlock it first."


def test_a_blank_text_is_no_earlier_text() -> None:
    before, after = _with(description=""), _with(description="The description the fix wrote.")
    assert _refused(after, before, after, (DESCRIPTION,)).cause == "was_empty"


# ---- checks 3 and 4 ----


def _report(
    scores: dict[str, int | None],
    issues: tuple[tuple[str, tuple[str, ...], str], ...] = (),
    gates: tuple[str, ...] = (),
    quality: str | None = None,
) -> Any:
    checks = [
        types.SimpleNamespace(
            id=k, score=v, result="no_data" if v is None else "score", evidence=[]
        )
        for k, v in scores.items()
    ]
    return types.SimpleNamespace(
        dimensions=[types.SimpleNamespace(checks=checks)],
        issues=[
            types.SimpleNamespace(
                issue_key=k, check_ids=list(c), severity=s, recommendation="", fix=None
            )
            for k, c, s in issues
        ],
        hard_gates=list(gates),
        content_quality=types.SimpleNamespace(score=quality),
    )


def _checks(earlier: Any, current: Any, after: Any, paths: tuple[str, ...] = (TITLE,)) -> Any:
    return fc.rollback_checks(earlier, current, after, paths, [TITLE])


def _words(check: Any) -> list[str]:
    return list(seller_reasons([check.model_dump(mode="json")])[0]["reasons"])


WEAK = (("t03:warn", ("T03",), "medium"),)


def test_the_problem_the_earlier_text_had_comes_back_and_is_recorded() -> None:
    earlier = _report({"T03": 40}, WEAK, quality="70.0")
    current = _report({"T03": 90}, quality="82.5")
    rescore, regression = _checks(earlier, current, earlier)
    assert (rescore.outcome, regression.outcome) == ("passed", "passed")
    assert _words(regression) == [
        "The health score goes down from 82.5 to 70.0.",
        "Key details in the title: the score went down by 50 points.",
        "The earlier text has this problem: Key details in the title.",
    ]
    # the checks of a normal fix are as strict as before
    assert fc.regression_check(current, earlier, [], [TITLE], [TITLE]).outcome == "failed"


def test_the_same_problem_scored_a_little_worse_is_still_the_old_one() -> None:
    """An issue's key holds how badly the check failed: `t03:warn` then, `t03:fail` now."""
    after = _report({"T03": 30}, (("t03:fail", ("T03",), "high"),))
    _, regression = _checks(_report({"T03": 60}, WEAK), _report({"T03": 90}), after)
    assert regression.outcome == "passed"


def test_a_problem_the_earlier_text_did_not_have_refuses() -> None:
    after = _report({"T03": 40, "A03": 20}, (*WEAK, ("a03:value", ("A03",), "medium")))
    earlier = _report({"T03": 40, "A03": 90}, WEAK)
    _, regression = _checks(earlier, _report({"T03": 90, "A03": 90}), after)
    assert regression.outcome == "failed"
    assert [r for r in regression.reasons if "new" in r] == ["a03:value: a new medium issue."]


def test_a_low_problem_then_that_is_medium_now_refuses() -> None:
    earlier = _report({"T03": 80}, (("t03:warn", ("T03",), "low"),))
    _, regression = _checks(earlier, _report({"T03": 90}), _report({"T03": 40}, WEAK))
    assert regression.outcome == "failed"


def test_a_problem_that_is_there_today_is_not_the_rollbacks() -> None:
    today = _report({"T03": 90, "S04": 40}, (("s04:warn", ("S04",), "medium"),))
    _, regression = _checks(_report({"T03": 90, "S04": 90}), today, today)
    assert (regression.outcome, regression.reasons) == ("passed", [])


def test_a_problem_that_gets_worse_than_today_refuses_unless_the_earlier_text_had_it() -> None:
    current = _report({"T03": 80}, (("t03:x", ("T03",), "low"),))
    after = _report({"T03": 40}, (("t03:x", ("T03",), "high"),))
    assert _checks(_report({"T03": 90}), current, after)[1].outcome == "failed"
    assert _checks(_report({"T03": 40}, WEAK), current, after)[1].outcome == "passed"


@pytest.mark.parametrize(("then", "outcome"), [(("T06",), "passed"), ((), "failed")])
def test_a_hard_gate_refuses_unless_the_earlier_text_failed_it(
    then: tuple[str, ...], outcome: str
) -> None:
    earlier = _report({"T06": 0}, gates=then)
    _, regression = _checks(earlier, _report({"T06": 90}), _report({"T06": 0}, gates=("T06",)))
    assert regression.outcome == outcome
    if then:
        assert _words(regression)[-1] == (
            "The earlier text does not pass this must-pass check: Title claims."
        )


def test_a_changed_field_outside_the_rollback_refuses() -> None:
    same = _report({"T03": 90})
    assert _checks(same, same, same, (TITLE, DESCRIPTION))[1].outcome == "failed"


@pytest.mark.parametrize("scored_in", ["earlier", "current"])
def test_a_check_that_could_not_be_measured_stops_it(scored_in: str) -> None:
    known, unknown = _report({"T03": 90, "S04": 80}), _report({"T03": 90, "S04": None})
    earlier, current = (known, unknown) if scored_in == "earlier" else (unknown, known)
    (rescore,) = _checks(earlier, current, unknown)
    assert (rescore.check, rescore.outcome) == ("rescore", "failed")
    assert _words(rescore) == [
        "Kuinn could not check this on the earlier text: Uses and buying questions."
    ]


def test_a_check_that_does_not_apply_or_was_retired_stops_nothing() -> None:
    after = _report({"T03": 90, "C01": None})
    after.dimensions[0].checks[1].result = "not_applicable"  # a draft has no live status
    earlier = _report({"T03": 90, "C01": 100, "K09": 50})  # K09: no longer a check
    rescore, regression = _checks(earlier, _report({"T03": 90, "C01": 100}), after)
    assert (rescore.outcome, regression.outcome) == ("passed", "passed")


# ---- the payload ----


def _payload(**extra: Any) -> dict[str, Any]:
    ids = {k: str(uuid.uuid4()) for k in ("listing_id", "base_version_id", "fix_id", "scan_id")}
    return {**ids, "target_fields": [TITLE], **extra}


def test_a_job_names_its_issues_or_the_fix_it_takes_back() -> None:
    undone = str(uuid.uuid4())
    rollback = HealthFixPayload.model_validate(_payload(rollback_of=undone))
    assert dump(rollback)["rollback_of"] == undone
    fix = HealthFixPayload.model_validate(_payload(issue_keys=["t03:fail"]))
    assert "rollback_of" not in dump(fix)  # every stored payload stays byte-equal
    for bad in ({}, {"issue_keys": ["t03:fail"], "rollback_of": undone}):
        with pytest.raises(ValidationError):
            HealthFixPayload.model_validate(_payload(**bad))
