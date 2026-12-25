"""The outbound marketplace limiter (spec L10561, L11987, L12001; G17; S20 T13; PLAN D3, D11).

A Postgres fixed-window token bucket per (marketplace, account, operation), shared by every
worker process: bucket `mkt:<marketplace>:<account_id>:<operation>`, 1 s windows, counted by
the same AUTOCOMMIT `rate_limit_counters` increment the API limiter uses (S10 C7), so a count is
never rolled back with business work and never waits on a business lock.

`acquire(operation)` counts one call in the current window; over the operation's rate it sleeps
to the next window start and tries again, at most `max_waits` (30) times, then raises
`RateLimited` (invariant 9: no unbounded wait). It returns the admitted window start (epoch
seconds), so a test can check the rate per window. Time and sleep are injected.

Scan lane (V2 Week 1 item 7; DOC 2.9 capacity): a marketplace read
made for a listing-health scan counts in its own bucket `mkt:<marketplace>:<account_id>:scan:
<operation>` at its own rate (`SCAN_RATES`), so a large scan can never take the sync lane's
calls. The two lanes together stay inside the marketplace's published quota for the operation
(`PUBLISHED_RATES`; `lane_rates_fit` is the check a unit test pins). A marketplace or an
operation with no scan rate has no scan lane: a scan-lane limiter refuses it as an unknown
operation, so a scan session can only ever read: an operation outside the scan lane is refused
as `MarketplaceDisabled` (NOT_IMPLEMENTED) before anything is counted, a token read or a byte sent
(a typed adapter error, never a bare ValueError a caller would not map).
v2-1 T1 (PLAN B3, D16): the windows are per operation. A rate is an int `n` (`n` calls per 1 s
window, every V1 operation, unchanged) or an `app.adapters.rates.Rate(calls, per_s)` with a
fractional window of up to 300 s (`RATE_WINDOW_MAX_S`, equal to the prune's `RATE_LIMIT_KEEP`, so
the 5-minute prune never deletes a live window's row). The wait is also bounded in time: the
requested sleeps may add up to `min(max_waits x window, MAX_WAIT_S)` (120 s); a sleep that would
pass that budget raises `RateLimited` before it sleeps. For a 1 s window the 30-wait bound is hit
first, exactly as before. v2-6 W3CA-27: a `spaced` rate also holds the admitted call until its
window's end (at most one window, outside the wait budget), so two sends are a window apart.

The in-flight bound follows: calls within one adapter session are sequential (D11), so at most
`rate x the longest call` (15 at 1/s with a 15 s worst case) are in flight per account and
operation across all workers.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final, Literal
from uuid import UUID

from mkos_schemas.codes import ErrorCode

from app.adapters.base import MarketplaceDisabled, RateLimited, marketplace_failure
from app.adapters.rates import Rate, as_rate
from app.repositories.rate_limits import increment as pg_increment

MAX_WAITS: Final = 30
WINDOW_S: Final = 1.0  # the window of an int (V1) rate
MAX_WAIT_S: Final = 120.0
_SLACK_S: Final = 1e-6  # float rounding of the summed sleeps never trims a V1 wait

Increment = Callable[[str, datetime], Awaitable[int]]
Lane = Literal["sync", "scan"]

SCAN_LANE: Final = "scan"
SCAN_LANE_WRITE_MESSAGE: Final = "A listing scan only reads from the marketplace."
# The scan lane's calls per 1 s window per account, per marketplace and operation. Amazon: the
# listing snapshot read (`get`, getListingsItem) and its approval read (`restrictions_get`,
# getListingsRestrictions; C04) only, each at 1/s beside the sync lane's 1/s.
# Flipkart has no scan lane until it publishes its quotas (its sync rates are the "safe start").
SCAN_RATES: Final[Mapping[str, Mapping[str, int]]] = MappingProxyType(
    {"amazon": MappingProxyType({"get": 1, "restrictions_get": 1})}
)
# The marketplace's own published rate per operation and account (calls per second): Amazon
# Listings Items 2021-08-01 getListingsItem 5/s, burst 10, and Listings Restrictions 2021-08-01
# getListingsRestrictions 5/s, burst 10 (docs/v2/SP-API-ROLES.md;
# app/adapters/amazon/constants.py). Only operations with a scan lane need an entry.
PUBLISHED_RATES: Final[Mapping[str, Mapping[str, int]]] = MappingProxyType(
    {"amazon": MappingProxyType({"get": 5, "restrictions_get": 5})}
)


def bucket_key(marketplace: str, account_id: UUID, operation: str, lane: Lane = "sync") -> str:
    """`mkt:<marketplace>:<account>:<operation>`; the scan lane's `mkt:<marketplace>:<account>:
    scan:<operation>`."""
    if lane == SCAN_LANE:
        return f"mkt:{marketplace}:{account_id}:{SCAN_LANE}:{operation}"
    return f"mkt:{marketplace}:{account_id}:{operation}"


def scan_rates(marketplace: str) -> Mapping[str, int]:
    """The scan lane's rates of `marketplace`; empty when it has no scan lane."""
    return SCAN_RATES.get(marketplace, MappingProxyType({}))


def _per_second(value: int | Rate | None) -> float:
    if value is None:
        return 0.0
    rate = as_rate(value)
    return rate.calls / rate.per_s


def lane_rates_fit(
    sync: Mapping[str, int | Rate], scan: Mapping[str, int], published: Mapping[str, int]
) -> list[str]:
    """The scan operations whose sync plus scan rate (calls per second; a `Rate` window counts
    as its average) passes the published rate (or that have no published rate): empty when the
    two lanes fit."""
    return sorted(
        op
        for op, rate in scan.items()
        if op not in published or _per_second(sync.get(op)) + rate > published[op]
    )


class PgOutboundLimiter:
    def __init__(
        self,
        marketplace: str,
        account_id: UUID,
        *,
        rates: Mapping[str, int | Rate],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.time,
        max_waits: int = MAX_WAITS,
        increment: Increment = pg_increment,
        lane: Lane = "sync",
    ) -> None:
        # every rate is valid (at least 1 call, a 0-300 s window) or `Rate` raises ValueError
        normalised = {operation: as_rate(value) for operation, value in rates.items()}
        self._marketplace = marketplace
        self._account = account_id
        self._lane: Lane = lane
        self._rates = normalised
        self._sleep = sleep
        self._clock = clock
        self._max_waits = max_waits
        self._increment = increment

    def __repr__(self) -> str:
        if self._lane == SCAN_LANE:
            return f"PgOutboundLimiter({self._marketplace!r}, lane='scan')"
        return f"PgOutboundLimiter({self._marketplace!r})"

    async def acquire(self, operation: str) -> float:
        rate = self._rates.get(operation)
        if rate is None and self._lane == SCAN_LANE:
            raise MarketplaceDisabled(
                marketplace_failure(
                    self._marketplace, ErrorCode.NOT_IMPLEMENTED, SCAN_LANE_WRITE_MESSAGE
                )
            )
        if rate is None:
            raise ValueError("unknown marketplace operation")
        key = bucket_key(self._marketplace, self._account, operation, self._lane)
        window = rate.per_s
        budget = min(self._max_waits * window, MAX_WAIT_S)
        waits = 0
        slept = 0.0
        while True:
            now = self._clock()
            start = math.floor(now / window) * window
            count = await self._increment(key, datetime.fromtimestamp(start, UTC))
            if count <= rate.calls:
                if rate.spaced:  # W3CA-27: send at the window's end, a full window after the last
                    await self._sleep(max(0.0, start + window - now))
                return start
            delay = start + window - now
            if waits >= self._max_waits or slept + delay > budget + _SLACK_S:
                raise RateLimited(
                    marketplace_failure(
                        self._marketplace,
                        ErrorCode.RATE_LIMITED,
                        "The outbound marketplace limit stayed full.",
                    )
                )
            waits += 1
            slept += delay
            await self._sleep(delay)
