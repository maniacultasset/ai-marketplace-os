"""The live switch set and what a test run cannot copy (`tests/support/live_switches.py`).

Every setting production sets is either a feature switch the live run copies or stands in
`NOT_COPIED` with its reason, so a new production setting cannot be left out unseen. Only names
are compared; a failure prints no value.
"""

from __future__ import annotations

import typing
from pathlib import Path

import pytest
from app.core.config import Settings
from tests.support.live_switches import (
    FEATURE_SWITCHES,
    NOT_COPIED,
    apply_live_switches,
    live_setting_names,
    live_switches,
)

FIELDS = {name.upper(): field for name, field in Settings.model_fields.items()}
ON_OFF = {
    name
    for name, field in FIELDS.items()
    if field.annotation is bool or typing.get_origin(field.annotation) is typing.Literal
}


def test_every_live_setting_is_copied_or_has_a_reason() -> None:
    listed = set(FEATURE_SWITCHES) | set(NOT_COPIED)
    assert sorted((live_setting_names() | ON_OFF) - listed) == []
    assert sorted(set(FEATURE_SWITCHES) & set(NOT_COPIED)) == []
    assert all(reason.strip() for reason in NOT_COPIED.values())


def test_the_lists_name_real_settings_only() -> None:
    assert sorted((set(FEATURE_SWITCHES) | set(NOT_COPIED)) - set(FIELDS)) == []


def test_the_live_set_loads_as_settings(
    ci_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    apply_live_switches(monkeypatch)
    settings = get_settings()
    for name, value in live_switches().items():
        got = getattr(settings, name.lower())
        want = {"true": (True, "on"), "false": (False, "off")}.get(value, (value,))
        assert got in want, name


def test_a_switch_production_does_not_set_is_its_code_default(tmp_path: Path) -> None:
    """Never the environment's value: a local `.env` turns some of these on."""
    file = tmp_path / "prod.env"
    file.write_text("AMAZON_PUBLISH_ENABLED=true\n", encoding="utf-8")
    found = live_switches(file)
    assert found["AMAZON_PUBLISH_ENABLED"] == "true"
    assert found["AMAZON_VALIDATION_PREVIEW_ENABLED"] == "false"
    assert found["MONITORING_ENABLED"] == "off"
    assert tuple(found) == FEATURE_SWITCHES


def test_only_listed_switches_are_read_and_only_as_a_switch_word(tmp_path: Path) -> None:
    file = tmp_path / "prod.env"
    file.write_text("AMAZON_APP_ID=amzn1.example\nMONITORING_ENABLED=pilot\n", encoding="utf-8")
    assert "amzn1.example" not in repr(live_switches(file))
    assert live_switches(file)["MONITORING_ENABLED"] == "pilot"
    file.write_text("MONITORING_ENABLED=person@example.com\n", encoding="utf-8")
    with pytest.raises(ValueError, match="MONITORING_ENABLED") as caught:
        live_switches(file)
    assert "person" not in str(caught.value)
