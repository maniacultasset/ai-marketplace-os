"""v2-5 T5 (AC3): the fix seam looks `propose_fix` up lazily.

A pipeline pin without the entry gives None (the fix job fails with a plain message); a pipeline
exception propagates for the caller to map.
"""

from __future__ import annotations

import asyncio
import json
import types
from pathlib import Path
from typing import Any

import pytest
from app.workers import fix_seam
from mkos_schemas.health import ProposeFixRequest, ProposeFixResult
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
    assert fix_seam.ENTRY_POINT == "propose_fix"


@pytest.mark.stub_only  # the stub's golden answer; the real pipeline has no propose_fix yet
def test_the_stub_answers_a_result() -> None:
    request = ProposeFixRequest.model_validate(_load("ProposeFixRequest.json"))
    creds = ModelCredentials.model_validate(_load("ModelCredentials.json"))
    result = asyncio.run(fix_seam.call_propose_fix(request, creds))
    assert result == ProposeFixResult.model_validate(_load("ProposeFixResult.json"))


def test_absent_entry_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_pipeline(monkeypatch)
    assert asyncio.run(fix_seam.call_propose_fix(object(), object())) is None  # type: ignore[arg-type]


def test_non_callable_entry_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_pipeline(monkeypatch, propose_fix="not callable")
    assert asyncio.run(fix_seam.call_propose_fix(object(), object())) is None  # type: ignore[arg-type]


def test_entry_exception_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(request: Any, credentials: Any) -> Any:
        raise RuntimeError("pipeline failed")

    _fake_pipeline(monkeypatch, propose_fix=boom)
    with pytest.raises(RuntimeError, match="pipeline failed"):
        asyncio.run(fix_seam.call_propose_fix(object(), object()))  # type: ignore[arg-type]
