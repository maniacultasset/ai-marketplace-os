"""The outbound rate of one marketplace operation (v2-1 T1; PLAN B3, D16).

Neutral, so the marketplace constants and the worker limiter both import it without importing
each other. A `Rate` is `calls` admitted per fixed window of `per_s` seconds. A V1 rate is a plain
int `n`, which means `Rate(n, 1.0)` (`as_rate`), so every V1 operation keeps its 1 s windows.

The window is bounded by `RATE_WINDOW_MAX_S` (300 s), the same span the periodic prune keeps
`rate_limit_counters` rows for (`app.workers.periodic.RATE_LIMIT_KEEP`): a longer window could
have its live row pruned and admit a second call inside it.

v2-6 W3CA-27: a fixed window lets one call go at the end of a window and the next at the start of
the following one, so two calls can be nearly 0 s apart. That is fine where Amazon's burst is at
least 2, not where it is 1. A `spaced` rate (1 call a window) holds each admitted call until the
end of its window, so any two sends are at least one window apart from any start phase.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final

RATE_WINDOW_MAX_S: Final = 300.0


@dataclass(frozen=True)
class Rate:
    calls: int
    per_s: float
    spaced: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.calls, bool) or not isinstance(self.calls, int) or self.calls < 1:
            raise ValueError("a rate admits at least 1 call per window")
        window = float(self.per_s)
        if not math.isfinite(window) or window <= 0 or window > RATE_WINDOW_MAX_S:
            raise ValueError("a rate window is more than 0 and at most 300 seconds")
        object.__setattr__(self, "per_s", window)
        if self.spaced is not False and (self.spaced is not True or self.calls != 1):
            raise ValueError("a spaced rate admits 1 call per window")


def as_rate(value: int | Rate) -> Rate:
    """`value` as a `Rate`: an int `n` is `n` calls per second (the V1 rates)."""
    if isinstance(value, Rate):
        return value
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("a rate is an int or a Rate")
    return Rate(value, 1.0)
