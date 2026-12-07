"""v2-0 T20 attack (R1-F1 re-check): the V2 switch spelling rule rides on the `V2SwitchValue` type.

Guard-must-fail proofs for the field scan in `test_v2_flags.py`, plus the env path and
non-string inputs for a switch field a later step appends.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal, get_args

import pytest
from app.core.config import Settings, V2SwitchValue
from pydantic import ValidationError
from pydantic.functional_validators import BeforeValidator

SWITCH_LITERAL: object = get_args(V2SwitchValue)[0]


def _switch_fields(model: type[Settings]) -> dict[str, Any]:
    # The same scan `test_v2_flags.py` uses to find switch fields.
    return {n: i for n, i in model.model_fields.items() if i.annotation == SWITCH_LITERAL}


def _missing_rule(model: type[Settings]) -> set[str]:
    return {
        name
        for name, info in _switch_fields(model).items()
        if not any(isinstance(m, BeforeValidator) for m in info.metadata)
    }


class _BareLiteral(Settings):
    # The regression R1-F1 named: a switch field typed with the bare Literal.
    catalog_import_enabled: Literal["off", "pilot", "on"] = "off"


class _Typed(Settings):
    catalog_import_enabled: V2SwitchValue = "off"


def test_scan_flags_a_bare_literal_switch_field() -> None:
    # Guard-must-fail: the scan finds the bare field and reports it as missing the rule.
    assert "catalog_import_enabled" in _switch_fields(_BareLiteral)
    assert _missing_rule(_BareLiteral) == {"catalog_import_enabled"}
    assert _missing_rule(Settings) == set()
    assert _missing_rule(_Typed) == set()


def test_bare_literal_refuses_the_committed_false() -> None:
    # Why the rule must be on the type: without it the deploy spelling refuses boot.
    values: dict[str, Any] = {"catalog_import_enabled": "false"}
    with pytest.raises(ValidationError, match="catalog_import_enabled"):
        _BareLiteral(_env_file=None, app_env="local", **values)


@pytest.mark.parametrize(
    ("raw", "parsed"), [("false", "off"), (" TRUE ", "on"), ("Pilot", "pilot")]
)
def test_new_typed_field_parses_from_the_environment(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, raw: str, parsed: str
) -> None:
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("CATALOG_IMPORT_ENABLED", raw)
    assert _Typed(_env_file=None).catalog_import_enabled == parsed


@pytest.mark.parametrize("raw", [1, 0, None, 1.0, b"on", ["on"]])
def test_non_string_values_are_refused(raw: object) -> None:
    values: dict[str, Any] = {"catalog_import_enabled": raw}
    with pytest.raises(ValidationError, match="catalog_import_enabled"):
        _Typed(_env_file=None, app_env="local", **values)
