"""v2-5 W2-A (CODE-PLAN "Prod rollout" step 1): the Kuinn-rooted regression pin.

A Kuinn listing's publish plan, its marketplace requests (method, SKU, JSON body) and its approve
gate results equal the fixture captured on the pre-W2-A tree (01f57979), so W2-A's adopted branch
is inert for every listing Kuinn created. Guard-must-fail: the same listing marked adopted turns
the comparison red.
"""

from __future__ import annotations

import os

import pytest
from tests.unit import adopted_pin


async def test_a_kuinn_listing_publishes_and_gates_exactly_as_before_w2a(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await adopted_pin.capture(monkeypatch)
    if os.environ.get("ADOPTED_PIN_WRITE") == "1":
        adopted_pin.write(result)
    assert result == adopted_pin.stored()


async def test_guard_must_fail_the_same_listing_marked_adopted_breaks_the_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`is_adopted` forced True: the plan, the requests and the gates all move, so the pin above
    would catch any leak of the adopted branch into a Kuinn listing."""
    result = await adopted_pin.capture(monkeypatch, adopted=True)
    pinned = adopted_pin.stored()
    assert result != pinned
    for case in ("first_publish", "next_version", "field_retry"):
        assert result["publish"][case] != pinned["publish"][case]
        assert result["publish"][case]["operation"] == "patch"
        assert result["publish"][case]["per_sku"] == {adopted_pin.SKU: ["content.title"]}
    assert result["gates"]["image"] == "passed"
    assert result["gates"] != pinned["gates"]
