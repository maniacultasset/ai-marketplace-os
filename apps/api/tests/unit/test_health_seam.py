"""v2-0 T7 (AC6; M1-02): the listing health seam looks `evaluate_listing` up lazily.

A pipeline pin without the entry gives None (the scan ends unavailable, nothing is spent); a
pipeline exception propagates for the caller to map. No v2-0 job calls the seam yet (CODE-PLAN B2).
"""

from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path
from typing import Any

import pytest
from app.workers import health_seam
from mkos_schemas.health import EvaluateRequest, HealthReport
from mkos_schemas.jobs import ModelCredentials

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"


def _load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _fake_pipeline(monkeypatch: pytest.MonkeyPatch, **attrs: Any) -> None:
    module = types.ModuleType("mkos_pipeline")
    for name, value in attrs.items():
        setattr(module, name, value)
    monkeypatch.setattr(
        "importlib.import_module", lambda name: module if name == "mkos_pipeline" else None
    )


def test_the_entry_point_name() -> None:
    assert health_seam.ENTRY_POINT == "evaluate_listing"


def test_the_stub_answers_a_report() -> None:
    request = EvaluateRequest.model_validate(_load("EvaluateRequest.json"))
    creds = ModelCredentials.model_validate(_load("ModelCredentials.json"))
    report = asyncio.run(health_seam.call_evaluate_listing(request, creds))
    assert isinstance(report, HealthReport)
    assert report.keywords is not None  # the stub adds a keyword part to the golden report
    golden = HealthReport.model_validate(_load("HealthReport.json"))
    assert report.model_copy(update={"keywords": None}) == golden


def test_absent_entry_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_pipeline(monkeypatch)
    assert asyncio.run(health_seam.call_evaluate_listing(object(), object())) is None  # type: ignore[arg-type]


def test_non_callable_entry_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_pipeline(monkeypatch, evaluate_listing="not callable")
    assert asyncio.run(health_seam.call_evaluate_listing(object(), object())) is None  # type: ignore[arg-type]


def test_entry_exception_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(request: Any, credentials: Any) -> Any:
        raise RuntimeError("pipeline failed")

    _fake_pipeline(monkeypatch, evaluate_listing=boom)
    with pytest.raises(RuntimeError, match="pipeline failed"):
        asyncio.run(health_seam.call_evaluate_listing(object(), object()))  # type: ignore[arg-type]


def test_stub_raise_marker_propagates() -> None:
    raw = _load("EvaluateRequest.json")
    raw["listing"]["title"] = "Kurta [raise]"
    request = EvaluateRequest.model_validate(raw)
    creds = ModelCredentials.model_validate(_load("ModelCredentials.json"))
    with pytest.raises(RuntimeError):
        asyncio.run(health_seam.call_evaluate_listing(request, creds))


def test_the_gate_names_the_issues_to_rewrite(monkeypatch: pytest.MonkeyPatch) -> None:
    """M5-01: the engine's `creation_gate_plan`, first attempt; nothing without the entry."""
    report = HealthReport.model_validate(_load("HealthReport.json"))
    assert health_seam.gate_issue_keys(report) == ()
    weak = report.issues[0].model_copy(update={"issue_key": "t02:weak_title", "check_ids": ["T02"]})
    failing = report.model_copy(update={"issues": [weak, *report.issues]})
    assert health_seam.gate_issue_keys(failing) == ("t02:weak_title",)
    _fake_pipeline(monkeypatch)
    assert health_seam.gate_issue_keys(failing) == ()
