"""The listing health seam (v2-0 T7, M1-02; CANON.md "The AI seam", `evaluate_listing`).

`call_evaluate_listing(request, credentials)` looks `evaluate_listing` up on the installed pipeline
at call time (`importlib`), so a pipeline pin without it gives None: the scan ends `unavailable`,
nothing is spent, and the worker still boots. No v2-0 job calls it yet (v2-3 wires the scan). One
of the modules that reach `mkos_pipeline` (`tests/unit/test_si7_seam_imports.py`).
"""

from __future__ import annotations

import importlib
from typing import Final

from mkos_schemas.health import EvaluateRequest, HealthReport
from mkos_schemas.jobs import ModelCredentials

PIPELINE_MODULE: Final = "mkos_pipeline"
ENTRY_POINT: Final = "evaluate_listing"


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
