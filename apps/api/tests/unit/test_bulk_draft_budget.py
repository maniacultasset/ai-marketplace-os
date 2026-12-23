"""v2-2 T19 (AC3; D6(c), B5): how many items a bulk draft chunk may send.

`affordable = floor((cap - spent - reserved - headroom - unstarted) / est)`, never negative; the
unstarted jobs of every reserving kind are priced by what their claim reserves; the tenant and the
platform allowances are both read and the smaller wins; a refusal opens no unit of work."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.config import get_settings
from app.repositories.budget import BudgetState
from app.services import budget as service_budget
from app.services.bulk_draft import budget
from app.services.bulk_draft.budget import (
    BULK_DRAFT_COST_ESTIMATE_USD as EST,
)
from app.services.bulk_draft.budget import (
    affordable,
    chunk_allowance,
    headroom,
    unstarted_usd,
)
from hypothesis import given
from hypothesis import strategies as st

NOW = datetime(2026, 12, 5, 9, tzinfo=UTC)
TENANT = uuid.uuid4()
ROOM = Decimal("0.20")


def state(cap: str = "3", spent: str = "0", reserved: str = "0") -> BudgetState:
    return BudgetState(spent=Decimal(spent), reserved=Decimal(reserved), cap=Decimal(cap))


def test_headroom_is_one_reservation_per_live_slot() -> None:
    get_settings.cache_clear()
    assert headroom() == Decimal("0.02") * get_settings().generation_live_jobs_per_tenant
    assert Decimal("0.005") == EST


def test_full_day_is_560() -> None:
    assert affordable(state(), Decimal(0), EST, ROOM) == 560


def test_after_spend_is_120() -> None:
    assert affordable(state(spent="2.2"), Decimal(0), EST, ROOM) == 120


def test_headroom_exactly() -> None:
    """2b: room for the headroom plus one item is 1; the headroom alone is 0."""
    assert affordable(state(cap=str(ROOM + EST)), Decimal(0), EST, ROOM) == 1
    assert affordable(state(cap=str(ROOM)), Decimal(0), EST, ROOM) == 0


def test_unstarted_generations_take_their_share() -> None:
    off = unstarted_usd({("listing_generate", "listing"): 100}, EST)
    assert off == Decimal("0.5")
    assert affordable(state(), off, EST, ROOM) == 460


def test_photo_matches_and_other_kinds_are_priced_by_their_reservation() -> None:
    matches = unstarted_usd({("image_compliance", "photo_match"): 50}, EST)
    others = unstarted_usd({("image_compliance", "image"): 25}, EST)
    assert matches == others == Decimal("0.5")
    assert affordable(state(), matches, EST, ROOM) == 460
    assert unstarted_usd({("brand_embed", "brand_document"): 1}, EST) == Decimal("0.02")


def test_over_the_cap_is_zero_never_negative() -> None:
    assert affordable(state(spent="5"), Decimal(0), EST, ROOM) == 0
    with pytest.raises(ValueError):
        affordable(state(), Decimal(0), Decimal(0), ROOM)


def fakes(
    monkeypatch: pytest.MonkeyPatch,
    *,
    refusal: str | None = None,
    own: BudgetState | None = None,
    everyone: BudgetState | None = None,
) -> list[str]:
    events: list[str] = []

    async def admit(tenant: Any, now: Any) -> str | None:
        events.append("admit")
        return refusal

    async def tenant_state(uow: Any, now: Any) -> BudgetState:
        return own or state()

    class _Jobs:
        async def count_unstarted_reserving(self) -> dict[Any, int]:
            return {}

    @asynccontextmanager
    async def uow(*_: Any, **__: Any) -> Any:
        events.append("uow_open")
        yield SimpleNamespace(job_runs=_Jobs())
        events.append("uow_closed")

    async def room(now: Any) -> Any:
        events.append("global")
        return everyone or state(cap="20"), {}

    monkeypatch.setattr(service_budget, "admit", admit)
    monkeypatch.setattr(service_budget, "tenant_state", tenant_state)
    monkeypatch.setattr(budget, "tenant_uow", uow)
    monkeypatch.setattr(budget, "global_room", room)
    return events


async def test_the_smaller_of_tenant_and_platform_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    fakes(monkeypatch, own=state(cap="3"), everyone=state(cap="1"))
    assert await chunk_allowance(TENANT, NOW) == (160, None)
    fakes(monkeypatch, own=state(cap="1"), everyone=state(cap="20"))
    assert await chunk_allowance(TENANT, NOW) == (160, None)


@pytest.mark.parametrize(
    ("refusal", "reason"), [("tenant", "budget"), ("global", "budget"), ("credit", "ai_paused")]
)
async def test_a_refusal_opens_no_unit_of_work(
    monkeypatch: pytest.MonkeyPatch, refusal: str, reason: str
) -> None:
    events = fakes(monkeypatch, refusal=refusal)
    assert await chunk_allowance(TENANT, NOW) == (0, reason)
    assert events == ["admit"]


async def test_tenant_uow_closes_before_the_platform_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events = fakes(monkeypatch)
    await chunk_allowance(TENANT, NOW)
    assert events == ["admit", "uow_open", "uow_closed", "global"]


async def test_no_room_stops_for_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    fakes(monkeypatch, own=state(spent="3"))
    assert await chunk_allowance(TENANT, NOW) == (0, "budget")


amounts = st.decimals(min_value=0, max_value=5, places=3, allow_nan=False, allow_infinity=False)


@given(spent=amounts, more=amounts, unstarted=st.integers(0, 500), extra=st.integers(0, 500))
def test_monotone(spent: Decimal, more: Decimal, unstarted: int, extra: int) -> None:
    """7: more spend, or more unstarted jobs of any kind, never gives a larger allowance."""
    base = affordable(
        state(spent=str(spent)),
        unstarted_usd({("listing_generate", "listing"): unstarted}, EST),
        EST,
        ROOM,
    )
    worse_spend = affordable(
        state(spent=str(spent + more)),
        unstarted_usd({("listing_generate", "listing"): unstarted}, EST),
        EST,
        ROOM,
    )
    worse_queue = affordable(
        state(spent=str(spent)),
        unstarted_usd(
            {("listing_generate", "listing"): unstarted, ("image_compliance", "x"): extra}, EST
        ),
        EST,
        ROOM,
    )
    assert worse_spend <= base and worse_queue <= base


# ---- M5-01: the creation gate gives way to the queued drafts ----


def gate_world(
    monkeypatch: pytest.MonkeyPatch,
    *,
    own: BudgetState,
    everyone: BudgetState,
    queued: int = 0,
    all_queued: int = 0,
    refusal: str | None = None,
) -> None:
    fakes(monkeypatch, own=own)

    async def admit(tenant: Any, now: Any, *, amount: Decimal) -> str | None:
        return refusal

    class _Jobs:
        async def count_unstarted_reserving(self) -> dict[Any, int]:
            return {("listing_generate", "listing"): queued}

    @asynccontextmanager
    async def uow(*_: Any, **__: Any) -> Any:
        yield SimpleNamespace(job_runs=_Jobs())

    async def room(now: Any) -> Any:
        return everyone, {("listing_generate", "listing"): all_queued}

    monkeypatch.setattr(service_budget, "admit", admit)
    monkeypatch.setattr(budget, "tenant_uow", uow)
    monkeypatch.setattr(budget, "global_room", room)


STEP = Decimal("0.001")


@pytest.mark.parametrize(
    ("own", "queued", "everyone", "all_queued", "room"),
    [
        ("3", 199, "20", 199, True),
        # 200 drafts at 0.005 and the 0.20 headroom are 1.20: the step needs 0.001 on top
        ("1.201", 200, "20", 200, True),
        ("1.2009", 200, "20", 200, False),
        ("3", 200, "1.2009", 200, False),
        ("3", 0, "20", 4000, False),
    ],
)
async def test_the_gate_spends_only_what_the_queued_drafts_leave(
    monkeypatch: pytest.MonkeyPatch,
    own: str,
    queued: int,
    everyone: str,
    all_queued: int,
    room: bool,
) -> None:
    gate_world(
        monkeypatch,
        own=state(cap=own),
        everyone=state(cap=everyone),
        queued=queued,
        all_queued=all_queued,
    )
    assert await budget.gate_has_room(TENANT, NOW, STEP) is room


@pytest.mark.parametrize("refusal", ["tenant", "global", "credit_exhausted", "key_invalid"])
async def test_a_refusal_leaves_the_gate_no_room(
    monkeypatch: pytest.MonkeyPatch, refusal: str
) -> None:
    gate_world(monkeypatch, own=state(), everyone=state(cap="20"), refusal=refusal)
    assert not await budget.gate_has_room(TENANT, NOW, STEP)
