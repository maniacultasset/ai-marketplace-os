"""W3 SPEND-05: the per-day series and the four breakdowns of `get_ai_spend`, in one bounded
transaction (fakes from `test_ai_spend_service`).

- One transaction: the unit of work is entered once; the snapshot (REPEATABLE READ) is asked for
  before anything else in it, then `bounded()`, then every read; nothing is read outside it.
- Sum-to-total: each breakdown (and each part of `by_agent`) must equal the days' total exactly,
  else `SpendMismatchError`; a day outside the range raises too.
- Days are zero-filled, oldest first; a NULL tag stays null; the SKU fold is `other`.
- The whole body validates as `AiSpendOut`.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from app.api.v1.schemas.analytics import AiSpendOut
from app.repositories.budget import (
    AgentSpendRow,
    DaySpendRow,
    FoldedSpend,
    TagSpend,
    TagSpendRow,
)
from app.services import ai_spend
from app.services.analytics import DateRange
from tests.unit.test_ai_spend_service import FROM, TODAY, _get, _install, _World

D1 = TODAY - timedelta(days=5)


def _world_with_spend() -> _World:
    world = _World()
    budget = world.budget
    budget.days = [
        DaySpendRow(D1, Decimal("0.300000"), Decimal("0.000000")),
        DaySpendRow(TODAY, Decimal("0.100000"), Decimal("0.020000")),
    ]
    budget.agents = [
        AgentSpendRow("content", Decimal("0.400000"), Decimal("0"), 3),
        AgentSpendRow("health", Decimal("0"), Decimal("0.020000"), 1),
    ]
    budget.tags = {
        "feature": TagSpend(
            [
                TagSpendRow("creation", Decimal("0.400000"), 3),
                TagSpendRow(None, Decimal("0.020000"), 1),
            ],
            None,
        ),
        "marketplace": TagSpend([TagSpendRow("amazon", Decimal("0.420000"), 4)], None),
        "sku": TagSpend(
            [
                TagSpendRow("KTEST-1", Decimal("0.300000"), 2),
                TagSpendRow(None, Decimal("0.020000"), 1),
            ],
            FoldedSpend(2, Decimal("0.100000"), 1),
        ),
    }
    return world


async def test_one_transaction_holds_every_read(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _world_with_spend()
    _install(monkeypatch, world)
    await _get()
    calls = world.calls
    assert calls.count("uow") == 1
    start = calls.index("uow")
    assert calls[start + 1 : start + 3] == ["one_snapshot", "bounded"]
    reads = [
        c for c in calls if c.startswith(("tenant_state", "health_scan", "scan_cap", "spend_"))
    ]
    assert all(calls.index(r) > start for r in reads) and len(reads) == 8
    # no read after the unit of work: the slot release is the last step
    assert calls[-1] == "inflight_release"


async def test_the_body_validates_and_days_are_zero_filled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _world_with_spend()
    _install(monkeypatch, world)
    body = await _get()
    out = AiSpendOut.model_validate(body)
    assert [d.day for d in out.days] == [FROM + timedelta(days=i) for i in range(7)]
    by_day = {d["day"]: d for d in body["days"]}
    assert by_day[D1] == {
        "day": D1,
        "drafting_spent_usd": "0.300000",
        "scan_spent_usd": "0.000000",
    }
    assert by_day[FROM] == {
        "day": FROM,
        "drafting_spent_usd": "0.000000",
        "scan_spent_usd": "0.000000",
    }
    assert body["by_agent"][1] == {
        "agent_name": "health",
        "drafting_spent_usd": "0.000000",
        "scan_spent_usd": "0.020000",
        "calls": 1,
    }
    assert body["by_feature"][1] == {"feature": None, "spent_usd": "0.020000", "calls": 1}
    assert body["by_marketplace"] == [
        {"marketplace": "amazon", "spent_usd": "0.420000", "calls": 4}
    ]
    assert body["by_sku"] == {
        "rows": [
            {"sku": "KTEST-1", "spent_usd": "0.300000", "calls": 2},
            {"sku": None, "spent_usd": "0.020000", "calls": 1},
        ],
        "other": {"skus": 2, "spent_usd": "0.100000", "calls": 1},
    }


async def test_nothing_spent_is_all_zero_and_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World()
    _install(monkeypatch, world)
    body = await _get(TODAY - timedelta(days=30), TODAY)
    AiSpendOut.model_validate(body)
    assert len(body["days"]) == 31
    assert {d["drafting_spent_usd"] for d in body["days"]} == {"0.000000"}
    assert body["by_agent"] == body["by_feature"] == body["by_marketplace"] == []
    assert body["by_sku"] == {"rows": [], "other": None}


@pytest.mark.parametrize("tag", ["feature", "marketplace", "sku"])
async def test_a_breakdown_off_by_one_micro_dollar_raises(
    monkeypatch: pytest.MonkeyPatch, tag: str
) -> None:
    world = _world_with_spend()
    spend = world.budget.tags[tag]
    first = spend.rows[0]
    world.budget.tags[tag] = TagSpend(
        [TagSpendRow(first.key, first.spent + Decimal("0.000001"), first.calls), *spend.rows[1:]],
        spend.other,
    )
    _install(monkeypatch, world)
    with pytest.raises(ai_spend.SpendMismatchError, match=f"by_{tag}"):
        await _get()
    assert world.calls[-1] == "inflight_release"


async def test_a_lost_sku_fold_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _world_with_spend()
    world.budget.tags["sku"] = TagSpend(world.budget.tags["sku"].rows, None)
    _install(monkeypatch, world)
    with pytest.raises(ai_spend.SpendMismatchError, match="by_sku"):
        await _get()


async def test_by_agent_parts_must_match_the_days_parts(monkeypatch: pytest.MonkeyPatch) -> None:
    # the same whole, but a scan run counted as drafting in by_agent
    world = _world_with_spend()
    world.budget.agents = [
        AgentSpendRow("content", Decimal("0.400000"), Decimal("0"), 3),
        AgentSpendRow("health", Decimal("0.020000"), Decimal("0"), 1),
    ]
    _install(monkeypatch, world)
    with pytest.raises(ai_spend.SpendMismatchError, match="by_agent"):
        await _get()


def test_check_sums_returns_the_exact_whole() -> None:
    reads = ai_spend.RangeReads(
        [DaySpendRow(TODAY, Decimal("0.0000005"), Decimal("0.0000005"))],
        [AgentSpendRow("content", Decimal("0.0000005"), Decimal("0.0000005"), 1)],
        {
            "feature": TagSpend([TagSpendRow(None, Decimal("0.000001"), 1)], None),
            "marketplace": TagSpend([TagSpendRow(None, Decimal("0.000001"), 1)], None),
            "sku": TagSpend([], FoldedSpend(1, Decimal("0.000001"), 1)),
        },
    )
    assert ai_spend.check_sums(reads) == Decimal("0.000001")


def test_a_day_outside_the_range_raises() -> None:
    period = DateRange(FROM, TODAY)
    with pytest.raises(ai_spend.SpendMismatchError, match="outside"):
        ai_spend.days_block(
            period, [DaySpendRow(TODAY + timedelta(days=1), Decimal(0), Decimal(0))]
        )


def test_days_block_order_and_single_day() -> None:
    period = DateRange(TODAY, TODAY)
    assert ai_spend.days_block(period, []) == [
        {"day": TODAY, "drafting_spent_usd": "0.000000", "scan_spent_usd": "0.000000"}
    ]
    span = DateRange(date(2026, 11, 30), date(2026, 12, 2))  # across a month end
    assert [d["day"] for d in ai_spend.days_block(span, [])] == [
        date(2026, 11, 30),
        date(2026, 12, 1),
        date(2026, 12, 2),
    ]


def test_tags_read_are_the_closed_three() -> None:
    assert ai_spend.TAGS == ("feature", "marketplace", "sku")


class _SnapshotSession:
    def __init__(self, begun: bool) -> None:
        self.begun = begun
        self.options: list[dict[str, str]] = []

    def in_transaction(self) -> bool:
        return self.begun

    async def connection(self, *, execution_options: dict[str, str]) -> None:
        self.options.append(execution_options)


async def test_one_snapshot_asks_for_repeatable_read_before_the_transaction() -> None:
    from uuid import uuid4

    from app.repositories.analytics import AnalyticsRepository

    fresh = _SnapshotSession(begun=False)
    await AnalyticsRepository(fresh, uuid4()).one_snapshot()  # type: ignore[arg-type]
    assert fresh.options == [{"isolation_level": "REPEATABLE READ"}]
    begun = _SnapshotSession(begun=True)
    with pytest.raises(RuntimeError, match="before the transaction"):
        await AnalyticsRepository(begun, uuid4()).one_snapshot()  # type: ignore[arg-type]
    assert begun.options == []
