"""v2-1 fix round 1 (R1-1, tester): the normaliser is total on deep bodies, and no snapshot
error can change the V1 read.

- `_clean` stops at `MAX_DEPTH` nested containers: a deeper value becomes null, so a body
  nested past the interpreter's recursion limit (the client's `json.loads` accepts ~6,000) never
  raises in any jsonb column.
- `AmazonAdapter.get_listing(with_snapshot=True)`: if the normaliser raises anyway, the snapshot
  is None, one `snapshot.normalise_failed` warning is logged (the listing id and the error class
  only, never the SKU),
  and the read is the V1 read.

Moved from docs/plans/v2-1/repro/test_normaliser_never_raises_repro.py."""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from app.adapters.amazon import adapter as amazon_adapter_module
from app.adapters.amazon.snapshot import MAX_DEPTH, normalise_item
from structlog.testing import capture_logs
from tests.adapters.amazon_support import SELLER, amazon_adapter
from tests.support.fake_marketplace import build_fake

IN = "A21TJRUUN4KGV"
DEPTH = 1500


def _nested(depth: int, leaf: Any = "x") -> Any:
    value: Any = leaf
    for _ in range(depth):
        value = [value]
    return value


def _deep_text(depth: int) -> str:
    return "[" * depth + "]" * depth


@pytest.mark.parametrize("key", ["attributes", "issues", "offers", "summaries"])
def test_deep_body_never_raises_in_the_normaliser(key: str) -> None:
    inner = '{"x":' + _deep_text(DEPTH) + "}" if key == "attributes" else _deep_text(DEPTH)
    item = json.loads('{"sku":"A","' + key + '":' + inner + "}")  # the client accepts it
    snapshot = normalise_item(item, marketplace_id=IN, secrets=())
    assert snapshot is not None
    json.dumps(snapshot.attributes)  # every column serialises (jsonb, `_size`)


def test_depth_cap_keeps_the_value_at_the_cap_and_nulls_the_one_past_it() -> None:
    # `attributes` is depth 1 and its value starts at depth 2
    at_cap = _nested(MAX_DEPTH - 1)
    past_cap = _nested(MAX_DEPTH)
    item = {"sku": "A", "attributes": {"ok": at_cap, "deep": past_cap}}
    snapshot = normalise_item(item, marketplace_id=IN, secrets=())
    assert snapshot is not None
    assert snapshot.attributes["ok"] == at_cap
    inner: Any = snapshot.attributes["deep"]
    for _ in range(MAX_DEPTH - 1):
        assert isinstance(inner, list) and len(inner) == 1
        inner = inner[0]
    assert inner is None


def _deep_fake() -> Any:
    app = build_fake()
    app.state.fake.spapi_items[(SELLER, "SKU-1")] = {
        "productType": "KURTA",
        "attributes": {"item_name": [{"value": "Kurta"}], "x": _nested(DEPTH, [])},
        "issues": [],
    }
    app.state.fake.spapi_summary["SKU-1"] = "BUYABLE"
    return app


def _without_snapshot(read: Any) -> dict[str, Any]:
    """The read minus the snapshot and the raw-body digest (the pilot GET asks for offers, so
    its raw body differs by design)."""
    dumped: dict[str, Any] = read.model_dump(exclude={"snapshot", "raw_response_digest"})
    return dumped


async def test_pilot_read_of_a_deep_body_matches_the_v1_read() -> None:
    adapter = amazon_adapter(_deep_fake())
    v1 = await adapter.get_listing("SKU-1")
    on = await adapter.get_listing("SKU-1", with_snapshot=True)
    assert _without_snapshot(on) == _without_snapshot(v1)
    assert on.snapshot is not None


async def test_a_normaliser_error_leaves_the_v1_read_and_logs_one_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_: Any, **__: Any) -> Any:
        raise RecursionError("body text that must not be logged")

    adapter = amazon_adapter(_deep_fake())
    listing_id = uuid.uuid4()
    v1 = await adapter.get_listing("SKU-1", listing_id=listing_id)
    monkeypatch.setattr(amazon_adapter_module, "normalise_item", boom)
    with capture_logs() as logs:
        on = await adapter.get_listing("SKU-1", listing_id=listing_id, with_snapshot=True)
    assert on.snapshot is None
    assert _without_snapshot(on) == _without_snapshot(v1)
    warnings = [e for e in logs if e["event"] == "snapshot.normalise_failed"]
    assert warnings == [
        {
            "event": "snapshot.normalise_failed",
            "log_level": "warning",
            "listing_id": str(listing_id),
            "error": "RecursionError",
        }
    ]
    assert "must not be logged" not in repr(logs)
    assert "SKU-1" not in repr(logs)
