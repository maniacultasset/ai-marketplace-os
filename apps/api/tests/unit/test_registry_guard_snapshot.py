"""W3C-07 coverage: the Amazon definition guard and the audience, through their real callers.

The golden (`tests/fixtures/registry/ptd_guard_outputs.json`) was written once on unchanged code
by `tests/unit/registry_guard_snapshot.py`, before the adapter constants were read from the
registry. Every Amazon template is checked, previewed, created, updated and dry-run with no stored
definition, its own and another type's; the lamps listing publishes, and the bottomwear types wait
for their own stored definition, as today.
"""

from __future__ import annotations

import json

import pytest
from tests.unit.registry_guard_snapshot import GOLDEN, render, text
from tests.unit.test_registry_snapshot import TODAY, drift


def test_guard_outputs_equal_the_golden_byte_for_byte() -> None:
    golden = GOLDEN.read_text(encoding="utf-8")
    now = text()
    if now != golden:
        moved = drift(json.loads(golden), json.loads(now))
        raise AssertionError(f"guard outputs drifted at {moved[:20] or ['(formatting)']}")


def test_guard_golden_covers_every_amazon_category_and_the_lamps_publish() -> None:
    snap = json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert tuple(snap["by_category"]) == TODAY
    lamps = snap["by_category"]["home_decor_lamps"]["none"]
    assert lamps["check"] == []
    assert lamps["create_listing"]["status"] == "published"
    assert lamps["update_listing"]["status"] == "published"
    assert lamps["preview_remote"]["status"] == "clean"


def test_guard_must_fail_a_lifted_type_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.adapters.amazon import constants as c

    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    # W3C-20: the guard reads the send state of the type, so lifting PANTS is a send change
    from types import MappingProxyType

    monkeypatch.setattr(c, "SEND_STATES", MappingProxyType({**c.SEND_STATES, "PANTS": "unguarded"}))
    moved = drift(golden, render())
    assert "$.by_category.jeans.none.check length" in moved
    assert "$.by_category.jeans.none.create_listing.status" in moved
    assert not any(p.startswith("$.by_category.shorts") for p in moved)
