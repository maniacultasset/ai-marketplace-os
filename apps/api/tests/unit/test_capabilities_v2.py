"""v2-0 T23 (AC15; M1-02): the V2 tenant capabilities are computed per tenant.

`TenantCapabilitiesOut.listing_health_enabled` says whether Listing Health is on for the caller's
tenant (`v2_feature_on`), so a pilot tenant sees it and every other tenant does not.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from app.api.v1.routers.tenants import capabilities_out
from app.api.v1.schemas.tenants import TenantCapabilitiesOut
from app.core.config import get_settings
from app.core.flags import V2_SWITCHES

TENANT_A = uuid.UUID("6a0f1e2d-3c4b-4a59-8e7f-1a2b3c4d5e6f")
TENANT_B = uuid.UUID("7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70")


@pytest.fixture
def env(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("APP_ROLE", "shell")
    yield monkeypatch
    get_settings.cache_clear()


def _set(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()


def test_off_by_default(env: pytest.MonkeyPatch) -> None:
    _set(env)
    assert capabilities_out(TENANT_A).listing_health_enabled is False


def test_on_for_every_tenant(env: pytest.MonkeyPatch) -> None:
    _set(env, LISTING_HEALTH_ENABLED="on")
    assert capabilities_out(TENANT_A).listing_health_enabled is True
    assert capabilities_out(TENANT_B).listing_health_enabled is True


def test_pilot_only_for_a_listed_tenant(env: pytest.MonkeyPatch) -> None:
    _set(env, LISTING_HEALTH_ENABLED="pilot", V2_PILOT_TENANT_IDS=str(TENANT_A))
    assert capabilities_out(TENANT_A).listing_health_enabled is True
    # tenant B never sees tenant A's pilot
    assert capabilities_out(TENANT_B).listing_health_enabled is False


def test_off_string_is_never_on(env: pytest.MonkeyPatch) -> None:
    _set(env, LISTING_HEALTH_ENABLED="off", V2_PILOT_TENANT_IDS=str(TENANT_A))
    assert capabilities_out(TENANT_A).listing_health_enabled is False


def test_every_v2_switch_has_a_capability_that_follows_it(env: pytest.MonkeyPatch) -> None:
    fields = set(TenantCapabilitiesOut.model_fields)
    assert {s.lower() for s in V2_SWITCHES} <= fields
    _set(env, **dict.fromkeys(V2_SWITCHES, "pilot"), V2_PILOT_TENANT_IDS=str(TENANT_A))
    listed = capabilities_out(TENANT_A).model_dump()
    other = capabilities_out(TENANT_B).model_dump()
    for switch in V2_SWITCHES:
        assert listed[switch.lower()] is True, switch
        assert other[switch.lower()] is False, switch


def test_capability_is_optional_and_false_by_default() -> None:
    spec = TenantCapabilitiesOut.model_json_schema()
    assert "listing_health_enabled" not in spec.get("required", [])
    assert spec["properties"]["listing_health_enabled"]["default"] is False
