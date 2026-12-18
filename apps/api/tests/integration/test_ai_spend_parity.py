"""[DB] W3 SPEND-07: the spend view's body equals the repository reads on the same database (run
in the W3 Docker batch; modelled on `test_rollup_budget_parity.py`).

Each world seeds `job_runs` and `agent_runs` through `ai_spend_support`, reads
`GET /analytics/ai-spend` over HTTP as the brand's owner, then reads the same day and range
straight from the repositories (`BudgetRepository.tenant_state`, `health_scan_spend`, `scan_cap`,
`spend_by_day`, `spend_by_agent`, `spend_by_tag`) and from `admit`, and compares them figure by
figure. The v12 rules (decision 18(a)):

- `brand` is the drafting day only (`tenant_state`: spent, reserved, the cap override else the
  default); a scan job's runs and its open reservation are never in it;
- `scans` is `health_scan_spend` (monitor rescans and open scan reservations included) against
  `scan_cap` (the scan limit, or the brand's override when lower);
- `total` is `brand.used + scans.used`, with no cap of its own;
- a creation-gate `health` run inside a `listing_generate` job is drafting, not scan spend;
- `next_generation` maps `admit`'s refusal; the body holds no platform amount.

The worlds:
1. the brand's cap override (1.00) against the default; the override also lowers the scan cap;
2. spend either side of UTC midnight: only today's counts in `brand`, the days split them;
3. a terminal job whose reservation was zeroed adds nothing; a running one's hold counts;
4. a creation-gate run inside `listing_generate` counts in `brand`, not in `scans`;
5. a reused scan (its job result names `reused_scan_id`, no run) adds 0 to `scans`;
6. used = cap - 0.001: `brand.reached` false and `next_generation` = `brand_cap`, and a real
   `POST /listings/generate` in the same world answers 429 `BUDGET_EXCEEDED`;
7. the platform cap reached by another brand: `platform_cap`, and no platform figure in the body;
8. AI paused (`credit_exhausted`, `key_invalid`): `paused`, still 200.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest

from .ai_spend_support import generate_job, run, scan_job
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world

__all__ = ["gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
URL = "/api/v1/analytics/ai-spend"
OWNER = "owner@acme.test"
SCAN_LIMIT = "0.500000"


def _midnight(day: date) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=UTC)


def _today() -> date:
    return datetime.now(UTC).date()


def _early() -> datetime:
    return _midnight(_today()) + timedelta(seconds=1)


@pytest.fixture(autouse=True)
def spend_view_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("AI_SPEND_VIEW_ENABLED", "on")
    monkeypatch.setenv("LLM_TENANT_DAILY_BUDGET_USD", "3")
    monkeypatch.setenv("HEALTH_SCAN_TENANT_DAILY_BUDGET_USD", SCAN_LIMIT)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _hdrs(world: GenWorld, email: str = OWNER) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key", None)
    return out


async def _body(api: httpx.AsyncClient, world: GenWorld, **params: str) -> dict[str, Any]:
    response = await api.get(URL, headers=_hdrs(world), params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _usd(value: Decimal) -> str:
    return format(value.quantize(Decimal("0.000001")), "f")


async def _repo_reads(tenant: uuid.UUID, start: date, end: date) -> dict[str, Any]:
    """The same figures read straight from the repositories and `admit`, outside the service."""
    from app.repositories.uow import tenant_uow
    from app.services.budget import admit, tenant_default_cap

    today = _today()
    async with tenant_uow(tenant) as uow:
        state = await uow.budget.tenant_state(today, default_cap=tenant_default_cap())
        scans = Decimal(await uow.budget.health_scan_spend(today))
        scan_cap = Decimal(await uow.budget.scan_cap(Decimal(SCAN_LIMIT)))
        days = await uow.budget.spend_by_day(start, end)
        agents = await uow.budget.spend_by_agent(start, end)
        tags = {
            t: await uow.budget.spend_by_tag(t, start, end)
            for t in ("feature", "marketplace", "sku")
        }
    refusal = await admit(tenant, datetime.now(UTC))
    return {
        "state": state,
        "scans": scans,
        "scan_cap": scan_cap,
        "days": days,
        "agents": agents,
        "tags": tags,
        "refusal": refusal,
    }


def _assert_parity(body: dict[str, Any], reads: dict[str, Any]) -> None:
    from app.services.ai_spend import next_generation

    state, scans, scan_cap = reads["state"], reads["scans"], reads["scan_cap"]
    assert body["brand"] == {
        "spent_usd": _usd(state.spent),
        "reserved_usd": _usd(state.reserved),
        "used_usd": _usd(state.used),
        "cap_usd": _usd(state.cap),
        "remaining_usd": _usd(max(state.cap - state.used, Decimal(0))),
        "reached": state.used >= state.cap,
    }
    assert body["scans"] == {
        "spent_usd": None,
        "reserved_usd": None,
        "used_usd": _usd(scans),
        "cap_usd": _usd(scan_cap),
        "remaining_usd": _usd(max(scan_cap - scans, Decimal(0))),
        "reached": scans >= scan_cap,
    }
    assert body["total"] == {"used_usd": _usd(state.used + scans)}
    assert body["next_generation"] == next_generation(reads["refusal"])
    found = {row.day.isoformat(): row for row in reads["days"]}
    for day in body["days"]:
        row = found.pop(day["day"], None)
        drafting = row.drafting_spent if row else Decimal(0)
        scan = row.scan_spent if row else Decimal(0)
        assert (day["drafting_spent_usd"], day["scan_spent_usd"]) == (_usd(drafting), _usd(scan))
    assert found == {}, "a repository day the body left out"
    assert body["by_agent"] == [
        {
            "agent_name": a.agent_name,
            "drafting_spent_usd": _usd(a.drafting_spent),
            "scan_spent_usd": _usd(a.scan_spent),
            "calls": a.calls,
        }
        for a in reads["agents"]
    ]
    for tag in ("feature", "marketplace"):
        assert body[f"by_{tag}"] == [
            {tag: r.key, "spent_usd": _usd(r.spent), "calls": r.calls}
            for r in reads["tags"][tag].rows
        ]
    sku = reads["tags"]["sku"]
    assert body["by_sku"]["rows"] == [
        {"sku": r.key, "spent_usd": _usd(r.spent), "calls": r.calls} for r in sku.rows
    ]
    assert (body["by_sku"]["other"] is None) is (sku.other is None)


async def _check(api: httpx.AsyncClient, world: GenWorld, **params: str) -> dict[str, Any]:
    body = await _body(api, world, **params)
    reads = await _repo_reads(
        world.tenant("acme"), date.fromisoformat(body["from"]), date.fromisoformat(body["to"])
    )
    _assert_parity(body, reads)
    return body


def _cap_override(world: GenWorld, slug: str, cap: str | None) -> None:
    world.conn.execute(
        "UPDATE tenants SET llm_daily_budget_usd = %s WHERE id = %s", [cap, world.tenant(slug)]
    )


async def test_cap_override_against_the_default(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    conn, acme = gen_world.conn, gen_world.tenant("acme")
    run(conn, acme, "0.250000", _early(), feature="creation")
    default = await _check(api, gen_world)
    assert default["brand"]["cap_usd"] == "3.000000" and default["scans"]["cap_usd"] == SCAN_LIMIT
    _cap_override(gen_world, "acme", "1.00")
    lowered = await _check(api, gen_world)
    assert lowered["brand"]["cap_usd"] == "1.000000"
    assert lowered["scans"]["cap_usd"] == SCAN_LIMIT  # 0.50 is still the lower one
    _cap_override(gen_world, "acme", "0.20")
    both = await _check(api, gen_world)
    assert both["scans"]["cap_usd"] == "0.200000"  # the override lowers the scan cap too


async def test_spend_either_side_of_utc_midnight(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    conn, acme = gen_world.conn, gen_world.tenant("acme")
    midnight = _midnight(_today())
    run(conn, acme, "0.400000", midnight - timedelta(seconds=1))
    run(conn, acme, "0.100000", midnight)
    body = await _check(api, gen_world)
    assert body["brand"]["spent_usd"] == "0.100000"
    assert [d["drafting_spent_usd"] for d in body["days"][-2:]] == ["0.400000", "0.100000"]


async def test_reservations_live_and_zeroed(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    conn, acme = gen_world.conn, gen_world.tenant("acme")
    generate_job(conn, acme, at=_early(), status="succeeded", reserved="0")
    generate_job(conn, acme, at=_early(), status="running", reserved="0.050000")
    scan_job(conn, acme, at=_early(), status="running", reserved="0.020000")
    body = await _check(api, gen_world)
    assert body["brand"]["reserved_usd"] == "0.050000"  # the scan's hold is not drafting
    assert body["scans"]["used_usd"] == "0.020000"  # it is the scan day's


async def test_gate_run_is_drafting_and_monitor_rescan_is_scan(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    conn, acme = gen_world.conn, gen_world.tenant("acme")
    gen = generate_job(conn, acme, at=_early())
    monitor = scan_job(conn, acme, at=_early(), reason="monitor")
    run(conn, acme, "0.003000", _early(), job=gen, agent="health", feature="creation")
    run(conn, acme, "0.007000", _early(), job=monitor, agent="health", feature="health_scan")
    body = await _check(api, gen_world)
    assert body["brand"]["spent_usd"] == "0.003000"
    assert body["scans"]["used_usd"] == "0.007000"
    assert body["total"]["used_usd"] == "0.010000"


async def test_reused_scan_adds_nothing(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    conn, acme = gen_world.conn, gen_world.tenant("acme")
    first = scan_job(conn, acme, at=_early())
    run(conn, acme, "0.004000", _early(), job=first, agent="health", feature="health_scan")
    scan_job(conn, acme, at=_early(), reused=True)  # no run: it reused the first one's result
    body = await _check(api, gen_world)
    assert body["scans"]["used_usd"] == "0.004000"


async def test_less_than_one_hold_left_is_brand_cap(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    conn, acme = gen_world.conn, gen_world.tenant("acme")
    _cap_override(gen_world, "acme", "1.00")
    run(conn, acme, "0.999000", _early())
    body = await _check(api, gen_world)
    assert body["brand"]["reached"] is False and body["brand"]["remaining_usd"] == "0.001000"
    assert body["next_generation"] == "brand_cap"
    # the same world refuses a real generation: the view's `brand_cap` is what `POST` answers
    product = gen_world.scalar("SELECT id FROM products WHERE tenant_id = %s LIMIT 1", [acme])
    assert product is not None
    refused = await api.post(
        "/api/v1/listings/generate",
        headers=gen_world.headers(OWNER),
        json={"product_id": str(product), "marketplace": "amazon"},
    )
    assert refused.status_code == 429, refused.text
    assert refused.json()["error"]["type"] == "BUDGET_EXCEEDED"


async def test_platform_cap_reached_by_another_brand(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("LLM_DAILY_BUDGET_USD", "5")
    get_settings.cache_clear()
    run(gen_world.conn, gen_world.tenant("bharat"), "5.000000", _early())
    body = await _check(api, gen_world)
    assert body["next_generation"] == "platform_cap"
    assert body["brand"]["used_usd"] == "0.000000"
    assert "5.000000" not in json.dumps(body)  # no platform figure


@pytest.mark.parametrize("reason", ["credit_exhausted", "key_invalid"])
async def test_ai_paused_is_paused_not_500(
    api: httpx.AsyncClient, gen_world: GenWorld, reason: str, credit_reset: None
) -> None:
    """The pause is cleared again after the test (`credit_reset`), so no later test on the worker
    reads AI paused."""
    gen_world.conn.execute(
        "UPDATE ai_credit_state SET paused_reason = %s, paused_at = now()", [reason]
    )
    body = await _check(api, gen_world)
    assert body["next_generation"] == "paused"


async def test_a_full_range_with_tags(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    conn, acme = gen_world.conn, gen_world.tenant("acme")
    today = _today()
    for back in (0, 3, 30):
        at = _midnight(today - timedelta(days=back)) + timedelta(hours=1)
        run(conn, acme, "0.010000", at, feature="creation", marketplace="amazon", sku=f"S-{back}")
        run(conn, acme, "0.001000", at, feature="bulk", marketplace="flipkart")
    body = await _check(api, gen_world, **{"from": (today - timedelta(days=30)).isoformat()})
    assert len(body["days"]) == 31
