"""A fix request whose issues only the seller can settle: the answer names the questions and no
fix, job or paid round is started (`health_fix_requests.request_fix`). Over HTTP and the database:
`tests/integration/test_health_fix_api.py`."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.services import health_fix_requests as fixes

SCAN = uuid.uuid4()


def _issue(key: str, *checks: str, effort: int, cause: str | None = None) -> dict[str, Any]:
    return {
        "issue_key": key,
        "check_ids": list(checks),
        "severity": "high",
        "impact": "0.5",
        "confidence": "0.8",
        "effort": effort,
        "priority": "0.5",
        "label": "content_quality",
        "root_cause": cause,
        "recommendation": "Confirm the fact with the seller, then fix every field that states it.",
    }


def _report(*issues: dict[str, Any]) -> dict[str, Any]:
    return {
        "listing_ref": {
            "source": "kuinn_draft",
            "listing_id": str(uuid.uuid4()),
            "listing_version_id": str(uuid.uuid4()),
            "marketplace": "amazon",
            "category": "kurta_sets",
        },
        "engine_version": "e",
        "checks_version": 1,
        "content_quality": {"band": "at_risk", "coverage": "0.5", "confidence": "medium"},
        "compliance_status": {"state": "issues", "coverage": "0.5"},
        "overall": "at_risk",
        "issues": list(issues),
    }


class _StartedError(Exception):
    """A fix row was written: the paid path."""


async def _ask(monkeypatch: pytest.MonkeyPatch, *issues: dict[str, Any]) -> tuple[Any, Any]:
    async def answer(value: Any) -> Any:
        return value

    async def add_proposed(*_a: Any) -> None:
        raise _StartedError

    listing = SimpleNamespace(
        id=uuid.uuid4(),
        product_id=uuid.uuid4(),
        marketplace_account_id=uuid.uuid4(),
        locked_paths=(),
        status="validated",
    )
    scan = SimpleNamespace(id=SCAN, status="succeeded", report=_report(*issues))
    uow: Any = SimpleNamespace(
        health_scans=SimpleNamespace(get=lambda _i: answer(scan)),
        listings=SimpleNamespace(get_for_update=lambda _i: answer(listing)),
        optimization_versions=SimpleNamespace(
            open_for_listing=lambda *_a, **_k: answer(None), add_proposed=add_proposed
        ),
        listing_versions=SimpleNamespace(
            get=lambda *_a: answer(SimpleNamespace(id=uuid.uuid4(), content_json={}))
        ),
        product_facts=SimpleNamespace(critical_keys=lambda: answer(())),
    )
    monkeypatch.setattr(fixes, "_listing_of", lambda *_a: answer((listing.id, None)))
    monkeypatch.setattr(fixes, "_gate", lambda _l: None)
    monkeypatch.setattr(fixes, "reconcile", lambda *_a: answer(None))
    monkeypatch.setattr(fixes, "_base", lambda *_a: answer(uuid.uuid4()))
    monkeypatch.setattr(fixes, "_claims", lambda *_a: answer(lambda _p: None))
    principal: Any = SimpleNamespace(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())
    return await fixes.request_fix(uow, principal, "k", SCAN, None, available=True)


async def test_a_seller_only_request_names_the_question_and_starts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    body, accepted = await _ask(
        monkeypatch, _issue("wrong_fact", "S07", "T06", effort=2, cause="wrong_fact")
    )
    assert accepted is None
    assert body == {
        "fix": None,
        "asks": [{"issue_key": "wrong_fact", "check_ids": ["S07", "T06"], "task_id": None}],
        "skipped": [],
    }


async def test_another_issue_of_the_request_still_starts_its_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(_StartedError):
        await _ask(
            monkeypatch,
            _issue("wrong_fact", "S07", "T06", effort=2, cause="wrong_fact"),
            _issue("t01:fail", "T01", effort=1),
        )
