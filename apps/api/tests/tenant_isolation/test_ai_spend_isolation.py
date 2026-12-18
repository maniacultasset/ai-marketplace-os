"""W3 SPEND-08 [DB]: the brand's AI spend view as `app_rw` on `mos_iso`, under FORCE RLS (run in
the W3 Docker batch).

Tenant B's spend, scan jobs, agents, features, marketplaces and SKUs never appear in tenant A's
body (every field: `brand`, `scans`, `total`, `days`, `by_agent`, `by_feature`,
`by_marketplace`, `by_sku`), nor in A's repository reads. One of A's runs that names B's scan job
is never A's scan spend (B's job is not A's). B's figures are reachable only through B's own
tenant id. The roles that read it (Q27: owner, admin, operator, reviewer) are proven over HTTP in
`tests/integration/test_ai_spend_api_limits.py`."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import psycopg
import pytest
from tests.integration import factories as f
from tests.integration.ai_spend_support import run, scan_job

pytestmark = [pytest.mark.tenant_isolation, pytest.mark.usefixtures("iso_settings")]
Conn = psycopg.Connection[tuple[object, ...]]
B_AMOUNTS = ("7.770000", "5.550000", "13.320000")


def _early() -> datetime:
    now = datetime.now(UTC)
    return datetime.combine(now.date(), datetime.min.time(), tzinfo=UTC) + timedelta(seconds=1)


@pytest.fixture
def tenants(clean_tenants: None, admin_conn: Conn) -> dict[str, UUID]:
    at = _early()
    acme, bharat = f.tenant(admin_conn), f.tenant(admin_conn)
    run(admin_conn, acme, "0.100000", at, feature="creation", marketplace="amazon", sku="A-1")
    theirs = scan_job(admin_conn, bharat, at=at, reserved="0.317000", status="running")
    run(admin_conn, bharat, "7.770000", at, job=theirs, agent="health", feature="health_scan")
    run(admin_conn, bharat, "5.550000", at, agent="keyword", marketplace="flipkart", sku="B-ONLY")
    # one of acme's runs names bharat's scan job: never acme's scan spend
    run(admin_conn, acme, "0.020000", at, job=theirs, agent="health")
    return {"acme": acme, "bharat": bharat}


@pytest.fixture
def spend_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The switch on, and the admission (the kill switch's own read, proven in its suites)
    admitting."""
    from app.core.config import get_settings

    async def admit(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setenv("AI_SPEND_VIEW_ENABLED", "on")
    monkeypatch.setattr("app.services.ai_spend.admit", admit)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _body(tenant: UUID) -> dict[str, Any]:
    from app.services.ai_spend import get_ai_spend

    return await get_ai_spend(tenant, None, None, None)


async def test_iso_b_never_in_a(tenants: dict[str, UUID], spend_on: None) -> None:
    mine = await _body(tenants["acme"])
    text = json.dumps(mine, default=str)
    for leak in (*B_AMOUNTS, "0.317000", "B-ONLY", "flipkart", "keyword"):
        assert leak not in text, leak
    assert mine["brand"]["spent_usd"] == "0.120000"
    assert mine["scans"]["used_usd"] == "0.000000"  # B's job and its hold are not A's
    assert mine["total"]["used_usd"] == "0.120000"
    assert mine["days"][-1] == {
        "day": mine["day"],
        "drafting_spent_usd": "0.120000",
        "scan_spent_usd": "0.000000",
    }
    assert {a["agent_name"] for a in mine["by_agent"]} == {"content", "health"}
    assert {r["sku"] for r in mine["by_sku"]["rows"]} == {"A-1", None}


async def test_iso_b_through_its_own_tenant_only(tenants: dict[str, UUID], spend_on: None) -> None:
    theirs = await _body(tenants["bharat"])
    assert theirs["brand"]["spent_usd"] == "5.550000"  # drafting only
    assert theirs["scans"]["used_usd"] == "8.087000"  # 7.77 spent + 0.317 held
    assert {a["agent_name"] for a in theirs["by_agent"]} == {"health", "keyword"}
    assert "A-1" not in json.dumps(theirs, default=str)


async def test_iso_repository_reads_see_own_rows_only(tenants: dict[str, UUID]) -> None:
    from app.repositories.uow import tenant_uow

    today = datetime.now(UTC).date()
    async with tenant_uow(tenants["acme"]) as uow:
        days = await uow.budget.spend_by_day(today, today)
        agents = await uow.budget.spend_by_agent(today, today)
        skus = await uow.budget.spend_by_tag("sku", today, today)
        scans = await uow.budget.health_scan_spend(today)
    assert [(d.drafting_spent, d.scan_spent) for d in days] == [(Decimal("0.12"), Decimal("0"))]
    assert sorted(a.agent_name for a in agents) == ["content", "health"]
    assert {r.key for r in skus.rows} == {"A-1", None} and skus.spent == Decimal("0.12")
    assert scans == 0
