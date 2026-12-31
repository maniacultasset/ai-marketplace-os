"""V2 week 2 T60, T61: which send counts, what it adds up to and what the screen gets."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters.storage import StorageNotFound, StorageUnavailable
from app.repositories.submissions import SendRow
from app.services import sent_check
from app.services.sent_check import Gathered, added_up, last_send

T0 = datetime(2026, 12, 20, 10, tzinfo=UTC)
LISTING, V1, V2 = uuid.UUID(int=1), uuid.UUID(int=11), uuid.UUID(int=12)
HERE = "A21TJRUUN4KGV"
SKU = "CHK-1"


def _send(n: int, operation: str, outcome: str, version: uuid.UUID = V1) -> SendRow:
    at = None if outcome == "pending" else T0 + timedelta(hours=n)
    return SendRow(uuid.UUID(int=100 + n), LISTING, version, operation, outcome, f"key-{n}", at)


def _item(images: tuple[str, ...] = (), **attributes: Any) -> dict[str, Any]:
    return {
        "product_type": "KURTA",
        "attributes": {k: [{"value": v, "marketplace_id": HERE}] for k, v in attributes.items()},
        "images": list(images),
        "paths": {"material": ["attributes.fabric_type"], "item_name": ["content.title"]},
    }


def _values(items: dict[str, Any], sku: str = SKU) -> dict[str, Any]:
    return {k: v[0]["value"] for k, v in items[sku]["attributes"].items()}


# ---- which send ----


@pytest.mark.parametrize(
    ("sends", "state", "used"),
    [
        ([], "not_sent", []),
        ([(1, "create", "live")], "compared", [1]),
        ([(1, "create", "live"), (2, "update", "accepted")], "compared", [2]),
        ([(1, "create", "live"), (2, "update", "pending")], "last_send_unfinished", []),
        ([(1, "create", "live"), (2, "update", "rejected")], "last_send_unfinished", []),
        ([(1, "create", "live"), (2, "update", "error")], "last_send_unfinished", []),
        ([(1, "create", "partially_accepted")], "last_send_unfinished", []),
        ([(1, "create", "partially_accepted"), (2, "patch", "live")], "compared", [1, 2]),
        ([(1, "patch", "superseded"), (2, "patch", "live")], "compared", [1, 2]),
        ([(1, "patch", "rejected"), (2, "patch", "live")], "compared", [2]),
    ],
)
def test_the_last_send(sends: list[Any], state: str, used: list[int]) -> None:
    found = last_send([_send(*one) for one in sends])
    assert found.state == state
    assert [s.payload_key for s in found.used] == [f"key-{n}" for n in used]


# ---- what it adds up to ----


def test_a_corrected_field_replaces_the_refused_one() -> None:
    sends = [_send(1, "create", "partially_accepted"), _send(2, "patch", "live")]
    records = {
        "key-1": {SKU: _item(item_name="Kurta", material="Coton", pattern="Solid")},
        "key-2": {SKU: _item(material="Cotton")},
    }
    refused = {(sends[0].id, SKU): frozenset({"attributes.fabric_type"})}
    state, items = added_up(last_send(sends), records, refused)
    assert state == "compared"
    assert _values(items) == {"item_name": "Kurta", "material": "Cotton", "pattern": "Solid"}


def test_a_size_added_later_is_compared_and_the_others_keep_their_record() -> None:
    sends = [_send(1, "create", "partially_accepted"), _send(2, "patch", "live")]
    records = {
        "key-1": {SKU: _item(item_name="Kurta", pattern="Solid"), "CHK-2": _item(size="Old")},
        "key-2": {
            SKU: _item(item_name="Kurta set"),
            "CHK-2": {**_item(item_name="Kurta set M", material="Cotton"), "whole": True},
        },
    }
    refused = {(sends[0].id, "CHK-2"): frozenset({"content.title", "attributes.fabric_type"})}
    state, items = added_up(last_send(sends), records, {(sends[0].id, SKU): frozenset(), **refused})
    assert state == "compared"
    assert _values(items) == {"item_name": "Kurta set", "pattern": "Solid"}
    # nothing of a size the marketplace refused was there before it was added
    assert _values(items, "CHK-2") == {"item_name": "Kurta set M", "material": "Cotton"}
    at = [s.responded_at for s in sends]
    assert items[SKU]["since"] == {"product_type": at[0], "pattern": at[0], "item_name": at[1]}
    assert items["CHK-2"]["since"] == dict.fromkeys(
        ("product_type", "item_name", "material"), at[1]
    )


def test_a_refused_field_that_was_not_sent_again_is_not_compared() -> None:
    sends = [_send(1, "create", "partially_accepted"), _send(2, "patch", "live")]
    records = {
        "key-1": {SKU: _item(item_name="Kurta", material="Coton"), "CHK-2": _item(material="x")},
        "key-2": {SKU: _item(item_name="Kurta set")},
    }
    refused = {(sends[0].id, SKU): frozenset({"attributes.fabric_type"})}
    _state, items = added_up(last_send(sends), records, refused)
    assert _values(items) == {"item_name": "Kurta set"}
    assert set(items) == {SKU}  # nothing is known of what Amazon took of the other size


def test_a_send_without_a_record_is_not_compared() -> None:
    full = last_send([_send(1, "create", "live")])
    assert added_up(full, {"key-1": None}, {})[0] == "not_recorded"
    assert added_up(full, {}, {})[0] == "not_available"
    later = last_send([_send(1, "create", "partially_accepted"), _send(2, "patch", "live")])
    assert added_up(later, {"key-1": {SKU: _item()}, "key-2": None}, {})[0] == "not_recorded"


def test_a_listing_kuinn_only_patched_has_the_patched_text() -> None:
    last = last_send([_send(n, "patch", "live") for n in (1, 2, 3)])
    records = {
        "key-1": {SKU: _item(item_name="Old")},
        "key-2": None,
        "key-3": {SKU: _item(product_description="New")},
    }
    state, items = added_up(last, records, {})
    assert (state, last.full) == ("compared", False)
    assert _values(items) == {"product_description": "New"}  # the title may have moved in 2
    assert added_up(last, {**records, "key-3": None}, {})[0] == "not_recorded"


# ---- what an update left out ----


def _offer(price: float, mrp: float) -> list[Any]:
    def step(amount: float) -> list[Any]:
        return [{"schedule": [{"value_with_tax": amount}]}]

    return [{"marketplace_id": HERE, "our_price": step(price), "maximum_retail_price": step(mrp)}]


OFFER = {"purchasable_offer": ["facts.mrp", "facts.selling_price"]}
SINCE = T0 - timedelta(days=9)


def _left(value: Any = None, *paths: str) -> dict[str, Any]:
    if value is None:
        return {"unknown": True, "paths": list(paths)}
    return {"value": value, "since": SINCE.isoformat(), "paths": list(paths)}


def _rows(item: dict[str, Any], **attributes: Any) -> dict[str, tuple[Any, ...]]:
    read = _read()
    read.attributes = attributes
    found = sent_check.judge("amazon", item, read, full=True)
    return {f.field: (f.result, f.sent, f.amazon) for f in found}


def test_a_left_out_price_is_still_what_kuinn_sent() -> None:
    last = last_send([_send(1, "create", "live"), _send(2, "update", "live")])
    title = {**_item(item_name="Kurta set"), "paths": {"item_name": ["content.title"]}}
    left = {
        "price": _left("499.0", "facts.selling_price"),
        "mrp": _left("999.0", "facts.mrp"),
        "material": _left([{"value": "Cotton", "marketplace_id": HERE}], "attributes.fabric_type"),
        "main_product_image_locator": _left("image:1@a", "images[0]"),
    }
    # the size nothing went out for is known by what was left out of it alone
    records = {
        "key-2": {
            SKU: {**title, "left_out": left},
            "CHK-2": {"product_type": "KURTA", "left_out": left},
        }
    }
    state, items = added_up(last, records, {})
    assert state == "compared" and set(items) == {SKU, "CHK-2"}
    one = items[SKU]
    assert _values(items) == {"item_name": "Kurta set", "material": "Cotton"}
    assert one["images"] == ["main_product_image_locator"]
    assert one["paths"]["material"] == ["attributes.fabric_type"]
    assert one["since"]["material"] == SINCE and one["since"]["item_name"] == last.at
    for sku in items:
        rows = _rows(items[sku], purchasable_offer=_offer(399, 999))
        assert rows["facts.selling_price"] == ("different", ("499",), ("399",))
        assert rows["facts.mrp"] == ("same", ("999",), ("999",))


def test_the_half_that_went_as_amazon_had_it_is_not_told_as_sent() -> None:
    last = last_send([_send(1, "update", "live")])
    item = {**_item(), "attributes": {"purchasable_offer": _offer(449, 899)}, "paths": OFFER}
    records = {"key-1": {SKU: {**item, "left_out": {"mrp": _left("999.0", "facts.mrp")}}}}
    _state, items = added_up(last, records, {})
    rows = _rows(items[SKU], purchasable_offer=_offer(449, 899))
    assert rows["facts.selling_price"] == ("same", ("449",), ("449",))
    assert rows["facts.mrp"] == ("different", ("999",), ("899",))


def test_a_value_kuinn_has_no_record_of_is_told_as_not_known() -> None:
    last = last_send([_send(1, "update", "live")])
    left = {
        "price": _left(None, "facts.selling_price"),
        "mrp": _left(None, "facts.mrp"),
        "material": _left(None, "attributes.fabric_type"),
    }
    _state, items = added_up(last, {"key-1": {SKU: {**_item(), "left_out": left}}}, {})
    cotton = [{"value": "Cotton"}]
    rows = _rows(items[SKU], purchasable_offer=_offer(399, 999), material=cotton)
    assert rows["facts.selling_price"] == ("not_known", (), ("399",))
    assert rows["attributes.material"] == ("not_known", (), ("Cotton",))
    assert [f for f, row in rows.items() if row[0] == "only_on_amazon"] == []
    # not there either: still no difference, as Kuinn cannot say that it sent one
    assert _rows(items[SKU], item_name=cotton)["attributes.material"] == ("not_known", (), ())


def test_a_later_send_ends_what_was_left_out_before_it() -> None:
    last = last_send([_send(1, "update", "live"), _send(2, "patch", "live")])
    left = {
        "price": _left("499", "facts.selling_price"),
        "mrp": _left("999", "facts.mrp"),
        "material": _left(None, "attributes.fabric_type"),
    }
    sent = {**_item(material="Linen"), "paths": {**OFFER, "material": ["attributes.fabric_type"]}}
    sent["attributes"]["purchasable_offer"] = _offer(449, 899)
    records = {
        "key-1": {SKU: {**_item(item_name="Kurta", pattern="Solid"), "left_out": left}},
        "key-2": {SKU: {**sent, "dropped": ["pattern"]}},
    }
    _state, items = added_up(last, records, {})
    assert "held" not in items[SKU] and not items[SKU].get("unknown")
    assert set(items[SKU]["attributes"]) == {"item_name", "material", "purchasable_offer"}
    assert "pattern" not in items[SKU]["since"]


def test_a_partly_taken_item_with_no_word_keeps_what_was_left_out() -> None:
    sends = [_send(1, "update", "partially_accepted"), _send(2, "patch", "live")]
    left = {
        "material": _left([{"value": "Cotton", "marketplace_id": HERE}], "attributes.fabric_type")
    }
    records = {
        "key-1": {SKU: {**_item(item_name="Not known"), "left_out": left}},
        "key-2": {SKU: _item(pattern="Solid")},
    }
    _state, items = added_up(last_send(sends), records, {})
    assert _values(items) == {"material": "Cotton", "pattern": "Solid"}


# ---- one listing ----


class _Store:
    def __init__(self, files: dict[str, Any]) -> None:
        self.files = files

    async def get(self, bucket: str, key: str, *, max_bytes: int | None = None) -> bytes:
        assert max_bytes
        found = self.files.get(key)
        if isinstance(found, Exception):
            raise found
        if found is None:
            raise StorageNotFound(key)
        return found if isinstance(found, bytes) else json.dumps(found).encode()


def _store(monkeypatch: pytest.MonkeyPatch, **files: Any) -> None:
    store = _Store({k.replace("_", "-"): v for k, v in files.items()})
    monkeypatch.setattr(sent_check, "get_storage", lambda: store)
    monkeypatch.setattr("app.services.submission_store.submissions_bucket", lambda: "b")


def _read(sku: str = SKU, at: datetime = T0 + timedelta(days=1), **attributes: Any) -> Any:
    return SimpleNamespace(
        seller_sku=sku,
        content={},
        product_type="KURTA",
        attributes={k: [{"value": v, "marketplace_id": HERE}] for k, v in attributes.items()},
        offers=[],
        created_at=at,
        fetched_at=at,
    )


def _gathered(state: str = "compared", **reads: Any) -> Gathered:
    last = last_send([_send(1, "create", "live")])
    return Gathered("amazon", last, state, reads={r.seller_sku: r for r in reads.values()})


async def test_the_fabric_amazon_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    items = {SKU: _item(item_name="Kurta", material="Cotton"), "CHK-2": _item(item_name="Kurta")}
    _store(monkeypatch, key_1={"sent": {"version": 1, "items": items}})
    state, found = await sent_check.settle(_gathered(a=_read(item_name="Kurta")))
    assert state == "compared"
    results = {f.field: f.result for f in found[SKU]}
    assert results["content.title"] == "same"
    assert results["attributes.material"] == "missing_on_amazon"
    assert found["CHK-2"] == []  # not read since the send


@pytest.mark.parametrize(
    ("file", "state"),
    [
        (None, "not_recorded"),
        ({"listing": {}}, "not_recorded"),
        (b"not json", "not_recorded"),
        ({"sent": {"items": [1]}}, "not_recorded"),
        (StorageUnavailable("down"), "not_available"),
        (PermissionError("no right to read, with a key in it"), "not_available"),
    ],
)
async def test_no_record(monkeypatch: pytest.MonkeyPatch, file: Any, state: str) -> None:
    _store(monkeypatch, **({} if file is None else {"key_1": file}))
    assert await sent_check.settle(_gathered(a=_read(item_name="Kurta"))) == (state, {})


async def test_waiting_until_amazon_is_done(monkeypatch: pytest.MonkeyPatch) -> None:
    _store(monkeypatch, key_1={"sent": {"version": 1, "items": {SKU: _item(item_name="K")}}})
    assert await sent_check.settle(_gathered("waiting", a=_read(item_name="x"))) == ("waiting", {})


def test_a_long_item_keeps_its_differences() -> None:
    from app.adapters.snapshots import SentField

    def field(n: int, result: Any) -> SentField:
        return SentField(f"p{n}", f"p{n}", "L", "text", result, (), (), True, frozenset())

    fields = [field(n, "same") for n in range(60)] + [field(60, "different")]
    kept, cut = sent_check._shown(fields)
    assert cut and len(kept) == 50
    assert kept[0].path == "p0" and kept[-1].path == "p60"


def test_what_changed_tells_only_the_differences_an_alert_may_tell() -> None:
    from app.adapters.registry import sent_compare

    fields = sent_compare(
        "amazon",
        _item(("main_product_image_locator",), item_name="Kurta", material="Cotton", brand="B"),
        content={},
        attributes={
            "item_name": [{"value": "Shirt", "marketplace_id": HERE}],
            "brand": [{"value": "C", "marketplace_id": HERE}],
        },
        offers=[],
        full=True,
    )
    read = _read()
    told = sent_check.problem_changes(_gathered(a=read), {SKU: fields}, SKU)
    assert [(c["label"], c["before"]["texts"], c["after"]["state"]) for c in told] == [
        ("Title", ["Kurta"], "known"),
        ("Material", ["Cotton"], "none"),
        ("Main image", [], "none"),
    ]
    assert told[2]["before"]["state"] == "not_known"  # its own address is not kept


async def test_an_alert_opens_without_its_values_when_they_cannot_be_told(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services import monitoring_alerts

    body = {"id": 1, "seller_sku": SKU, "changes": None, "changes_cut": None}
    found = _gathered(a=_read(item_name="Shirt"))

    async def broken(*_a: Any) -> Any:
        raise RuntimeError("a value that must not be logged")

    monkeypatch.setattr(sent_check, "settle_items", broken)
    assert await monitoring_alerts._with_sent(body, found) == body


# ---- one difference (T66) ----


def test_a_difference_is_named_by_its_send_its_item_and_both_values() -> None:
    from dataclasses import replace

    from app.adapters.registry import sent_compare

    sent = _item(item_name="Kurta", material="Cotton")
    read = {"item_name": [{"value": "Shirt", "marketplace_id": HERE}]}
    title, *_ = sent_compare("amazon", sent, content={}, attributes=read, offers=[], full=True)
    last = last_send([_send(1, "create", "live")])
    named = sent_check.difference_id(last, SKU, title)
    assert named == sent_check.difference_id(last, SKU, replace(title, label="another word"))
    others = {
        sent_check.difference_id(last_send([_send(2, "create", "live")]), SKU, title),
        sent_check.difference_id(last, "CHK-2", title),
        sent_check.difference_id(last, SKU, replace(title, sent=("Kurta set",))),
        sent_check.difference_id(last, SKU, replace(title, amazon=("Skirt",))),
        sent_check.difference_id(last, SKU, replace(title, path="attributes.material")),
    }
    assert named not in others and len(others) == 5


def test_each_part_remembers_when_it_was_last_sent() -> None:
    sends = [_send(1, "create", "live"), _send(2, "patch", "live")]
    records = {
        "key-1": {SKU: _item(("main_product_image_locator",), item_name="Kurta", material="x")},
        "key-2": {SKU: _item(material="Cotton")},
    }
    _state, items = added_up(last_send(sends), records, {})
    first, second = (s.responded_at for s in sends)
    assert items[SKU]["since"] == {
        "item_name": first,
        "main_product_image_locator": first,
        "product_type": first,
        "material": second,
    }


def test_the_price_is_never_a_difference_to_keep() -> None:
    from app.adapters.snapshots import SentField
    from app.services.sent_kept import can_keep, kept_key, kept_of

    def field(path: str, result: Any) -> SentField:
        return SentField(path, path, "L", "text", result, ("a",), ("b",), True, frozenset())

    assert can_keep(field("attributes.color", "different"))
    assert can_keep(field("product_type", "different"))
    assert not can_keep(field("attributes.color", "not_known"))
    assert not can_keep(field("attributes.color", "only_on_amazon"))
    assert not can_keep(field("price", "different"))
    assert not can_keep(field("mrp", "different"))
    key = kept_key("a|b|c", field("attributes.color", "different"))
    row = SimpleNamespace(dedupe_key=key, resolved_at=T0)
    rows: list[Any] = [row, SimpleNamespace(dedupe_key=key, resolved_at=None)]
    ((sku, path, _digest),) = kept_of(rows)
    assert (sku, path) == ("a|b|c", "attributes.color")


# ---- T66: a send again ----


def _current(*marks: str) -> Any:
    return SimpleNamespace(id=V2, changed_paths=list(marks))


@pytest.mark.parametrize(
    ("status", "reason", "state"),
    [
        ("needs_review", None, "waiting_for_approval"),
        ("validated", None, "waiting_for_approval"),
        ("approved", None, "approved"),
        ("publishing", None, "sending"),
        ("blocked", "rejected", "rejected"),
        ("blocked", "validation_errors", "not_sent"),
        ("failed", "publish_failed", "not_sent"),
    ],
)
def test_where_a_send_again_stands(status: str, reason: str | None, state: str) -> None:
    listing: Any = SimpleNamespace(status=status, status_reason=reason)
    found = sent_check.resend_of(listing, _current(f"resend|content.title|{SKU}"))
    assert found is not None
    assert (found.state, found.version_id) == (state, V2)
    assert found.only == {SKU: ("content.title",)}


def test_an_edit_or_a_sent_copy_is_no_send_again() -> None:
    waits: Any = SimpleNamespace(status="needs_review", status_reason=None)
    done: Any = SimpleNamespace(status="published", status_reason=None)
    assert sent_check.resend_of(waits, _current("content.title")) is None
    assert sent_check.resend_of(waits, None) is None
    assert sent_check.resend_of(done, _current(f"resend|content.title|{SKU}")) is None


def _field(path: str, result: str = "different", alertable: bool = True) -> Any:
    return SimpleNamespace(path=path, result=result, alertable=alertable)


def test_only_a_difference_with_its_own_field_can_be_sent_alone() -> None:
    item = {
        "paths": {
            "material": ["attributes.fabric_type"],
            "purchasable_offer": ["facts.selling_price", "facts.mrp"],
            "list_price": ["facts.mrp"],
        }
    }
    paths = sent_check.sendable_paths
    assert paths(_field("attributes.material"), item) == ("attributes.fabric_type",)
    assert paths(_field("attributes.material", "missing_on_amazon"), item)
    for refused in (
        _field("attributes.material", "same"),
        _field("attributes.material", "not_known"),
        _field("attributes.material", alertable=False),
        _field("attributes.purchasable_offer"),
        _field("attributes.list_price"),
        _field("attributes.color"),
    ):
        assert paths(refused, item) == (), refused
