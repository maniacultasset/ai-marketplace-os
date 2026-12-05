"""v2-0 T20 (AC15; M1-02): no code reads a V2 switch setting directly.

Every gate goes through `app.core.flags.v2_feature_on(switch, tenant_id, settings)`, which applies
the pilot scope; a direct read (`settings.listing_health_enabled`, `getattr(..., "...")`) would
skip it, and a truthiness check on `"off"` would even open it. The test loops over `V2_SWITCHES`,
so each switch a later step adds is guarded with no edit here.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from app.core.flags import V2_SWITCHES

APP = Path(__file__).resolve().parents[2] / "app"
ALLOWED = {"core/flags.py", "core/config.py"}


def reads(source: str, name: str) -> list[int]:
    """Line numbers of an attribute read or a string naming the setting `name`."""
    hits: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Attribute | ast.Constant) and name in (
            getattr(node, "attr", None),
            getattr(node, "value", None),
        ):
            hits.append(node.lineno)
    return hits


@pytest.mark.parametrize("switch", V2_SWITCHES)
def test_no_direct_read_outside_flags(switch: str) -> None:
    name = switch.lower()
    found = [
        f"{rel}:{line}"
        for path in sorted(APP.rglob("*.py"))
        if (rel := str(path.relative_to(APP))) not in ALLOWED
        for line in reads(path.read_text(encoding="utf-8"), name)
    ]
    assert found == []


@pytest.mark.parametrize(
    "source",
    [
        "if settings.listing_health_enabled: pass",
        "x = getattr(s, 'listing_health_enabled')",
        "x = s.model_dump()['listing_health_enabled']",
    ],
)
def test_the_scan_sees_a_direct_read(source: str) -> None:
    assert reads(source, "listing_health_enabled")


@pytest.mark.parametrize(
    "source",
    [
        "out = Caps(listing_health_enabled=v2_feature_on('LISTING_HEALTH_ENABLED', tid, s))",
        "class Caps:\n    listing_health_enabled: bool = False",
    ],
)
def test_a_field_or_keyword_is_not_a_read(source: str) -> None:
    assert reads(source, "listing_health_enabled") == []
