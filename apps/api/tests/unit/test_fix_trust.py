"""v2-5 T14 (AC7; security): `check_fix` refuses an engine answer that strays."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from app.services.listing_health import fix_trust
from app.services.listing_health.fix_trust import check_fix, value_at
from mkos_schemas.health import ProposeFixRequest, ProposeFixResult

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"


def _raw(name: str) -> dict[str, Any]:
    raw: dict[str, Any] = json.loads((FIXTURES / f"{name}.json").read_text("utf-8"))
    return raw


REQUEST = ProposeFixRequest.model_validate(_raw("ProposeFixRequest"))
TITLE = REQUEST.listing.content.title


def _result(**over: Any) -> ProposeFixResult:
    return ProposeFixResult.model_validate({**_raw("ProposeFixResult"), **over})


def _change(path: str = "content.title", before: Any = TITLE, after: Any = "New") -> dict[str, Any]:
    return {"field_path": path, "before": before, "after": after}


def test_the_fixture_answer_is_trusted() -> None:
    assert check_fix(_result(), REQUEST).ok


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"changes": [_change("content.bullets[0]", before=None)]}, "off_target"),
        ({"changes": [_change(before="Another title")]}, "before_mismatch"),
        (
            {
                "fix_requests": [
                    {**_raw("ProposeFixResult")["fix_requests"][0], "target": "content.description"}
                ]
            },
            "fix_request_target",
        ),
        (
            {
                "fix_requests": [
                    {
                        **_raw("ProposeFixResult")["fix_requests"][0],
                        "issue_keys": ["k01:main_keyword_bullets"],
                    }
                ]
            },
            "fix_request_issue",
        ),
        (
            {
                "agent_runs": [
                    {**_raw("ProposeFixResult")["agent_runs"][0], "tenant_id": str(uuid4())}
                ]
            },
            "record_tenant",
        ),
        (
            {
                "agent_runs": [
                    {**_raw("ProposeFixResult")["agent_runs"][0], "agent_name": "content"}
                ]
            },
            "record_agent",
        ),
        (
            {"agent_runs": [{**_raw("ProposeFixResult")["agent_runs"][0], "trigger": "evaluate"}]},
            "record_agent",
        ),
    ],
)
def test_each_refusal(over: dict[str, Any], reason: str) -> None:
    verdict = check_fix(_result(**over), REQUEST)
    assert (verdict.ok, verdict.reason) == (False, reason)


def test_a_locked_change_is_refused() -> None:
    raw = _raw("ProposeFixRequest")
    raw["target_fields"] = ["content.bullets"]
    raw["locked_paths"] = []
    request = ProposeFixRequest.model_validate(raw)
    # a lock taken on the item after the request was built (defence in depth)
    request.locked_paths.append("content.bullets[1]")
    bullets = request.listing.content.bullets
    result = _result(changes=[_change("content.bullets[1]", before=bullets[1])], fix_requests=[])
    assert check_fix(result, request).reason == "locked"


@pytest.mark.stub_only  # the stub's title marker; the real pipeline has no propose_fix yet
def test_the_stub_off_target_marker_is_untrusted() -> None:
    from mkos_pipeline.fix import propose_fix  # here, so a real-engine run still collects

    raw = _raw("ProposeFixRequest")
    raw["listing"]["content"]["title"] = "Kurta [fix-off-target]"
    request = ProposeFixRequest.model_validate(raw)
    result = asyncio.run(propose_fix(request, None))  # type: ignore[arg-type]
    assert check_fix(result, request).reason == "off_target"


def test_trailing_space_and_nfd_are_the_same_value() -> None:
    assert check_fix(_result(changes=[_change(before=TITLE + "  ")]), REQUEST).ok
    raw = _raw("ProposeFixRequest")
    raw["listing"]["content"]["title"] = "Café kurta"
    request = ProposeFixRequest.model_validate(raw)
    nfd = "Café kurta"
    assert check_fix(_result(changes=[_change(before=nfd)]), request).ok


def test_value_at_paths() -> None:
    listing = REQUEST.listing
    assert value_at(listing, "content.bullets[0]") == listing.content.bullets[0]
    assert value_at(listing, "content.bullets[99]") is None
    assert value_at(listing, "keywords.search_terms") == listing.keywords.search_terms
    assert value_at(listing, "attributes.nope") is None


@pytest.mark.parametrize(
    ("rule", "over"),
    [
        (
            "off_target",
            {"changes": [_change("content.bullets[0]", before=REQUEST.listing.content.bullets[0])]},
        ),
        ("before_mismatch", {"changes": [_change(before="Another title")]}),
        (
            "record_agent",
            {
                "agent_runs": [
                    {**_raw("ProposeFixResult")["agent_runs"][0], "agent_name": "content"}
                ]
            },
        ),
    ],
)
def test_guard_must_fail(monkeypatch: pytest.MonkeyPatch, rule: str, over: dict[str, Any]) -> None:
    """Disabling the rule lets the bad answer through: each rule is the one that refuses it."""
    bad = _result(**over)
    assert not check_fix(bad, REQUEST).ok
    if rule == "off_target":
        monkeypatch.setattr(fix_trust, "path_covers", lambda outer, inner: True)
    elif rule == "before_mismatch":
        monkeypatch.setattr(fix_trust, "normalised", lambda value: None)
    else:
        monkeypatch.setattr(fix_trust, "FIX_AGENT", "content")
    assert check_fix(bad, REQUEST).ok


# ---- fix round 1, F3: the two-way path overlap ----


@pytest.mark.parametrize(
    ("a", "b", "want"),
    [
        ("content.bullets", "content.bullets[1]", True),
        ("content.bullets[1]", "content.bullets", True),
        ("content.bullets[1]", "content.bullets[1]", True),
        ("content.bullets[1]", "content.bullets[2]", False),
        ("content.title", "content.bullets", False),
        ("attributes", "attributes.fabric_type", True),
        ("content.bullet", "content.bullets", False),
    ],
)
def test_overlaps(a: str, b: str, want: bool) -> None:
    from app.services.listing_health.fix_trust import overlaps

    assert overlaps(a, b) is want


def test_a_blocking_item_on_a_list_blocks_an_item_change() -> None:
    """D15: a blocking rules item on `content.bullets` lies on a changed `content.bullets[1]`."""
    from app.services.listing_health.fix_trust import touches

    assert touches("content.bullets", ("content.bullets[1]",))
    assert touches("content.bullets[1]", ("content.bullets",))
    assert not touches("content.title", ("content.bullets[1]",))


def test_the_fix_job_blocks_on_a_list_item_under_a_blocking_list() -> None:
    """D15 at the job: a blocking item on `content.bullets` with `content.bullets[1]` changed
    blocks the version; a blocking item elsewhere leaves it in review."""
    from app.services.generation_result import BLOCKED, NEEDS_REVIEW
    from app.workers.health_fix_job import move_for

    assert move_for(["content.bullets"], ["content.bullets[1]"]) is BLOCKED
    assert move_for(["content.bullets[1]"], ["content.bullets"]) is BLOCKED
    assert move_for(["content.title"], ["content.bullets[1]"]) is NEEDS_REVIEW
