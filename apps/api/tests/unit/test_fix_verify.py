"""v2-5 T28 (AC12, AC13; D13, CD4, CD7): the pure verify rules."""

from __future__ import annotations

import json
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.services.listing_health.verify import (
    VERIFY_WINDOW_S,
    MatchResult,
    new_marketplace_errors,
    verify_decision,
    verify_failed_key,
    verify_match,
    verify_outcome,
)
from hypothesis import given, settings
from hypothesis import strategies as st
from mkos_schemas.health import HealthReport
from mkos_schemas.listing import CanonicalListing

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"
LISTING = CanonicalListing.model_validate(
    json.loads((FIXTURES / "CanonicalListing.json").read_text("utf-8"))
)
REPORT: dict[str, Any] = json.loads((FIXTURES / "HealthReport.json").read_text("utf-8"))
AT = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def _content(listing: CanonicalListing = LISTING, **over: Any) -> dict[str, Any]:
    c = listing.content
    terms = " ".join(listing.keywords.search_terms + listing.keywords.hidden_terms)
    return {
        "title": c.title,
        "bullets": list(c.bullets),
        "description": c.description,
        "backend_terms": terms,
        **over,
    }


def test_identical_content_matches() -> None:
    paths = ["content.title", "content.bullets", "content.description", "keywords.search_terms"]
    match = verify_match(paths, LISTING, _content())
    assert match == MatchResult(tuple(paths), (), ())


def test_bullets_out_of_order_mismatch() -> None:
    bullets = list(reversed(LISTING.content.bullets))
    match = verify_match(
        ["content.bullets", "content.bullets[0]"], LISTING, _content(bullets=bullets)
    )
    assert match.mismatched == ("content.bullets", "content.bullets[0]")


def test_nfd_and_spaces_match() -> None:
    listing = LISTING.model_copy(
        update={"content": LISTING.content.model_copy(update={"title": "Café kurta"})}
    )
    match = verify_match(["content.title"], listing, _content(listing, title="  Café kurta "))
    assert match.matched == ("content.title",)


def test_an_unmapped_attribute_alone_enqueues_the_scan() -> None:
    match = verify_match(["attributes.material"], LISTING, _content())
    assert match.unmatched_unknown == ("attributes.material",)
    assert (
        verify_decision(published_at=AT, match=match, suppressed=False, new_errors=(), now=AT)
        == "enqueue_scan"
    )


@pytest.mark.parametrize(
    ("suppressed", "errors", "mismatched", "hours", "decision"),
    [
        (True, (), (), 1, "verify_failed"),
        (False, ("8541",), (), 1, "verify_failed"),
        (False, (), (), 1, "enqueue_scan"),
        (False, (), ("content.title",), 1, "wait"),
        (False, (), ("content.title",), 71.99, "wait"),
        (False, (), ("content.title",), 72.02, "verify_failed"),
    ],
)
def test_decision_truth_table(
    suppressed: bool,
    errors: tuple[str, ...],
    mismatched: tuple[str, ...],
    hours: float,
    decision: str,
) -> None:
    match = MatchResult((), mismatched, ())
    now = AT + timedelta(hours=hours)
    got = verify_decision(
        published_at=AT, match=match, suppressed=suppressed, new_errors=errors, now=now
    )
    assert got == decision
    assert VERIFY_WINDOW_S == 72 * 3600


def test_new_marketplace_errors_are_only_new_error_codes() -> None:
    before = types.SimpleNamespace(issues=[{"code": "1", "severity": "ERROR"}])
    after = types.SimpleNamespace(
        issues=[
            {"code": "1", "severity": "ERROR"},
            {"code": "2", "severity": "ERROR"},
            {"code": "3", "severity": "WARNING"},
        ]
    )
    assert new_marketplace_errors(after, before) == ("2",)
    assert new_marketplace_errors(after, None) == ("1", "2")


def _report(issues: list[dict[str, Any]], gates: list[str] | None = None) -> HealthReport:
    raw = {**REPORT, "issues": issues}
    if gates is not None:
        raw["hard_gates"] = gates
    return HealthReport.model_validate(raw)


def _issue(check: str, severity: str) -> dict[str, Any]:
    return {
        **REPORT["issues"][0],
        "issue_key": f"{check.lower()}:x",
        "check_ids": [check],
        "severity": severity,
    }


def test_verify_outcome() -> None:
    assert not verify_outcome(_report([_issue("T03", "medium")]), {"T03"}, [])
    assert verify_outcome(_report([_issue("T03", "low")]), {"T03"}, [])
    assert verify_outcome(_report([_issue("S01", "high")]), {"T03"}, [])
    assert verify_outcome(_report([]), {"T03"}, [])


def test_a_new_hard_gate_fails_the_outcome() -> None:
    critical = json.loads((FIXTURES / "HealthReport.critical.json").read_text("utf-8"))
    report = HealthReport.model_validate({**critical, "issues": []})
    assert report.hard_gates
    assert not verify_outcome(report, set(), [])
    assert verify_outcome(report, set(), list(report.hard_gates))


def test_verify_failed_key_is_not_a_check_key() -> None:
    key = verify_failed_key("content.title", __import__("uuid").UUID(int=1))
    assert key.startswith("health|content.title|FIX_VERIFY_FAILED|fix:")
    assert "|check:" not in key


@settings(max_examples=60, deadline=None)
@given(st.text(min_size=1, max_size=40).filter(lambda t: t.strip() != ""))
def test_property_identical_title_matches(title: str) -> None:
    listing = LISTING.model_copy(
        update={"content": LISTING.content.model_copy(update={"title": title})}
    )
    assert verify_match(["content.title"], listing, _content(listing)).matched == ("content.title",)


# ---- fix round 1, F3: a list target and one of its items are the same field ----


def test_an_item_change_under_a_list_target_keeps_the_target_check() -> None:
    """CD4: the fix rewrote `content.bullets[1]`; S02's target is the whole `content.bullets`
    (CHECK_TARGETS), so S02 is still a target check and its open issue fails the verify."""
    from app.services.listing_health.verify import target_checks

    rows = [(None, ("S02",)), ("content.title", ("T03",))]
    targets = target_checks(rows, ("content.bullets[1]",))
    assert targets == {"S02"}
    assert not verify_outcome(_report([_issue("S02", "medium")]), targets, [])


def test_a_list_change_under_an_item_target_keeps_the_target_check() -> None:
    from app.services.listing_health.verify import target_checks

    assert target_checks([("content.bullets[0]", ("S03",))], ("content.bullets",)) == {"S03"}


def test_an_unrelated_item_is_not_a_target() -> None:
    from app.services.listing_health.verify import target_checks

    assert target_checks([("content.title", ("T03",))], ("content.bullets[1]",)) == set()
    assert target_checks([("content.bullets[2]", ("S03",))], ("content.bullets[1]",)) == set()
