"""Tech-lead doc v1.1 2.13, 2.15 (M5-02): what the fix history reads and what the request,
the seller's edit and a reviewer's reject write into `fix_events`, against the 0046 CHECK shapes.

Fakes stand in for the unit of work; the routes and RLS are proved in
`tests/integration/test_health_fix_api.py`.
"""

from __future__ import annotations

import re
import types
import uuid
from decimal import Decimal
from typing import Any

import pytest
from app.api.v1.schemas.listing_health import HealthFixHistoryOut
from app.services import health_fix_requests as requests
from app.services.listing_health import fixes

# the 0046/05 CHECK patterns the app's values must meet
ISSUE_KEY = re.compile(r"[a-z0-9_.:-]{1,120}")
REASON_CODE = re.compile(r"[a-z][a-z0-9_.]{0,63}")


class _Events:
    def __init__(self) -> None:
        self.added: list[tuple[str, dict[str, Any]]] = []

    async def add_event(self, _fix: Any, _listing: Any, kind: str, **kw: Any) -> Any:
        self.added.append((kind, kw))
        return types.SimpleNamespace(id=uuid.uuid4())


def _uow(fix: Any, moved: bool = True) -> Any:
    async def by_after_version(_id: Any) -> Any:
        return fix

    async def move(*_a: Any, **_k: Any) -> bool:
        return moved

    return types.SimpleNamespace(
        optimization_versions=types.SimpleNamespace(by_after_version=by_after_version, move=move),
        fix_events=_Events(),
    )


LISTING = uuid.uuid4()


def _fix(state: str = "validated", listing: uuid.UUID = LISTING) -> Any:
    return types.SimpleNamespace(id=uuid.uuid4(), listing_id=listing, state=state)


# ---- 2.15: a reviewer's reject keeps its reason ----


@pytest.mark.parametrize(
    ("given", "kept"),
    [
        ("poor_quality", "poor_quality"),
        ("  Off_Brand ", "off_brand"),
        ("has spaces", fixes.FEEDBACK_FALLBACK),
        ("9starts_with_digit", fixes.FEEDBACK_FALLBACK),
        ("x" * 80, fixes.FEEDBACK_FALLBACK),
        (None, fixes.FEEDBACK_FALLBACK),
    ],
)
def test_a_reason_code_always_fits_the_check(given: str | None, kept: str) -> None:
    code = fixes.feedback_code(given)
    assert code == kept and REASON_CODE.fullmatch(code)


def test_a_note_is_trimmed_capped_or_left_out() -> None:
    assert fixes._note("  Too salesy.  ") == "Too salesy."
    assert fixes._note("   ") is None and fixes._note(None) is None
    assert len(fixes._note("y" * 5000) or "") == fixes.MAX_NOTE


async def test_a_reject_with_a_reason_writes_one_feedback_event() -> None:
    fix = _fix()
    uow = _uow(fix)
    user, version = uuid.uuid4(), uuid.uuid4()
    moved = await fixes.on_rejected(
        uow, LISTING, version, reason_code="poor_quality", note=" No. ", user_id=user
    )
    assert moved
    [(kind, event)] = uow.fix_events.added
    assert kind == "feedback" and event["reason_code"] == "poor_quality"
    assert event["note"] == "No." and event["version_id"] == version
    assert event["actor_user_id"] == user


async def test_a_reject_without_a_reason_or_a_move_writes_no_feedback() -> None:
    silent = _uow(_fix())
    assert await fixes.on_rejected(silent, LISTING, uuid.uuid4())
    assert silent.fix_events.added == []
    unmoved = _uow(_fix(), moved=False)
    assert not await fixes.on_rejected(unmoved, LISTING, uuid.uuid4(), reason_code="x")
    assert unmoved.fix_events.added == []


# ---- 2.15: the seller's edit of a fix in review ----


@pytest.mark.parametrize("state", ["proposed", "validated"])
async def test_an_edit_of_a_fix_in_review_is_recorded(state: str) -> None:
    uow = _uow(_fix(state))
    edit = uuid.uuid4()
    paths = ["content.title", "", *[f"content.bullets[{i}]" for i in range(60)]]
    assert await fixes.on_seller_edit(uow, LISTING, uuid.uuid4(), edit, paths, None)
    [(kind, event)] = uow.fix_events.added
    # ck_fix_events_seller_edit and ck_fix_events_changed_paths: a version, 1..50 non-empty paths
    assert kind == "seller_edit" and event["version_id"] == edit
    assert event["changed_paths"][0] == "content.title"
    assert 0 < len(event["changed_paths"]) <= 50 and "" not in event["changed_paths"]


@pytest.mark.parametrize(
    "fix", [None, _fix("approved"), _fix("rejected"), _fix(listing=uuid.uuid4())]
)
async def test_an_edit_of_anything_else_is_not_a_fix_edit(fix: Any) -> None:
    uow = _uow(fix)
    assert not await fixes.on_seller_edit(uow, LISTING, uuid.uuid4(), uuid.uuid4(), ["x"], None)
    assert uow.fix_events.added == []


# ---- 2.13: the request row ----


def test_request_keys_and_fields_fit_their_checks() -> None:
    keys = requests._keys(["t03:title_missing_fit", "BAD KEY", *[f"k{i}" for i in range(60)]])
    assert keys is not None and len(keys) == 50 and all(ISSUE_KEY.fullmatch(k) for k in keys)
    assert requests._keys(["NOPE"]) is None
    fields = requests._fields(["content.title", "", "x" * 201])
    assert fields == ["content.title"]
    assert requests._fields([""]) is None


async def test_the_request_row_records_the_listing_as_it_is() -> None:
    events = _Events()
    uow = types.SimpleNamespace(fix_events=events)
    approved = uuid.uuid4()
    listing = types.SimpleNamespace(
        id=LISTING, status="published", status_reason=None, approved_version_id=approved
    )
    payload = types.SimpleNamespace(
        issue_keys=("t03:title_missing_fit",), target_fields=("content.title",)
    )
    job, user, fix_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await requests.record_request(uow, listing, fix_id, payload, job, user)  # type: ignore[arg-type]
    [(kind, event)] = events.added
    assert kind == "request" and event["prior_status"] == "published"
    assert event["prior_status_reason"] is None and event["prior_approved_version_id"] == approved
    assert event["issue_keys"] == ["t03:title_missing_fit"]
    assert event["target_fields"] == ["content.title"] and event["job_run_id"] == job


async def test_an_odd_status_or_reason_never_fails_the_request() -> None:
    events = _Events()
    listing = types.SimpleNamespace(
        id=LISTING, status="Weird Status", status_reason="Bad Reason", approved_version_id=None
    )
    payload = types.SimpleNamespace(issue_keys=("BAD",), target_fields=("",))
    uow = types.SimpleNamespace(fix_events=events)
    await requests.record_request(uow, listing, uuid.uuid4(), payload, uuid.uuid4(), None)  # type: ignore[arg-type]
    [(_kind, event)] = events.added
    # ck_fix_events_request (prior_status set), the shapes, and NULL arrays over empty ones
    assert event["prior_status"] == "unknown" and event["prior_status_reason"] is None
    assert event["issue_keys"] is None and event["target_fields"] is None


# ---- the history read ----


def _event(kind: str, **kw: Any) -> Any:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "fix_id": uuid.uuid4(),
        "listing_id": LISTING,
        "seq": 1,
        "kind": kind,
        "from_state": None,
        "to_state": None,
        "round": None,
        "prior_status": None,
        "prior_status_reason": None,
        "prior_approved_version_id": None,
        "issue_keys": None,
        "target_fields": None,
        "version_id": None,
        "passed": None,
        "validation": None,
        "changes": [{"field_path": "content.title", "after": "secret text"}],
        "report": {"overall": "fair"},
        "changed_paths": None,
        "reason_code": None,
        "note": None,
        "cost_usd": Decimal("0"),
        "actor_user_id": None,
        "job_run_id": None,
        "created_at": "2026-12-09T10:00:00Z",
    }
    return types.SimpleNamespace(**{**base, **kw})


def test_the_history_view_reads_the_checks_and_leaves_the_content_out() -> None:
    checks = [
        {"check": "deterministic", "outcome": "passed", "reasons": []},
        {"check": "marketplace", "outcome": "not_validated", "reasons": ["No dry run."]},
        {"check": "rescore", "outcome": "failed", "reasons": ["t: no"]},
        {"check": "regression", "outcome": "not_run", "reasons": []},
    ]
    rows = [
        _event("state", to_state="proposed"),
        _event(
            "validation",
            seq=2,
            round=1,
            passed=False,
            validation={"passed": False, "checks": checks},
            cost_usd=Decimal("0.02"),
        ),
        _event(
            "feedback",
            seq=3,
            reason_code="poor_quality",
            note="No.",
            validation={"checks": [{"check": "x"}]},
        ),
    ]
    views = [requests._event_view(r) for r in rows]
    assert all("changes" not in v and "report" not in v for v in views)
    assert views[0]["checks"] == [] and views[0]["issue_keys"] == []
    assert views[1]["checks"] == checks and views[1]["passed"] is False
    assert views[2]["checks"] == []  # only a validation row has checks
    out = HealthFixHistoryOut.model_validate(
        {"listing_id": LISTING, "fix_id": rows[0].fix_id, "events": views}
    )
    assert [e.kind for e in out.events] == ["state", "validation", "feedback"]
    assert out.events[1].checks[1].outcome == "not_validated"
