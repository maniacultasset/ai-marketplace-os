"""The installed engine's version (`health_seam.engine_version`), which the scan's 24 h reuse
matches on (engine 0.11.0 pin safeguard): `mkos_pipeline.health.ENGINE_VERSION`, None when the
pipeline does not import or names no usable version (then nothing is reused)."""

from __future__ import annotations

import importlib
import json
from importlib.resources import files
from typing import Any

import pytest
from app.workers import health_seam


def test_the_installed_engine_names_its_version() -> None:
    version = health_seam.engine_version()
    assert isinstance(version, str) and version


@pytest.mark.stub_only  # the real engine stamps its own version
def test_the_stub_version_is_its_reports_version() -> None:
    import mkos_pipeline.health as stub

    raw = files("mkos_pipeline").joinpath("fixtures/health_report.json").read_text("utf-8")
    assert stub.ENGINE_VERSION == json.loads(raw)["engine_version"] == "health-1.0"
    assert health_seam.engine_version() == stub.ENGINE_VERSION


@pytest.mark.parametrize("value", [None, "", "   ", 10, "x" * 121])
def test_a_missing_or_unusable_version_is_unknown(
    monkeypatch: pytest.MonkeyPatch, value: Any
) -> None:
    module = importlib.import_module(health_seam.HEALTH_MODULE)
    if value is None:
        monkeypatch.delattr(module, health_seam.VERSION_NAME, raising=False)
    else:
        monkeypatch.setattr(module, health_seam.VERSION_NAME, value, raising=False)
    assert health_seam.engine_version() is None


def test_a_pipeline_that_does_not_import_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    real = importlib.import_module

    def broken(name: str, *a: Any, **k: Any) -> Any:
        if name == health_seam.HEALTH_MODULE:
            raise ImportError("broken pipeline")
        return real(name, *a, **k)

    monkeypatch.setattr(importlib, "import_module", broken)
    assert health_seam.engine_version() is None
