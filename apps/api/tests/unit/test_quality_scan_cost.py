"""W3 SPEND-11: `QualitySummary.scan_cost`, without a database.

- An additive optional field: an old body with no `scan_cost` still validates (null).
- The tenant read (`analytics_quality`, `get_quality`) leaves it null.
- The platform read (`admin_quality`, `get_platform_quality`) fills it from `rollup.scan_cost` on
  the same platform session, for the requested range: money as 6-place strings, None cells null,
  the gate apart from the total; a None rollup (a range starting 90 or more days back) is null
  and the request still answers. Platform-wide even when one tenant is asked for.
- A statement timeout in the scan read is the analytics budget error (500 at the router).

Platform admin against tenant owner over HTTP is the [DB] test
`tests/integration/test_quality_api.py`."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from app.api.v1.examples import SUCCESS_EXAMPLES
from app.api.v1.schemas.analytics import SCAN_COST_ROWS, QualitySummary, ScanCostOut
from app.core.rbac import Principal
from app.repositories.quality import QualityRead
from app.services import quality
from app.services.analytics import DateRange
from app.workers import rollup
from app.workers.rollup import ScanCost, scan_cost_row

TODAY = date(2026, 12, 14)
TENANT = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000fa4e1")
OTHER = uuid.UUID("7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70")
ADMIN = Principal(uuid.uuid4(), TENANT, "admin", "staff@kuinn.example", "jti")


def _found() -> ScanCost:
    rows = [
        scan_cost_row("manual", scans=3, reused=1, failed=1, spend=Decimal("0.0123456")),
        *(
            scan_cost_row(r, scans=0, reused=0, failed=0, spend=Decimal("0"))
            for r in ("bulk", "monitor", "fix_verify")
        ),
    ]
    total = scan_cost_row(None, scans=3, reused=1, failed=1, spend=Decimal("0.0123456"))
    gate = scan_cost_row("creation_gate", scans=2, reused=0, failed=0, spend=Decimal("0.004"))
    return ScanCost(rows, gate, total)


def test_the_row_bound_is_the_rollups_reasons() -> None:
    assert len(rollup.SCAN_COST_REASONS) == SCAN_COST_ROWS


def test_old_body_without_the_field_validates_null() -> None:
    body = {k: v for k, v in SUCCESS_EXAMPLES["analytics_quality"].items() if k != "scan_cost"}
    assert QualitySummary.model_validate(body).scan_cost is None


def test_examples_validate() -> None:
    admin = QualitySummary.model_validate(SUCCESS_EXAMPLES["admin_quality"])
    assert admin.scan_cost is not None and len(admin.scan_cost.rows) == SCAN_COST_ROWS
    assert QualitySummary.model_validate(SUCCESS_EXAMPLES["analytics_quality"]).scan_cost is None


def test_body_shape() -> None:
    body = quality.scan_cost_body(_found())
    assert body is not None
    out = ScanCostOut.model_validate(body)
    manual = body["rows"][0]
    assert manual == {
        "reason": "manual",
        "scans": 3,
        "reused": 1,
        "failed": 1,
        "spend_usd": "0.012346",
        "per_scan_usd": "0.004115",
        "per_engine_scan_usd": "0.006173",
    }
    assert body["rows"][1]["per_scan_usd"] is None and body["rows"][1]["spend_usd"] == "0.000000"
    assert body["total"]["reason"] is None and out.gate is not None
    assert body["gate"]["spend_usd"] == "0.004000"
    assert quality.scan_cost_body(None) is None


def test_summary_of_the_tenant_read_is_null() -> None:
    period = DateRange(TODAY, TODAY)
    body = quality.summarize_quality(period, QualityRead())
    assert body["scan_cost"] is None
    assert QualitySummary.model_validate(body).scan_cost is None


class _Platform:
    """The platform session and the reads on it, faked."""

    def __init__(self, found: ScanCost | None, exc: Exception | None = None) -> None:
        self.found, self.exc = found, exc
        self.session = object()
        self.calls: list[tuple[Any, ...]] = []

    @asynccontextmanager
    async def rollup_session(self) -> AsyncIterator[Any]:
        yield self.session

    async def platform_quality(self, session: Any, lo: Any, hi: Any, tenant: Any) -> QualityRead:
        self.calls.append(("quality", session, tenant))
        return QualityRead()

    async def scan_cost(self, session: Any, start: date, end: date, *, today: date) -> Any:
        self.calls.append(("scan_cost", session, start, end, today))
        if self.exc is not None:
            raise self.exc
        return self.found


@asynccontextmanager
async def _free(_: Any) -> AsyncIterator[None]:
    yield


@pytest.fixture
def platform(monkeypatch: pytest.MonkeyPatch) -> Any:
    def install(found: ScanCost | None, exc: Exception | None = None) -> _Platform:
        fake = _Platform(found, exc)
        monkeypatch.setattr(rollup, "rollup_session", fake.rollup_session)
        monkeypatch.setattr(rollup, "scan_cost", fake.scan_cost)
        monkeypatch.setattr(quality, "platform_quality", fake.platform_quality)
        monkeypatch.setattr(quality, "inflight", _free)
        monkeypatch.setattr(quality, "utc_now", lambda: _midday())
        return fake

    return install


def _midday() -> Any:
    from datetime import UTC, datetime

    return datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize("tenant", [None, OTHER])
async def test_platform_read_fills_it_on_the_same_session(platform: Any, tenant: Any) -> None:
    fake = platform(_found())
    body = await quality.get_platform_quality(ADMIN, date(2026, 12, 1), TODAY, tenant)
    assert QualitySummary.model_validate(body).scan_cost is not None
    assert body["scan_cost"] == quality.scan_cost_body(_found())
    (_, s1, asked), (_, s2, start, end, today) = fake.calls
    assert s1 is s2 is fake.session and asked == tenant
    assert (start, end, today) == (date(2026, 12, 1), TODAY, TODAY)  # platform-wide, no tenant


async def test_platform_read_past_90_days_is_null(platform: Any) -> None:
    platform(None)
    body = await quality.get_platform_quality(ADMIN, date(2026, 9, 1), date(2026, 9, 30), None)
    assert body["scan_cost"] is None
    assert QualitySummary.model_validate(body).scan_cost is None


async def test_a_statement_timeout_is_the_budget_error(
    platform: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.repositories.analytics import AnalyticsBudgetError
    from sqlalchemy.exc import DBAPIError

    budget = AnalyticsBudgetError("analytics read budget exceeded")
    monkeypatch.setattr(quality, "_budget_error", lambda exc: budget)
    platform(None, DBAPIError("SELECT pg_sleep", {}, Exception("canceling statement")))
    with pytest.raises(AnalyticsBudgetError):
        await quality.get_platform_quality(ADMIN, None, None, None)


async def test_other_driver_errors_are_not_hidden(
    platform: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import DBAPIError

    monkeypatch.setattr(quality, "_budget_error", lambda exc: None)
    platform(None, DBAPIError("SELECT 1", {}, Exception("connection reset")))
    with pytest.raises(DBAPIError):
        await quality.get_platform_quality(ADMIN, None, None, None)
