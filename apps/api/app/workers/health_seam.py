"""The listing health seam (v2-0 T7, M1-02; CANON.md "The AI seam", `evaluate_listing`).

`call_evaluate_listing(request, credentials)` looks `evaluate_listing` up on the installed pipeline
at call time (`importlib`), so a pipeline pin without it gives None: the scan ends `unavailable`,
nothing is spent, and the worker still boots. No v2-0 job calls it yet (v2-3 wires the scan). One
of the modules that reach `mkos_pipeline` (`tests/unit/test_si7_seam_imports.py`).

`engine_version()` is the installed engine's `mkos_pipeline.health.ENGINE_VERSION` (the value it
stamps on every report's `engine_version`), or None when the pipeline does not import or names
no version. The scan's 24 h reuse matches on it, so a report scored by another engine is never
copied as this engine's; None means no reuse.

`gate_issue_keys(report)` (M5-01) is the engine's `creation_gate_plan`: the issues of a new draft's
first score that are worth a rewrite.
"""

from __future__ import annotations

import importlib
from typing import Final

from mkos_schemas.health import EvaluateRequest, HealthReport
from mkos_schemas.jobs import ModelCredentials

from app.core.logging import get_logger

log = get_logger(__name__)

PIPELINE_MODULE: Final = "mkos_pipeline"
ENTRY_POINT: Final = "evaluate_listing"
HEALTH_MODULE: Final = "mkos_pipeline.health"
GATE_ENTRY_POINT: Final = "creation_gate_plan"
VERSION_NAME: Final = "ENGINE_VERSION"
MAX_ENGINE_VERSION: Final = 120  # `HealthScanOut.engine_version`'s cap


def engine_version() -> str | None:
    """The installed engine's version (module docstring); None when it cannot be read, so the
    caller never reuses a scan. Not cached: the module is imported once per process anyway."""
    try:
        module = importlib.import_module(HEALTH_MODULE)
    except Exception as exc:  # any import failure reads as "unknown": no reuse
        log.info("health_scan.engine_version_unknown", error_class=type(exc).__name__)
        return None
    value = getattr(module, VERSION_NAME, None)
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_ENGINE_VERSION:
        return None
    return value


async def call_evaluate_listing(
    request: EvaluateRequest, credentials: ModelCredentials
) -> HealthReport | None:
    """The pipeline's report, or None when the installed pipeline has no `evaluate_listing`. Any
    exception the pipeline raises propagates (the caller maps it)."""
    module = importlib.import_module(PIPELINE_MODULE)
    entry = getattr(module, ENTRY_POINT, None)
    if entry is None or not callable(entry):
        return None
    result: HealthReport = await entry(request, credentials)
    return result


def gate_issue_keys(report: HealthReport) -> tuple[str, ...]:
    """The keys of the issues that fail the creation gate, on the first attempt; none when the
    draft passes or the installed pipeline has no `creation_gate_plan`."""
    entry = getattr(importlib.import_module(PIPELINE_MODULE), GATE_ENTRY_POINT, None)
    if entry is None or not callable(entry):
        return ()
    plan = entry(report, attempt=0)
    return tuple(plan.issue_keys) if plan.should_regenerate else ()
