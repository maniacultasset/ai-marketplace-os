"""W4-V05 (v2-8 AC13, T19): the installed `mkos_pipeline` against the backend seam, offline.

Runs in `test-unit` against the in-repo stub, and in `scripts/ci/pipeline_joint.sh` (`make
pipeline-joint`) against a pipeline commit installed in a throwaway venv:

1. V1 `run_listing_pipeline` is a coroutine function the backend can call as
   `run_listing_pipeline(ctx, deps)` (two positional arguments, app/workers/generation.py);
2. each seam entry point (the `ENTRY_POINT` of each seam module, so the list comes from the code)
   is reported present or absent. Absent is `unavailable`, as the seam falls back (the scan or fix
   ends unavailable, nothing is spent), never a failure here;
3. a present one is a coroutine function the seam can call as `entry(request, credentials)`
   (`complete_json` is called with keywords only, so it is checked with the ones error diagnosis
   sends);
4. `mkos_pipeline.__file__` is printed (the script checks where it resolves);
5. no socket can be opened (the suite runs `--disable-socket`).
"""

from __future__ import annotations

import inspect
import socket
from types import ModuleType

import mkos_pipeline
import pytest
from app.workers import (
    classify_seam,
    column_map_seam,
    error_diagnosis,
    fix_seam,
    health_seam,
    image_edit_seam,
    photo_facts_seam,
    photo_match_seam,
    size_chart_seam,
)
from mkos_schemas.pipeline import EvaluateListingFn, ProposeFixFn
from pytest_socket import SocketBlockedError

pytestmark = pytest.mark.pipeline_joint

# the seams that look an entry point up on the installed pipeline at call time
SEAMS: tuple[ModuleType, ...] = (
    health_seam,
    fix_seam,
    classify_seam,
    column_map_seam,
    image_edit_seam,
    photo_facts_seam,
    photo_match_seam,
    size_chart_seam,
)
# the V2 entry points (Listing Health scans and Fix with Kuinn)
V2_ENTRY_POINTS = ("evaluate_listing", "propose_fix")
# the keywords error diagnosis passes to `complete_json` (app/workers/error_diagnosis.py)
COMPLETE_JSON_KEYWORDS = (
    "credentials",
    "purpose",
    "prompt_version",
    "system",
    "developer",
    "data",
    "response_model",
    "max_tries",
    "max_output_tokens",
    "deadline_at",
    "agent_name",
    "trigger",
    "attempt",
    "records",
    "ctx",
)


def _entry_points() -> list[str]:
    return [str(seam.ENTRY_POINT) for seam in SEAMS]


def _report(name: str) -> str:
    entry = getattr(mkos_pipeline, name, None)
    return "present" if entry is not None and callable(entry) else "absent (unavailable)"


def test_v1_run_listing_pipeline_parity() -> None:
    entry = mkos_pipeline.run_listing_pipeline
    assert inspect.iscoroutinefunction(entry)
    inspect.signature(entry).bind(object(), object())  # run_listing_pipeline(ctx, deps)


def test_the_v2_entry_points_are_seams() -> None:
    assert health_seam.ENTRY_POINT == "evaluate_listing"
    assert fix_seam.ENTRY_POINT == "propose_fix"
    assert set(V2_ENTRY_POINTS) <= set(_entry_points())


@pytest.mark.parametrize(
    ("name", "protocol"), [("evaluate_listing", EvaluateListingFn), ("propose_fix", ProposeFixFn)]
)
def test_a_present_v2_entry_point_matches_its_protocol(name: str, protocol: type) -> None:
    """The contract's Protocols are not runtime-checkable, so the parameters are compared."""
    entry = getattr(mkos_pipeline, name, None)
    if entry is None:
        pytest.skip(f"{name} is absent: the seam reads it as unavailable")
    want = [p for p in inspect.signature(protocol.__call__).parameters if p != "self"]
    assert inspect.iscoroutinefunction(entry)
    assert list(inspect.signature(entry).parameters) == want


def test_each_entry_point_is_reported_and_present_ones_match_the_seam() -> None:
    for name in [*_entry_points(), str(error_diagnosis.ENTRY_POINT)]:
        tag = " (V2)" if name in V2_ENTRY_POINTS else ""
        print(f"pipeline_joint: {name}{tag} {_report(name)}")  # noqa: T201 - the joint report
    for name in _entry_points():
        entry = getattr(mkos_pipeline, name, None)
        if entry is None:
            continue  # unavailable: the seam answers None
        assert inspect.iscoroutinefunction(entry), name
        inspect.signature(entry).bind(object(), object())  # entry(request, credentials)
    complete = getattr(mkos_pipeline, str(error_diagnosis.ENTRY_POINT), None)
    if complete is not None:
        assert inspect.iscoroutinefunction(complete)
        inspect.signature(complete).bind(**dict.fromkeys(COMPLETE_JSON_KEYWORDS, object()))


def test_the_installed_pipeline_path_is_printed() -> None:
    path = mkos_pipeline.__file__
    assert path
    print(f"pipeline_joint: mkos_pipeline.__file__ {path}")  # noqa: T201 - the joint report


@pytest.mark.filterwarnings("ignore:A test tried to use socket")
def test_no_socket_can_be_opened() -> None:
    with pytest.raises(SocketBlockedError):
        socket.socket(socket.AF_INET, socket.SOCK_STREAM)
