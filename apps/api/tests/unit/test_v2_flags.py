"""v2-0 T20 (AC15; M1-02): the V2 switch values and the pilot scope.

`LISTING_HEALTH_ENABLED` is `off|pilot|on` (the old `true`/`false` spelling still parses);
`V2_PILOT_TENANT_IDS` names the tenants a `pilot` switch is on for. Every gate asks
`v2_feature_on(switch, tenant_id, settings)`, never the setting itself: the string `off` is truthy.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from app.core.config import Settings, V2SwitchValue
from app.core.flags import V2_SWITCHES, v2_feature_on, v2_pilot_tenants
from tests.unit.test_config import abort, boot

PILOT = uuid.UUID("6a0f1e2d-3c4b-4a59-8e7f-1a2b3c4d5e6f")
OTHER = uuid.UUID("7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70")
BASE = {"APP_ENV": "local", "APP_ROLE": "shell"}
SWITCH_VALUE: object = V2SwitchValue


def _boot(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    return boot(monkeypatch, **BASE, **env)


def test_defaults_are_off_with_no_pilot(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _boot(monkeypatch)
    assert loaded.listing_health_enabled == "off"
    assert loaded.v2_pilot_tenant_ids == frozenset()
    assert v2_feature_on("LISTING_HEALTH_ENABLED", PILOT, loaded) is False


@pytest.mark.parametrize(
    ("value", "listed", "other"),
    [("off", False, False), ("pilot", True, False), ("on", True, True)],
)
def test_value_by_tenant(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, value: str, listed: bool, other: bool
) -> None:
    loaded = _boot(monkeypatch, LISTING_HEALTH_ENABLED=value, V2_PILOT_TENANT_IDS=str(PILOT))
    assert v2_feature_on("LISTING_HEALTH_ENABLED", PILOT, loaded) is listed
    assert v2_feature_on("LISTING_HEALTH_ENABLED", OTHER, loaded) is other


@pytest.mark.parametrize(
    ("raw", "parsed"),
    [
        ("true", "on"),
        ("false", "off"),
        ("TRUE", "on"),
        ("False", "off"),
        ("On", "on"),
        ("pilot ", "pilot"),
        (" off", "off"),
    ],
)
def test_spellings_that_parse(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, raw: str, parsed: str
) -> None:
    # The rule: trimmed and case-folded; `true`/`false` map to `on`/`off`; nothing else.
    assert _boot(monkeypatch, LISTING_HEALTH_ENABLED=raw).listing_health_enabled == parsed


@pytest.mark.parametrize("raw", ["yes", "1", "0", "", "enabled", "pilots", "of f"])
def test_spellings_that_refuse_boot(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    message = abort(monkeypatch, **BASE, LISTING_HEALTH_ENABLED=raw)
    assert "listing_health_enabled" in message.lower()


def test_python_bools_map(clean_env: Path) -> None:
    on = Settings(_env_file=None, app_env="local", listing_health_enabled=True)
    off = Settings(_env_file=None, app_env="local", listing_health_enabled=False)
    assert (on.listing_health_enabled, off.listing_health_enabled) == ("on", "off")


def test_pilot_ids_parse_a_comma_list(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _boot(monkeypatch, V2_PILOT_TENANT_IDS=f" {PILOT} ,{OTHER},,{str(PILOT).upper()}")
    assert loaded.v2_pilot_tenant_ids == frozenset({PILOT, OTHER})
    assert v2_pilot_tenants(loaded) == frozenset({PILOT, OTHER})


@pytest.mark.parametrize("raw", ["", " ", ","])
def test_blank_pilot_list_is_empty(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    assert _boot(monkeypatch, V2_PILOT_TENANT_IDS=raw).v2_pilot_tenant_ids == frozenset()


@pytest.mark.parametrize("raw", ["not-a-uuid", f"{PILOT},test", f"{PILOT};{OTHER}", "123"])
def test_malformed_pilot_id_refuses_boot(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    message = abort(monkeypatch, **BASE, V2_PILOT_TENANT_IDS=raw)
    assert "v2_pilot_tenant_ids" in message.lower()


def test_pilot_with_an_empty_list_is_off_for_everyone(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded = _boot(monkeypatch, LISTING_HEALTH_ENABLED="pilot")
    assert not any(v2_feature_on("LISTING_HEALTH_ENABLED", t, loaded) for t in (PILOT, OTHER))


def test_switch_set_equals_the_switch_settings() -> None:
    # No member count: a later step appends its own name and its own field, and either one alone
    # goes red here.
    fields = {
        name.upper()
        for name, info in Settings.model_fields.items()
        if info.annotation == SWITCH_VALUE
    }
    assert set(V2_SWITCHES) == fields
    assert len(V2_SWITCHES) == len(set(V2_SWITCHES))
    assert "LISTING_HEALTH_ENABLED" in V2_SWITCHES


def test_unknown_switch_is_refused(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _boot(monkeypatch, LISTING_HEALTH_ENABLED="on")
    with pytest.raises(ValueError, match="not a V2 switch"):
        v2_feature_on("AMAZON_PUBLISH_ENABLED", PILOT, loaded)  # type: ignore[arg-type]
