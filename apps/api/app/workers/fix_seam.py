"""The listing health fix seam (v2-5 T5; `propose_fix`, provisional with 3.0.0).

`call_propose_fix(request, credentials)` looks `propose_fix` up on the installed pipeline at call
time (`importlib`), so a pipeline pin without it gives None: the fix job fails with a plain
message, nothing is spent, and the worker still boots. `propose_fix_available()` is the same
lookup for the fix request (`health_fix_requests.accept_fix`), which refuses before anything is
written when it is False. It runs once per process (cached; the API calls it off the event loop,
before admission and before any transaction or lock), because the first import of the real
pipeline is heavy. One of the modules that reach `mkos_pipeline`
(`tests/unit/test_si7_seam_imports.py`).
"""

from __future__ import annotations

import functools
import importlib
from collections.abc import Awaitable, Callable
from types import ModuleType
from typing import Any, Final

from mkos_schemas.health import ProposeFixRequest, ProposeFixResult
from mkos_schemas.jobs import ModelCredentials

from app.core.logging import get_logger

log = get_logger(__name__)

PIPELINE_MODULE: Final = "mkos_pipeline"
ENTRY_POINT: Final = "propose_fix"


def _entry(module: ModuleType) -> Callable[..., Awaitable[Any]] | None:
    entry = getattr(module, ENTRY_POINT, None)
    if entry is None or not callable(entry):
        return None
    return entry  # type: ignore[no-any-return]


@functools.cache
def propose_fix_available() -> bool:
    """True when the installed pipeline has a callable `propose_fix`; once per process (the
    pipeline is fixed for the image's life; tests reset it with `cache_clear`). A pipeline that
    does not import is False too (fail closed: the request is refused, never an unhandled error),
    logged by error class so the refusal is never silent."""
    try:
        module = importlib.import_module(PIPELINE_MODULE)
    except Exception as exc:  # any import failure reads as "not available"
        log.error("health_fix.pipeline_import_failed", error_class=type(exc).__name__)
        return False
    available = _entry(module) is not None
    if not available:
        log.info("health_fix.propose_fix_missing")
    return available


async def call_propose_fix(
    request: ProposeFixRequest, credentials: ModelCredentials
) -> ProposeFixResult | None:
    """The pipeline's answer, or None when the installed pipeline has no `propose_fix`. Any
    exception the pipeline raises propagates (the caller maps it)."""
    module = importlib.import_module(PIPELINE_MODULE)
    entry = _entry(module)
    if entry is None:
        return None
    result: ProposeFixResult = await entry(request, credentials)
    return result
