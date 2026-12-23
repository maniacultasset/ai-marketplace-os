"""How many items a bulk draft chunk may send (v2-2 T19; AC3; D6(c), B5).

`affordable = floor((cap - spent - reserved - HEADROOM - unstarted) / EST)`, floored at 0, for
the tenant and for the platform; the smaller wins.

- `EST` is `BULK_DRAFT_COST_ESTIMATE_USD` (USD 0.005 a draft: USD 3 a day is about 600).
- `HEADROOM` is `GENERATION_RESERVATION_USD` x `GENERATION_LIVE_JOBS_PER_TENANT` (0.02 x 10 =
  USD 0.20): a claim reserves USD 0.02 and is refused past the cap, so without it the last
  sends near the wall would be refused at claim and their listings would fail.
- `unstarted` prices the jobs `tenant_state` cannot see (it adds reservations only for jobs that
  started): every queued, not yet started job of a reserving kind, per `(kind, entity_type)`. A
  generation costs `EST`; a photo match (`image_compliance` on `photo_match`) the USD 0.01 its
  claim reserves; a queued scan the USD 0.005 its claim reserves (only the platform's count
  holds scans: a brand's count is its drafting kinds, as `tenant_state` is); any other pair the
  USD 0.02 reserve default.

Best effort (B5, a clause under the user's D6): the photo matches a chunk queues, a real cost
above `EST` and other spend starting between chunks are not known when the allowance is read;
the headroom absorbs small gaps.

`chunk_allowance` runs `admit` first, outside any unit of work (a refusal is `(0, "budget")` or
`(0, "ai_paused")`); then one short read-only tenant unit of work, closed before the platform
read (`app.workers.budget.global_room`), so no two pooled connections are held at once.

`gate_has_room` (M5-01) asks the same for one paid step of a draft's creation gate, on the same
reads: the step is refused unless every queued draft still fits at `EST`, plus the headroom. So a
bulk run near a cap loses scores, never drafts.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Final, Literal
from uuid import UUID

from mkos_schemas.enums import JobKind

from app.core.config import get_settings
from app.repositories.budget import BudgetState
from app.repositories.uow import tenant_uow
from app.workers.budget import (
    GENERATION_RESERVATION_USD,
    HEALTH_SCAN_RESERVATION_USD,
    PHOTO_MATCH_RESERVATION_USD,
    global_room,
)
from app.workers.policy import PHOTO_MATCH_ENTITY

BULK_DRAFT_COST_ESTIMATE_USD: Final = Decimal("0.005")
StopReason = Literal["budget", "ai_paused"]


def unstarted_usd(counts: Mapping[tuple[str, str], int], est: Decimal) -> Decimal:
    """The B5 price of the queued, unstarted jobs of every reserving kind."""
    total = Decimal(0)
    for (kind, entity_type), n in counts.items():
        if kind == JobKind.LISTING_GENERATE.value:
            each = est
        elif kind == JobKind.IMAGE_COMPLIANCE.value and entity_type == PHOTO_MATCH_ENTITY:
            each = PHOTO_MATCH_RESERVATION_USD
        elif kind == JobKind.HEALTH_SCAN.value:
            each = HEALTH_SCAN_RESERVATION_USD
        else:
            each = GENERATION_RESERVATION_USD
        total += each * n
    return total


def headroom() -> Decimal:
    return GENERATION_RESERVATION_USD * get_settings().generation_live_jobs_per_tenant


def affordable(state: BudgetState, unstarted: Decimal, est: Decimal, room: Decimal) -> int:
    """How many more items at `est` fit under `state.cap`, never negative."""
    if est <= 0:
        raise ValueError("the cost estimate must be positive")
    left = state.cap - state.spent - state.reserved - room - unstarted
    return max(0, math.floor(left / est))


async def _states(
    tenant_id: UUID, now: datetime, est: Decimal
) -> tuple[tuple[BudgetState, Decimal], tuple[BudgetState, Decimal]]:
    """The brand's and the platform's day, each with the price of its unstarted jobs."""
    from app.services.budget import tenant_state

    async with tenant_uow(tenant_id) as uow:
        own = await tenant_state(uow, now)
        own_unstarted = await uow.job_runs.count_unstarted_reserving()
    everyone, all_unstarted = await global_room(now)
    return (own, unstarted_usd(own_unstarted, est)), (everyone, unstarted_usd(all_unstarted, est))


async def chunk_allowance(tenant_id: UUID, now: datetime) -> tuple[int, StopReason | None]:
    """The items the next chunk may send, and why the run stops when it may send none."""
    from app.services.budget import admit

    refusal = await admit(tenant_id, now)
    if refusal is not None:
        return 0, ("budget" if refusal in ("tenant", "global") else "ai_paused")
    est, room = BULK_DRAFT_COST_ESTIMATE_USD, headroom()
    allowance = min(
        affordable(state, unstarted, est, room)
        for state, unstarted in await _states(tenant_id, now, est)
    )
    return allowance, (None if allowance > 0 else "budget")


async def gate_has_room(tenant_id: UUID, now: datetime, amount: Decimal) -> bool:
    """May a running draft's creation gate spend `amount` more (module docstring)? False while AI
    is paused too. Call it outside any unit of work."""
    from app.services.budget import admit

    if await admit(tenant_id, now, amount=amount) is not None:
        return False
    states = await _states(tenant_id, now, BULK_DRAFT_COST_ESTIMATE_USD)
    return all(affordable(state, unstarted, amount, headroom()) > 0 for state, unstarted in states)
