"""The listing health fix seam (v2-5 T5; `propose_fix`, provisional with 3.0.0).

`call_propose_fix(request, credentials)` looks `propose_fix` up on the installed pipeline at call
time (`importlib`), so a pipeline pin without it gives None: the fix job fails with a plain
message, nothing is spent, and the worker still boots. One of the modules that reach
`mkos_pipeline` (`tests/unit/test_si7_seam_imports.py`).
"""

from __future__ import annotations

import importlib
from typing import Final

from mkos_schemas.health import ProposeFixRequest, ProposeFixResult
from mkos_schemas.jobs import ModelCredentials

PIPELINE_MODULE: Final = "mkos_pipeline"
ENTRY_POINT: Final = "propose_fix"


async def call_propose_fix(
    request: ProposeFixRequest, credentials: ModelCredentials
) -> ProposeFixResult | None:
    """The pipeline's answer, or None when the installed pipeline has no `propose_fix`. Any
    exception the pipeline raises propagates (the caller maps it)."""
    module = importlib.import_module(PIPELINE_MODULE)
    entry = getattr(module, ENTRY_POINT, None)
    if entry is None or not callable(entry):
        return None
    result: ProposeFixResult = await entry(request, credentials)
    return result
