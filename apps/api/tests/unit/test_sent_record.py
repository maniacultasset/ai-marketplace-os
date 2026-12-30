"""V2 week 2 T60: what a send puts on Amazon is recorded with the submission, photo links aside."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import uuid
from typing import Any

import pytest
from app.adapters.base import AdapterRepair
from app.services.submission_store import snapshot_bytes
from app.workers import publish
from tests.adapters.amazon_support import amazon_adapter, amazon_family, amazon_item
from tests.support.fake_marketplace import build_fake
from tests.unit.adopted_pin import _Recorder


def _snapshot(item: Any, operation: str, per_sku: Any) -> dict[str, Any]:
    sent = publish._sent_record("amazon", item, operation, per_sku)
    body: dict[str, Any] = json.loads(
        snapshot_bytes(
            dataclasses.replace(item, image_refs={}),
            operation=operation,
            field_paths=per_sku,
            image_tags={},
            sent=sent,
        )
    )
    return body


def _received(requests: list[dict[str, Any]]) -> dict[str, Any]:
    """The requests in the shape of the record."""
    out = {}
    for one in requests:
        body = one["body"]
        values = (
            body["attributes"]
            if one["method"] == "PUT"
            else {p["path"].removeprefix("/attributes/"): p["value"] for p in body["patches"]}
        )
        slots = {n for n, v in values.items() if "media_location" in json.dumps(v)}
        out[one["sku"]] = {
            "product_type": body["productType"],
            "attributes": {n: v for n, v in values.items() if n not in slots},
            "images": sorted(slots),
        }
    plain: dict[str, Any] = json.loads(json.dumps(out))
    return plain


async def _send(item: Any, operation: str, per_sku: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    adapter = amazon_adapter(build_fake())
    if operation != "create":
        await adapter.create_listing(item)
    recorder = _Recorder(adapter)
    await publish._send(adapter, item, operation, per_sku)
    snapshot = _snapshot(item, operation, per_sku)
    assert recorder.sent, "nothing was sent"
    recorded = snapshot["sent"]["items"]
    for one in recorded.values():  # the Kuinn paths behind each attribute are ours, not sent
        paths = one.pop("paths")
        assert set(paths) <= {*one["attributes"], *one["images"]}
        assert paths.get("item_name", ["content.title"]) == ["content.title"]
    return recorded, _received(recorder.sent)


@pytest.mark.parametrize("make", [amazon_item, amazon_family])
@pytest.mark.parametrize("operation", ["create", "update"])
async def test_the_record_equals_the_request(make: Any, operation: str) -> None:
    recorded, received = await _send(make(), operation, None)
    assert recorded == received
    first = next(iter(recorded.values()))
    assert first["attributes"]["material"][0]["value"]
    assert any(one["images"] for one in recorded.values())


async def test_a_patch_records_only_what_it_sent() -> None:
    item = amazon_item(sku="SENT-1")
    recorded, received = await _send(item, "patch", {"SENT-1": ("content.title",)})
    assert recorded == received
    assert set(recorded["SENT-1"]["attributes"]) == {"item_name"}
    assert recorded["SENT-1"]["images"] == []


async def test_a_new_item_beside_changes_is_recorded_whole() -> None:
    from tests.unit.test_amazon_send_family import Steps

    item = amazon_family()
    late = item.units()[2].seller_sku
    paths = {u.seller_sku: ("content.title",) for u in item.units()}
    adapter = amazon_adapter(app := build_fake())
    await adapter.create_listing(item)
    for key in [k for k in app.state.fake.spapi_items if k[1] == late]:
        del app.state.fake.spapi_items[key]
    recorder = _Recorder(adapter)
    await adapter.send_family(item, {**paths, late: None}, Steps())
    sent = publish._sent_record("amazon", item, "patch", paths, whole={late})
    assert sent is not None
    recorded = sent["items"]
    assert [sku for sku, one in recorded.items() if one.pop("whole", False)] == [late]
    for one in recorded.values():
        del one["paths"]
    assert recorded == _received(recorder.sent)
    assert "externally_assigned_product_identifier" in recorded[late]["attributes"]


async def test_a_repaired_value_is_recorded_as_sent() -> None:
    from app.adapters.amazon.repairs import digest, source_value

    item = amazon_item(sku="SENT-2")
    value = ({"value": "Navy", "marketplace_id": "A21TJRUUN4KGV", "language_tag": "en_IN"},)
    repair = AdapterRepair(
        id=uuid.UUID(int=7),
        field_path="attributes.color",
        attribute="color",
        rule="remap",
        source_digest=digest(source_value(item, item.units()[0], "attributes.color")),
        to_digest=hashlib.sha256(b"navy").digest(),
        value=value,
    )
    item = dataclasses.replace(item, repairs=(repair,))
    recorded, received = await _send(item, "patch", {"SENT-2": ("attributes.color",)})
    assert recorded == received
    assert recorded["SENT-2"]["attributes"]["color"][0]["value"] == "Navy"


def test_the_file_has_no_link_and_is_the_same_for_the_same_send() -> None:
    item = amazon_item(sku="SENT-3")
    again = dataclasses.replace(item, attempt=2, idempotency_key="another")
    one, two = _snapshot(item, "create", None), _snapshot(again, "create", None)
    assert one == two
    assert "https://" not in json.dumps(one)


def test_a_recording_error_leaves_it_out_and_does_not_stop_the_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("a value that must not be logged")

    monkeypatch.setattr("app.adapters.amazon.sent.build", broken)
    assert publish._sent_record("amazon", amazon_item(), "create", None) is None
    assert "sent" not in _snapshot(amazon_item(), "create", None)


def test_another_marketplace_records_nothing() -> None:
    assert publish._sent_record("flipkart", amazon_item(), "create", None) is None
