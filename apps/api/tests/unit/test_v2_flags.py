"""v2-0 T20 (AC15; M1-02): the V2 switch values and the pilot scope.

`LISTING_HEALTH_ENABLED` is `off|pilot|on` (the old `true`/`false` spelling still parses);
`V2_PILOT_TENANT_IDS` names the tenants a `pilot` switch is on for. Every gate asks
`v2_feature_on(switch, tenant_id, settings)`, never the setting itself: the string `off` is truthy.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, get_args

import pytest
from app.core.config import Settings, V2SwitchValue
from app.core.flags import V2_SWITCHES, v2_feature_on, v2_pilot_tenants
from pydantic import ValidationError
from pydantic.functional_validators import BeforeValidator
from tests.unit.test_config import abort, boot

PILOT = uuid.UUID("6a0f1e2d-3c4b-4a59-8e7f-1a2b3c4d5e6f")
OTHER = uuid.UUID("7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70")
BASE = {"APP_ENV": "local", "APP_ROLE": "shell"}
# Pydantic keeps the bare Literal as a field's `annotation` and the Annotated validator in its
# `metadata`, so a switch field is found by the Literal and then checked for the validator.
SWITCH_LITERAL: object = get_args(V2SwitchValue)[0]


def _boot(monkeypatch: pytest.MonkeyPatch, **env: str) -> Settings:
    return boot(monkeypatch, **BASE, **env)


@pytest.mark.parametrize("switch", V2_SWITCHES)
def test_defaults_are_off_with_no_pilot(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    loaded = _boot(monkeypatch)
    assert getattr(loaded, switch.lower()) == "off"
    assert loaded.v2_pilot_tenant_ids == frozenset()
    assert v2_feature_on(switch, PILOT, loaded) is False  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("value", "listed", "other"),
    [("off", False, False), ("pilot", True, False), ("on", True, True)],
)
@pytest.mark.parametrize("switch", V2_SWITCHES)
def test_value_by_tenant(
    clean_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    switch: str,
    value: str,
    listed: bool,
    other: bool,
) -> None:
    loaded = _boot(monkeypatch, **{switch: value}, V2_PILOT_TENANT_IDS=str(PILOT))
    assert v2_feature_on(switch, PILOT, loaded) is listed  # type: ignore[arg-type]
    assert v2_feature_on(switch, OTHER, loaded) is other  # type: ignore[arg-type]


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
@pytest.mark.parametrize("switch", V2_SWITCHES)
def test_spellings_that_parse(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, switch: str, raw: str, parsed: str
) -> None:
    # The rule: trimmed and case-folded; `true`/`false` map to `on`/`off`; nothing else. Every
    # switch: deploy.sh and prod.env commit them as `false`.
    assert getattr(_boot(monkeypatch, **{switch: raw}), switch.lower()) == parsed


@pytest.mark.parametrize("raw", ["yes", "1", "0", "", "enabled", "pilots", "of f"])
@pytest.mark.parametrize("switch", V2_SWITCHES)
def test_spellings_that_refuse_boot(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, switch: str, raw: str
) -> None:
    message = abort(monkeypatch, **BASE, **{switch: raw})
    assert switch.lower() in message.lower()


@pytest.mark.parametrize("switch", V2_SWITCHES)
def test_python_bools_map(clean_env: Path, switch: str) -> None:
    field = switch.lower()
    on: dict[str, Any] = {field: True}
    off: dict[str, Any] = {field: False}
    loaded = [Settings(_env_file=None, app_env="local", **kw) for kw in (on, off)]
    assert [getattr(s, field) for s in loaded] == ["on", "off"]


def test_every_switch_field_carries_the_spelling_rule() -> None:
    # The rule lives on the `V2SwitchValue` type, never on a field name: a switch field typed
    # with the bare Literal would refuse `false` at boot.
    switch_fields = {
        name: info
        for name, info in Settings.model_fields.items()
        if info.annotation == SWITCH_LITERAL
    }
    assert switch_fields
    for name, info in switch_fields.items():
        assert any(isinstance(m, BeforeValidator) for m in info.metadata), name


def test_a_new_switch_field_gets_the_spelling_rule_from_its_type() -> None:
    # A later step only appends `<name>: V2SwitchValue = "off"`; no validator edit is needed.
    class Later(Settings):
        competitors_enabled: V2SwitchValue = "off"

    def later(raw: object) -> str:
        values: dict[str, Any] = {"competitors_enabled": raw}
        return Later(_env_file=None, app_env="local", **values).competitors_enabled

    assert (later(" False "), later("TRUE"), later("pilot")) == ("off", "on", "pilot")
    with pytest.raises(ValidationError, match="competitors_enabled"):
        later("yes")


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
        if info.annotation == SWITCH_LITERAL
    }
    assert set(V2_SWITCHES) == fields
    assert len(V2_SWITCHES) == len(set(V2_SWITCHES))
    assert "LISTING_HEALTH_ENABLED" in V2_SWITCHES
    # the Weeks 2-4 switches (V2-W2-4-READINESS §1), registered ahead of their steps
    assert {
        "CATALOG_IMPORT_ENABLED",
        "MONITORING_ENABLED",
        "LISTING_HEALTH_ADOPT_ENABLED",
        "KEYWORDS_ENABLED",
        "NEW_CATEGORIES_ENABLED",
        "CATEGORY_REQUESTS_ENABLED",
        "AI_SPEND_VIEW_ENABLED",
    } <= set(V2_SWITCHES)
    # Week 3 (W3CA-15): competitors; Week 4 (W4-P1): profit, appended last
    assert V2_SWITCHES[-2:] == ("COMPETITORS_ENABLED", "PROFIT_ENABLED")


def test_unknown_switch_is_refused(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = _boot(monkeypatch, LISTING_HEALTH_ENABLED="on")
    with pytest.raises(ValueError, match="not a V2 switch"):
        v2_feature_on("AMAZON_PUBLISH_ENABLED", PILOT, loaded)  # type: ignore[arg-type]
