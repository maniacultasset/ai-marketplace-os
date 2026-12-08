"""v2-3 T12 (AC5; D17): the scan budget. A scan is refused when the tenant's scan spend plus the
reservation passes its scan cap (`scan_tenant`) or the platform's passes the platform scan cap
(`scan_global`); a scan scope reaching the API is a 429 daily cap, never "AI credit paused"
(503); the two settings are positive and finite."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.core.config import Settings
from app.services.budget import (
    SCAN_BUDGET_MESSAGE,
    BudgetExceededError,
    CreditPausedError,
    refuse,
)
from app.workers import budget as worker_budget
from app.workers.budget import (
    HEALTH_SCAN_RESERVATION_USD,
    HealthScanLimits,
    health_scan_refusal,
)
from pydantic import ValidationError

TENANT = uuid.uuid4()
DAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 12, tzinfo=UTC)
LIMITS = HealthScanLimits(tenant_daily_usd=Decimal("0.50"), platform_daily_usd=Decimal("2.00"))


@pytest.fixture(autouse=True)
def _no_dotenv(clean_env: Path) -> None:
    """Boot from the given env only."""


BASE_ENV = {
    "APP_ENV": "local",
    "APP_ROLE": "worker",
    "DATABASE_URL": "postgresql+psycopg://postgres:postgres@localhost:5432/marketplace_os",
}


def _settings(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    for key, value in {**BASE_ENV, **env}.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None)


def _spend(monkeypatch: pytest.MonkeyPatch, own: str, override: str | None = None) -> None:
    class FakeBudget:
        def __init__(self, session: Any, tenant_id: uuid.UUID) -> None:
            pass

        async def health_scan_spend(self, day: date) -> Decimal:
            return Decimal(own)

        async def scan_cap(self, scan_cap: Decimal) -> Decimal:
            return scan_cap if override is None else min(scan_cap, Decimal(override))

    monkeypatch.setattr(worker_budget, "BudgetRepository", FakeBudget)


@pytest.mark.parametrize(
    ("own", "platform", "expected"),
    [
        ("0.497", "0", "scan_tenant"),
        ("0.495", "0", None),
        ("0", "1.996", "scan_global"),
        ("0", "1.995", None),
    ],
)
async def test_scan_caps(
    monkeypatch: pytest.MonkeyPatch, own: str, platform: str, expected: str | None
) -> None:
    _spend(monkeypatch, own)
    got = await health_scan_refusal(
        None,
        TENANT,
        DAY,
        LIMITS,
        HEALTH_SCAN_RESERVATION_USD,
        platform_spent=Decimal(platform),
    )
    assert got == expected


@pytest.mark.parametrize(
    ("override", "own", "expected"),
    [
        ("0", "0", "scan_tenant"),  # the brand's AI is switched off: scans stop too
        ("0.10", "0.095", None),
        ("0.10", "0.096", "scan_tenant"),  # the lower override is the brand's scan cap
        ("5", "0.495", None),  # a higher override never raises the scan cap
        ("5", "0.496", "scan_tenant"),
    ],
)
async def test_a_brand_cap_override_bounds_its_scans(
    monkeypatch: pytest.MonkeyPatch, override: str, own: str, expected: str | None
) -> None:
    _spend(monkeypatch, own, override)
    got = await health_scan_refusal(
        None, TENANT, DAY, LIMITS, HEALTH_SCAN_RESERVATION_USD, platform_spent=Decimal("0")
    )
    assert got == expected


def test_reservation_and_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Decimal("0.005") == HEALTH_SCAN_RESERVATION_USD
    limits = HealthScanLimits.from_settings(_settings(monkeypatch))
    assert limits == HealthScanLimits(Decimal("0.50"), Decimal("2.00"))


@pytest.mark.parametrize("scope", ["scan_tenant", "scan_global"])
def test_scan_scopes_are_429_not_503(scope: Any) -> None:
    """Week 1 item 7: the brand's own scan budget is its own typed scope (`scan`) with its own
    message, never the drafting budget's."""
    with pytest.raises(BudgetExceededError) as caught:
        refuse(scope, NOW)
    assert caught.value.scope == ("global" if scope == "scan_global" else "scan")
    if scope == "scan_tenant":
        assert caught.value.message == SCAN_BUDGET_MESSAGE
        assert str(caught.value) == "BUDGET_EXCEEDED"


def test_other_scopes_unchanged() -> None:
    with pytest.raises(BudgetExceededError):
        refuse("tenant", NOW)
    with pytest.raises(CreditPausedError):
        refuse("credit_exhausted", NOW)
    refuse(None, NOW)


@pytest.mark.parametrize("value", ["nan", "inf", "-1", "0", "", "abc"])
@pytest.mark.parametrize(
    "name", ["HEALTH_SCAN_DAILY_BUDGET_USD", "HEALTH_SCAN_TENANT_DAILY_BUDGET_USD"]
)
def test_settings_refuse_bad_values(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    _settings(monkeypatch)  # boots without the bad value
    with pytest.raises(ValidationError, match=name.lower()):
        _settings(monkeypatch, **{name: value})


def test_settings_read_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(
        monkeypatch,
        HEALTH_SCAN_DAILY_BUDGET_USD="3.5",
        HEALTH_SCAN_TENANT_DAILY_BUDGET_USD="0.25",
    )
    assert settings.health_scan_daily_budget_usd == Decimal("3.5")
    assert settings.health_scan_tenant_daily_budget_usd == Decimal("0.25")
