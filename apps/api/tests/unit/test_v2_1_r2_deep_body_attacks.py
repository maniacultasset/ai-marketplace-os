"""v2-1 re-check round 2 (tester): attacks on the R1-1 fix (normaliser depth cap and the
adapter's snapshot fallback), through the status sync's own entry point, `ReaderView`.

- A body deep in every key at once (lists and objects, past the interpreter's recursion limit)
  gives a snapshot whose every column serialises and whose content digest computes.
- Through `ReaderView` (what the sync calls), a pilot read of a deep body is the V1 read plus a
  snapshot, never `ReadFailed` or an exception.
- A normaliser error of any `Exception` kind leaves the V1 read through `ReaderView`; a
  cancellation (`BaseException`) is not swallowed by the fallback.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from app.adapters.amazon import adapter as amazon_adapter_module
from app.adapters.amazon.snapshot import normalise_item
from app.services.listing_snapshots import content_digest
from app.workers.readers import ReaderView
from tests.adapters.amazon_support import SELLER, amazon_adapter
from tests.support.fake_marketplace import build_fake

IN = "A21TJRUUN4KGV"
DEPTH = 3000


def _deep_list(depth: int) -> str:
    return "[" * depth + "]" * depth


def _deep_object(depth: int) -> str:
    return '{"a":' * depth + "1" + "}" * depth


def test_every_key_deep_at_once_serialises_and_digests() -> None:
    deep_l, deep_o = _deep_list(DEPTH), _deep_object(DEPTH)
    body = (
        '{"sku":"A",'
        f'"summaries":[{{"marketplaceId":"{IN}","status":{deep_l},"asin":{deep_o}}}],'
        f'"issues":[{{"code":{deep_o},"message":{deep_l},"enforcements":{{"actions":{deep_l},'
        f'"exemption":{deep_o}}},"categories":{deep_l}}}],'
        f'"offers":[{{"marketplaceId":"{IN}","offerType":"B2C","price":{deep_o}}}],'
        f'"attributes":{{"item_name":{deep_l},"x":{deep_o},"y":{deep_l}}}}}'
    )
    snapshot = normalise_item(json.loads(body), marketplace_id=IN, secrets=())
    assert snapshot is not None
    for column in (snapshot.attributes, snapshot.issues, snapshot.offers, snapshot.content):
        json.dumps(column)
    json.dumps(snapshot.digest_basis)
    assert len(content_digest(snapshot)) > 0


def _fake(attributes: dict[str, Any]) -> Any:
    app = build_fake()
    app.state.fake.spapi_items[(SELLER, "SKU-1")] = {
        "productType": "KURTA",
        "attributes": attributes,
        "issues": [],
    }
    app.state.fake.spapi_summary["SKU-1"] = "BUYABLE"
    return app


def _nested(depth: int) -> Any:
    value: Any = []
    for _ in range(depth):
        value = [value]
    return value


def _strip(read: Any) -> dict[str, Any]:
    dumped: dict[str, Any] = read.model_dump(exclude={"snapshot", "raw_response_digest"})
    return dumped


async def test_reader_view_pilot_read_of_a_deep_body_is_the_v1_read() -> None:
    attributes = {"item_name": [{"value": "Kurta"}], "x": _nested(DEPTH)}
    view = ReaderView(amazon_adapter(_fake(attributes)))
    v1 = await view.get_listing("SKU-1")
    on: Any = await view.get_listing("SKU-1", with_snapshot=True)
    assert v1 is not None and on is not None
    assert _strip(on) == _strip(v1)
    assert on.snapshot is not None
    assert on.snapshot.content["title"] == "Kurta"


@pytest.mark.parametrize("error", [RecursionError, MemoryError, ValueError, TypeError, KeyError])
async def test_reader_view_keeps_the_v1_read_on_any_normaliser_error(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    def boom(*_: Any, **__: Any) -> Any:
        raise error("x")

    view = ReaderView(amazon_adapter(_fake({"item_name": [{"value": "Kurta"}]})))
    v1 = await view.get_listing("SKU-1")
    monkeypatch.setattr(amazon_adapter_module, "normalise_item", boom)
    on: Any = await view.get_listing("SKU-1", with_snapshot=True)
    assert v1 is not None and on is not None
    assert on.snapshot is None
    assert _strip(on) == _strip(v1)


async def test_a_cancellation_in_the_normaliser_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def cancel(*_: Any, **__: Any) -> Any:
        raise asyncio.CancelledError

    view = ReaderView(amazon_adapter(_fake({"item_name": [{"value": "Kurta"}]})))
    monkeypatch.setattr(amazon_adapter_module, "normalise_item", cancel)
    with pytest.raises(asyncio.CancelledError):
        await view.get_listing("SKU-1", with_snapshot=True)
