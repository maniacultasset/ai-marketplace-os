"""v2-0 T23 (AC15; M1-02): the V2 tenant capabilities are computed per tenant.

`TenantCapabilitiesOut.listing_health_enabled` says whether Listing Health is on for the caller's
tenant (`v2_feature_on`), so a pilot tenant sees it and every other tenant does not.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from app.api.v1.routers.tenants import capabilities_for, capabilities_out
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
    # `fix_engine`: the fixes capability also needs the engine's `propose_fix` (tested below)
    listed = capabilities_out(TENANT_A, fix_engine=True).model_dump()
    other = capabilities_out(TENANT_B, fix_engine=True).model_dump()
    for switch in V2_SWITCHES:
        assert listed[switch.lower()] is True, switch
        assert other[switch.lower()] is False, switch


@pytest.mark.parametrize("switch", V2_SWITCHES)
def test_capability_is_optional_and_false_by_default(switch: str) -> None:
    spec = TenantCapabilitiesOut.model_json_schema()
    assert switch.lower() not in spec.get("required", [])
    assert spec["properties"][switch.lower()]["default"] is False


def test_every_v2_capability_is_off_by_default(env: pytest.MonkeyPatch) -> None:
    _set(env, V2_PILOT_TENANT_IDS=str(TENANT_A))
    listed = capabilities_out(TENANT_A, fix_engine=True).model_dump()
    assert {s.lower(): listed[s.lower()] for s in V2_SWITCHES} == dict.fromkeys(
        (s.lower() for s in V2_SWITCHES), False
    )


# The capabilities that run on top of Listing Health: true only when it is on for the tenant too.
NEEDS_LISTING_HEALTH = (
    "CATALOG_IMPORT_ENABLED",
    "MONITORING_ENABLED",
    "LISTING_HEALTH_ADOPT_ENABLED",
    "KEYWORDS_ENABLED",
    "LISTING_HEALTH_FIXES_ENABLED",
    "COMPETITORS_ENABLED",  # W3CA-15: v2-6, the same family as keywords
)
# The capabilities that stand alone: on with Listing Health off (Q46 for profit).
ALONE = (
    "NEW_CATEGORIES_ENABLED",
    "CATEGORY_REQUESTS_ENABLED",
    "AI_SPEND_VIEW_ENABLED",
    "PROFIT_ENABLED",  # W4-P1 (Q46)
)


def test_every_switch_is_in_one_family() -> None:
    assert set(NEEDS_LISTING_HEALTH) | set(ALONE) | {"LISTING_HEALTH_ENABLED"} == set(V2_SWITCHES)
    assert not set(NEEDS_LISTING_HEALTH) & set(ALONE)


@pytest.mark.parametrize("switch", ALONE)
@pytest.mark.parametrize("listing_health", ["off", "pilot", "on"])
@pytest.mark.parametrize(
    ("own", "pilot_on", "other_on"),
    [("off", False, False), ("pilot", True, False), ("on", True, True)],
)
def test_alone_capability_ignores_listing_health(
    env: pytest.MonkeyPatch,
    switch: str,
    listing_health: str,
    own: str,
    pilot_on: bool,
    other_on: bool,
) -> None:
    # Guard-must-fail: AND profit with Listing Health and the `off`/`pilot` health rows go red.
    _set(
        env,
        LISTING_HEALTH_ENABLED=listing_health,
        **{switch: own},
        V2_PILOT_TENANT_IDS=str(TENANT_A),
    )
    assert capabilities_out(TENANT_A, fix_engine=True).model_dump()[switch.lower()] is pilot_on
    assert capabilities_out(TENANT_B, fix_engine=True).model_dump()[switch.lower()] is other_on


@pytest.mark.parametrize("switch", V2_SWITCHES)
def test_each_capability_follows_only_its_own_switch(env: pytest.MonkeyPatch, switch: str) -> None:
    # Guard-must-fail: a capability wired to another switch (a copy-paste slip) goes red here.
    base = {"LISTING_HEALTH_ENABLED": "on"} if switch in NEEDS_LISTING_HEALTH else {}
    _set(env, **base, **{switch: "on"})
    out = capabilities_out(TENANT_B, fix_engine=True).model_dump()
    assert [s for s in V2_SWITCHES if out[s.lower()]] == sorted(
        {switch, *base}, key=V2_SWITCHES.index
    )


@pytest.mark.parametrize("switch", NEEDS_LISTING_HEALTH)
@pytest.mark.parametrize(
    ("listing_health", "own", "pilot_on", "other_on"),
    [
        ("off", "off", False, False),
        ("off", "on", False, False),
        ("off", "pilot", False, False),
        ("on", "off", False, False),
        ("pilot", "off", False, False),
        ("on", "on", True, True),
        ("on", "pilot", True, False),
        ("pilot", "on", True, False),
        ("pilot", "pilot", True, False),
    ],
)
def test_capability_needs_listing_health_too(
    env: pytest.MonkeyPatch,
    switch: str,
    listing_health: str,
    own: str,
    pilot_on: bool,
    other_on: bool,
) -> None:
    # The v2-1 / v2-4 / v2-5 / v2-6 gate rule: the feature is on only when it and Listing Health are both on
    # for the tenant, so a pilot of monitoring alone never shows monitoring without Listing Health.
    _set(
        env,
        LISTING_HEALTH_ENABLED=listing_health,
        **{switch: own},
        V2_PILOT_TENANT_IDS=str(TENANT_A),
    )
    assert capabilities_out(TENANT_A, fix_engine=True).model_dump()[switch.lower()] is pilot_on
    assert capabilities_out(TENANT_B, fix_engine=True).model_dump()[switch.lower()] is other_on


# ---- listing_health_fixes_enabled: the fix routes' own three checks ----


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[bool], None]]:
    """Installs (True) or removes (False) `propose_fix` on the real pipeline module, so the seam's
    real lookup (`fix_seam.propose_fix_available`) decides, as it does for the fix routes."""
    import mkos_pipeline
    from app.workers import fix_seam

    async def propose_fix(*_a: object, **_k: object) -> None:
        return None

    def set_engine(has_fix: bool) -> None:
        if has_fix:
            monkeypatch.setattr(mkos_pipeline, "propose_fix", propose_fix, raising=False)
        else:
            monkeypatch.delattr(mkos_pipeline, "propose_fix", raising=False)
        fix_seam.propose_fix_available.cache_clear()

    fix_seam.propose_fix_available.cache_clear()
    yield set_engine
    fix_seam.propose_fix_available.cache_clear()


@pytest.mark.parametrize(
    ("listing_health", "has_fix", "pilot_on", "other_on"),
    [
        ("off", False, False, False),
        ("off", True, False, False),
        ("on", False, False, False),
        ("pilot", False, False, False),
        ("on", True, True, True),
        ("pilot", True, True, False),
    ],
)
async def test_fixes_capability_needs_listing_health_and_the_fix_engine(
    env: pytest.MonkeyPatch,
    engine: Callable[[bool], None],
    listing_health: str,
    has_fix: bool,
    pilot_on: bool,
    other_on: bool,
) -> None:
    # Guard-must-fail: a capability that read only the switch goes red on ("on", False), one that
    # read only the engine goes red on ("off", True).
    _set(
        env,
        LISTING_HEALTH_ENABLED=listing_health,
        LISTING_HEALTH_FIXES_ENABLED="on",
        V2_PILOT_TENANT_IDS=str(TENANT_A),
    )
    engine(has_fix)
    assert (await capabilities_for(TENANT_A)).listing_health_fixes_enabled is pilot_on
    assert (await capabilities_for(TENANT_B)).listing_health_fixes_enabled is other_on


async def test_fixes_capability_follows_the_fix_routes_refusal(
    env: pytest.MonkeyPatch, engine: Callable[[bool], None]
) -> None:
    """The capability is false exactly when the fix request refuses with "Fixes are not available
    yet." (the same lookup), and true when the request would get past that check."""
    from app.services import health_fix_requests as fixes

    _set(env, LISTING_HEALTH_ENABLED="on", LISTING_HEALTH_FIXES_ENABLED="on")
    for has_fix in (False, True):
        engine(has_fix)
        assert await fixes.fix_engine_available() is has_fix
        assert (await capabilities_for(TENANT_A)).listing_health_fixes_enabled is has_fix


async def test_fixes_capability_skips_the_engine_lookup_while_listing_health_is_off(
    env: pytest.MonkeyPatch,
) -> None:
    from app.services import health_fix_requests as fixes

    calls: list[str] = []

    async def spy() -> bool:
        calls.append("lookup")
        return True

    env.setattr(fixes, "fix_engine_available", spy)
    _set(env, LISTING_HEALTH_ENABLED="off", LISTING_HEALTH_FIXES_ENABLED="on")
    assert (await capabilities_for(TENANT_A)).listing_health_fixes_enabled is False
    assert calls == []
    _set(env, LISTING_HEALTH_ENABLED="on", LISTING_HEALTH_FIXES_ENABLED="on")
    assert (await capabilities_for(TENANT_A)).listing_health_fixes_enabled is True
    assert calls == ["lookup"]


@pytest.mark.parametrize(
    ("fixes_value", "pilot_on", "other_on"),
    [("off", False, False), ("pilot", True, False), ("on", True, True)],
)
async def test_fixes_capability_follows_the_fixes_switch(
    env: pytest.MonkeyPatch, fixes_value: str, pilot_on: bool, other_on: bool
) -> None:
    """Listing Health on and the engine there: the capability follows
    `LISTING_HEALTH_FIXES_ENABLED` for the tenant, and the engine lookup is skipped while the
    switch is off for it (guard-must-fail: drop the switch from `capabilities_for` or
    `capabilities_out` and the `off` row goes red)."""
    from app.services import health_fix_requests as fixes

    calls: list[str] = []

    async def spy() -> bool:
        calls.append("lookup")
        return True

    env.setattr(fixes, "fix_engine_available", spy)
    _set(
        env,
        LISTING_HEALTH_ENABLED="on",
        LISTING_HEALTH_FIXES_ENABLED=fixes_value,
        V2_PILOT_TENANT_IDS=str(TENANT_A),
    )
    assert (await capabilities_for(TENANT_A)).listing_health_fixes_enabled is pilot_on
    assert (await capabilities_for(TENANT_B)).listing_health_fixes_enabled is other_on
    assert calls == ["lookup"] * (int(pilot_on) + int(other_on))
    # the sync builder never claims the switch: off stays off whatever the engine
    assert capabilities_out(TENANT_A, fix_engine=True).listing_health_fixes_enabled is pilot_on


def test_fixes_capability_is_optional_and_false_by_default(env: pytest.MonkeyPatch) -> None:
    spec = TenantCapabilitiesOut.model_json_schema()
    assert "listing_health_fixes_enabled" not in spec.get("required", [])
    assert spec["properties"]["listing_health_fixes_enabled"]["default"] is False
    _set(env, LISTING_HEALTH_ENABLED="on")
    # the sync builder alone never claims the engine: only `capabilities_for` looks it up
    assert capabilities_out(TENANT_A).listing_health_fixes_enabled is False
