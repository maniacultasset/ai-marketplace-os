"""W3C-23 (v2-7 T19, AC11): NEW_CATEGORIES_ENABLED hides switch-gated registry rows per tenant.

A fixture registry adds two rows gated by `new_categories_enabled`; rows are selected by their
`switch`, never by slug, and the fixture is checked to hold some (never vacuous). Every read goes
through `flags.v2_feature_on`: `off` (or no tenant) hides the rows from every tenant, `on` shows
them, `pilot` shows them to a pilot tenant only, in the same process. The string `off` is truthy,
so a settings read would open them: the guard-must-fail case pins that it does not. Lamps keeps
its settings-wide V1 switch. The shipped registry has one gated row, `other_clothing`; W3C-26 adds
three."""

from __future__ import annotations

import ast
import asyncio
import copy
import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from app.core import category_registry as cr
from app.core.config import Settings
from app.repositories.templates import CurrentCategory, CurrentMapping
from app.services import category_gate as gate
from app.services.catalog_categories import build_categories

PILOT = uuid.UUID(int=0xA1)
OTHER = uuid.UUID(int=0xB2)
SWITCH = "new_categories_enabled"
APP = Path(__file__).resolve().parents[2] / "app"


def _fixture() -> cr.Registry:
    data = json.loads(cr.REGISTRY_PATH.read_text(encoding="utf-8"))
    base = next(r for r in data["categories"] if r["slug"] == "tshirts")
    for n, (slug, code) in enumerate((("probe_gated_a", "PGA"), ("probe_gated_b", "PGB"))):
        row = copy.deepcopy(base)
        row.update(slug=slug, label=f"Probe gated {n}", sku_code=code, switch=SWITCH)
        row["rule_index"] = 90 + n
        data["categories"].append(row)
    return cr.parse(data)


REG = _fixture()
GATED = [r.slug for r in cr.rows(REG) if r.switch == SWITCH]


@pytest.fixture(autouse=True)
def _registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gate, "registry", lambda: REG)


def _settings(value: str, lamps: bool = False) -> Settings:
    return Settings(
        _env_file=None,
        app_env="local",
        new_categories_enabled=value,
        category_lamps_enabled=lamps,
        v2_pilot_tenant_ids=frozenset({PILOT}),
    )


@dataclass
class _Repo:
    rows: list[CurrentCategory]

    async def current_categories(self) -> list[CurrentCategory]:
        return self.rows


@dataclass
class _Uow:
    templates: _Repo


UOW = _Uow(
    _Repo(
        [
            CurrentCategory(category=s, version=1, required_attributes=(), attribute_keys=())
            for s in ("tshirts", *GATED)
        ]
    )
)


def _seen(settings: Settings, tenant: uuid.UUID | None) -> dict[str, Any]:
    offers = asyncio.run(gate.category_offers(UOW, settings, tenant_id=tenant))
    choices = build_categories(
        [CurrentMapping("amazon", s, 1, "SHIRT", None) for s in ("tshirts", *GATED)],
        settings,
        tenant_id=tenant,
    )
    return {
        "enabled": {s: gate.category_enabled(s, settings, tenant_id=tenant) for s in GATED},
        "hidden": {s: gate.category_hidden(s, settings, tenant_id=tenant) for s in GATED},
        "offered": sorted(o.category for o in offers if o.category in GATED),
        "pickable": {
            s: asyncio.run(gate.pickable(UOW, s, settings, tenant_id=tenant)) for s in GATED
        },
        "listed": {c.category: c.enabled for c in choices if c.category in GATED},
    }


OFF = {
    "enabled": dict.fromkeys(GATED, False),
    "hidden": dict.fromkeys(GATED, True),
    "offered": [],
    "pickable": dict.fromkeys(GATED, False),
    "listed": dict.fromkeys(GATED, False),  # listed, never offered
}
ON = {
    "enabled": dict.fromkeys(GATED, True),
    "hidden": dict.fromkeys(GATED, False),
    # `other_clothing` is the seller's own choice: picked and listed, never offered automatically
    "offered": sorted(s for s in GATED if s != "other_clothing"),
    "pickable": dict.fromkeys(GATED, True),
    "listed": dict.fromkeys(GATED, True),
}


def test_the_fixture_holds_gated_rows() -> None:
    assert GATED == ["other_clothing", "probe_gated_a", "probe_gated_b"]


@pytest.mark.parametrize("tenant", [PILOT, OTHER, None])
def test_off_hides_them_from_every_tenant(tenant: uuid.UUID | None) -> None:
    assert _seen(_settings("off"), tenant) == OFF


@pytest.mark.parametrize("tenant", [PILOT, OTHER])
def test_on_shows_them(tenant: uuid.UUID) -> None:
    assert _seen(_settings("on"), tenant) == ON


def test_pilot_shows_them_to_a_pilot_tenant_only_in_one_process() -> None:
    settings = _settings("pilot")
    assert _seen(settings, PILOT) == ON
    assert _seen(settings, OTHER) == OFF


def test_no_tenant_is_hidden_even_when_on() -> None:
    """Fail closed: a read that names no tenant never shows a gated row."""
    assert _seen(_settings("on"), None) == OFF


def test_guard_must_fail_the_string_off_is_not_read_as_on() -> None:
    settings = _settings("off")
    assert bool(getattr(settings, SWITCH)) is True  # what a settings read would see
    assert not any(gate.category_enabled(s, settings, tenant_id=PILOT) for s in GATED)


@pytest.mark.parametrize("tenant", [PILOT, OTHER, None])
def test_lamps_keeps_its_settings_wide_switch(tenant: uuid.UUID | None) -> None:
    for lamps in (False, True):
        settings = _settings("off", lamps=lamps)
        assert gate.category_enabled(gate.LAMPS, settings, tenant_id=tenant) is lamps
        assert gate.category_hidden(gate.LAMPS, settings, tenant_id=tenant) is False
    assert gate.category_enabled("tshirts", _settings("off"), tenant_id=tenant) is True


def test_the_shipped_registry_gates_other_clothing_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """W3C-26 adds shirts, tops and kurtis here, all hidden while the switch is off."""
    monkeypatch.undo()
    gated = [r.slug for r in cr.rows(cr.registry()) if r.switch == SWITCH]
    assert gated == ["other_clothing"]


GATE_READS = {
    "category_enabled",
    "category_offers",
    "pickable",
    "allowed_categories",
    "build_categories",
}


def test_every_app_gate_read_names_the_tenant() -> None:
    """Every app call of a gate read passes `tenant_id=` (none may fall back to no tenant)."""
    missing = []
    for path in sorted(APP.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name in GATE_READS and not any(k.arg == "tenant_id" for k in node.keywords):
                missing.append(f"{path.relative_to(APP)}:{node.lineno} {name}")
    assert missing == []
    # `requirements` is also a CLI helper name: its one service call is checked by source
    source = (APP / "services" / "requirements.py").read_text(encoding="utf-8")
    assert "await requirements(uow, category, tenant_id=principal.tenant_id)" in source
