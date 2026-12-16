"""v2-4 gate (V2-W2 design 6.4): monitoring is on for a tenant only when `MONITORING_ENABLED`
and `LISTING_HEALTH_ENABLED` are both on for it, each read through `v2_feature_on`; the stop
names the switch that stopped it."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.core.config import Settings
from app.services.monitoring.gate import monitoring_gate, monitoring_on

PILOT = uuid.UUID("6a0f1e2d-3c4b-4a59-8e7f-1a2b3c4d5e6f")
OTHER = uuid.UUID("7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70")


def _settings(**values: Any) -> Settings:
    return Settings(_env_file=None, app_env="local", v2_pilot_tenant_ids={PILOT}, **values)


@pytest.mark.parametrize(
    ("monitoring", "health", "tenant", "stop"),
    [
        ("off", "on", PILOT, "switch_off"),
        ("off", "off", PILOT, "switch_off"),
        ("on", "off", PILOT, "health_off"),
        ("pilot", "on", OTHER, "switch_off"),
        ("on", "pilot", OTHER, "health_off"),
        ("pilot", "pilot", PILOT, None),
        ("on", "on", OTHER, None),
    ],
)
def test_gate(monitoring: str, health: str, tenant: uuid.UUID, stop: str | None) -> None:
    s = _settings(monitoring_enabled=monitoring, listing_health_enabled=health)
    assert monitoring_gate(tenant, s) == stop
    assert monitoring_on(tenant, s) is (stop is None)


def test_the_default_is_off() -> None:
    assert monitoring_gate(PILOT, Settings(_env_file=None, app_env="local")) == "switch_off"
