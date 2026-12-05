"""A machine-relative time bound for heavy parsing tests (v2-2 T5, B15).

A fixed wall-clock bound flakes on CI, where pytest-xdist runs up to four workers on a small runner
(a 10,000 x 256 sheet took 11 s locally and 122 s there). `unit_seconds()` times a fixed pure-Python
loop in the same process, best of three, so it slows down exactly as much as the test does.
`assert_within(seconds, units)` then checks the measured time against a multiple of that unit.

Calibration on the reference laptop: one unit is about 0.6 s, and the full-width 10,000-row sheet
converts in about 13 units (about 70 on a contended CI runner), so the bounds used by the
tests (150 units) leave a wide margin while still
catching an accidental quadratic path, which costs orders of magnitude more.
"""

from __future__ import annotations

import time

_LOOP = 15_000_000


def unit_seconds() -> float:
    """Seconds for one fixed CPU workload on this machine right now (best of three)."""
    best = float("inf")
    for _ in range(3):
        start = time.perf_counter()
        total = 0
        for i in range(_LOOP):
            total += i & 7
        best = min(best, time.perf_counter() - start)
    return best


def assert_within(seconds: float, units: float, before: float | None = None) -> None:
    """Fail when `seconds` exceeds `units` calibration units. CI contention comes in bursts, so
    the unit is the slower of a reading taken before the work (`before`, if given) and one now."""
    unit = max(unit_seconds(), before or 0.0)
    assert seconds <= units * unit, f"{seconds:.1f} s > {units} units of {unit:.2f} s"
