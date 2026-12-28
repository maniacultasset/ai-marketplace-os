"""V2 week 2 T60: what was sent beside the last Amazon read, field by field."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from typing import Any

import pytest
from app.adapters.registry import sent_compare, sent_record
from tests.adapters.amazon_support import amazon_family, amazon_item

HERE = "A21TJRUUN4KGV"
SKU = "CMP-1"
Echo = dict[str, Any]


def _entry(value: Any, **more: Any) -> dict[str, Any]:
    return {"value": value, "marketplace_id": HERE, **more}


def _sent(item: Any = None, sku: str = SKU) -> dict[str, Any]:
    record = sent_record("amazon", item or amazon_item(sku=SKU), operation="create", fields=None)
    assert record is not None
    kept: dict[str, Any] = json.loads(json.dumps(record))["items"][sku]
    return kept


def _echo(sent: dict[str, Any]) -> Echo:
    """The read of an Amazon that keeps everything, its own photo addresses in our slots."""
    read: Echo = copy.deepcopy(sent["attributes"])
    for slot in sent["images"]:
        read[slot] = [{"media_location": f"https://m.example.test/{slot}.jpg"}]
    return read


def _results(
    sent: dict[str, Any], read: Echo, *, full: bool = True, offers: Any = (), **row: Any
) -> dict[str, Any]:
    content = {"product_type": sent["product_type"], **row}
    found = sent_compare(
        "amazon", sent, content=content, attributes=read, offers=list(offers), full=full
    )
    return {f.path.removeprefix("attributes."): f for f in found}


def _after(change: Callable[[Echo], None], **over: Any) -> dict[str, Any]:
    sent = _sent()
    read = _echo(sent)
    change(read)
    return _results(sent, read, **over)


def _put(name: str, *values: Any) -> Callable[[Echo], None]:
    def change(read: Echo) -> None:
        read[name] = [v if isinstance(v, dict) else _entry(v) for v in values]

    return change


def test_an_echo_is_the_same_everywhere() -> None:
    found = _after(lambda read: None)
    odd = {n: f.result for n, f in found.items() if f.result != "same" and f.kind != "image"}
    assert odd == {}
    assert {f.result for f in found.values() if f.kind == "image"} == {"not_known"}


def test_fabric_dropped_right_after_the_send_is_missing_on_amazon() -> None:
    def drop(read: Echo) -> None:
        del read["fabric_type"], read["material"]

    found = _after(drop)
    fabric = found["fabric_type"]
    assert (fabric.label, fabric.result, fabric.alertable) == ("Fabric", "missing_on_amazon", True)
    assert fabric.sent == ("100% Cotton",) and fabric.amazon == ()
    assert found["material"].result == "missing_on_amazon"
    assert found["item_name"].result == "same"


def test_a_fabric_still_told_in_another_field_is_no_alert() -> None:
    found = _after(lambda read: read.pop("fabric_type"))
    assert found["fabric_type"].result == "missing_on_amazon"
    assert not found["fabric_type"].alertable


@pytest.mark.parametrize(
    ("name", "values"),
    [
        ("item_name", ["another title"]),
        ("bullet_point", ["only one bullet"]),
        ("product_description", ["short"]),
        ("generic_keyword", ["organic cotton"]),
        ("color", ["Red"]),
        ("size", ["XS"]),
        ("fabric_type", ["100% Polyester"]),
        ("country_of_origin", ["CN"]),
        ("fit_type", ["Slim"]),
    ],
)
def test_another_value_is_different(name: str, values: list[Any]) -> None:
    item = amazon_item(sku=SKU)
    body = item.listing.model_copy(
        update={"attributes": {**item.listing.attributes, "size": "M", "fit": "relaxed"}}
    )
    sent = _sent(amazon_item(body, sku=SKU))
    read = _echo(sent)
    assert name in read
    _put(name, *values)(read)
    found = _results(sent, read)
    assert (found[name].result, found[name].alertable) == ("different", True)
    assert found[name].amazon == tuple(values)
    others = {n for n, f in found.items() if f.result in ("different", "missing_on_amazon")}
    assert others == {name}


def test_harmless_rewrites_are_the_same() -> None:
    sent = _sent()
    read = _echo(sent)
    title = read["item_name"][0]["value"]
    read["item_name"][0]["value"] = f"  {title.upper().replace(' ', '  ')} "
    words = read["product_description"][0]["value"]
    read["product_description"][0]["value"] = f"<p>{words.replace(' ', '&nbsp;')}</p><br/>"
    bullets = read["bullet_point"]
    bullets[3]["value"] = bullets[3]["value"].replace(" - ", " \N{EN DASH} ")
    terms = read["generic_keyword"][0]["value"].split()
    read["generic_keyword"] = [_entry(", ".join(reversed(terms))), _entry("one more")]
    read["material"] = [_entry("cotton"), _entry("Elastane")]
    read["country_of_origin"] = [_entry("India")]
    read["sleeve_length_description"] = [_entry("three_quarter_sleeve")]
    read["color"].append(_entry("Bleu", language_tag="fr_FR"))
    for entries in read.values():
        for entry in entries:
            entry.setdefault("source", "amazon")
    found = _results(sent, read)
    assert {n: f.result for n, f in found.items() if f.kind != "image" and f.result != "same"} == {}


@pytest.mark.parametrize(
    ("sent_entry", "read_entry", "result"),
    [
        ({"value": 30, "unit": "centimeters"}, {"value": "30.00", "unit": "cm"}, "same"),
        ({"value": 25.4, "unit": "centimeters"}, {"value": 10, "unit": "inches"}, "same"),
        ({"value": 500, "unit": "grams"}, {"value": 0.5, "unit": "kilograms"}, "same"),
        ({"value": 500, "unit": "grams"}, {"value": 400, "unit": "grams"}, "different"),
        ({"value": 500, "unit": "grams"}, {"value": 500, "unit": "bags"}, "not_known"),
        ({"value": 2}, {"value": "2.0"}, "same"),
        ({"value": True}, {"value": "Yes"}, "same"),
        ({"value": True}, {"value": False}, "different"),
        ({"value": True}, {"value": {"a": 1}}, "not_known"),
        ({"value": "M"}, {"name": "M"}, "not_known"),
        ({"value": "M"}, {"value": None}, "not_known"),
        (
            {"length": {"value": 1, "unit": "cm"}},
            {"width": {"value": 1, "unit": "cm"}},
            "not_known",
        ),
    ],
)
def test_numbers_units_and_shapes(
    sent_entry: dict[str, Any], read_entry: dict[str, Any], result: str
) -> None:
    sent = {"product_type": "KURTA", "attributes": {"thing": [sent_entry]}, "images": []}
    assert _results(sent, {"thing": [read_entry]})["thing"].result == result


@pytest.mark.parametrize(
    ("sent_size", "name", "read_size", "result"),
    [
        ("XXL", "size", "2XL", "same"),
        ("XS", "size_name", "X-Small", "same"),
        ("38", "size", "38.0", "same"),
        ("M", "size_name", "Medium Tall", "not_known"),
        ("M", "size", "L", "different"),
    ],
)
def test_a_size_under_another_name_or_spelling(
    sent_size: str, name: str, read_size: str, result: str
) -> None:
    sent = {"product_type": "KURTA", "attributes": {"size": [_entry(sent_size)]}, "images": []}
    assert _results(sent, {name: [_entry(read_size)]}, full=False)["size"].result == result


def test_each_size_is_compared_with_its_own_title() -> None:
    family = amazon_family()
    child = family.units()[1].seller_sku
    sent = _sent(family, child)
    assert sent["attributes"]["item_name"][0]["value"].endswith("- Navy, S")
    assert _results(sent, _echo(sent))["item_name"].result == "same"


def test_photos_are_missing_only_when_the_slot_is_empty() -> None:
    slots = _sent()["images"]
    found = _after(lambda read: read.pop(slots[1]))
    assert (found[slots[1]].label, found[slots[1]].result) == ("Image 2", "missing_on_amazon")
    assert found[slots[1]].alertable and found[slots[1]].sent == ()
    assert found[slots[0]].result == "not_known"


def test_a_photo_amazon_shows_or_moved_is_not_missing() -> None:
    main, other = _sent()["images"][:2]
    shown = [{"offerType": "SHOWN", "image": "https://m.example.test/x.jpg"}]
    assert _after(lambda read: read.pop(main), offers=shown)[main].result == "not_known"

    def none(read: Echo) -> None:
        del read[main], read[other]

    assert {f.result for f in _after(none, offers=shown).values() if f.kind == "image"} == {
        "not_known"
    }

    def moved(read: Echo) -> None:
        read["other_product_image_locator_4"] = read.pop(other)

    assert _after(moved)[other].result == "not_known"


def test_price_is_in_the_table_only() -> None:
    def cheaper(read: Echo) -> None:
        read["purchasable_offer"][0]["our_price"][0]["schedule"][0]["value_with_tax"] = "450.00"

    found = _after(cheaper)
    price = found["price"]
    assert (price.field, price.result, price.alertable) == (
        "facts.selling_price",
        "different",
        False,
    )
    assert (price.sent, price.amazon) == (("499",), ("450",))
    assert found["mrp"].result == "same" and not found["mrp"].alertable
    gone = _after(lambda read: read.pop("purchasable_offer"))
    assert gone["price"].result == "not_known"


@pytest.mark.parametrize("name", ["brand", "model_number", "target_gender", "manufacturer"])
def test_a_field_told_elsewhere_is_in_the_table_only(name: str) -> None:
    found = _after(_put(name, "Something Else"))[name]
    assert (found.result, found.alertable) == ("different", False)


def test_only_on_amazon_never_alerts_and_only_after_a_full_send() -> None:
    add = _put("season", "Summer")
    extra = _after(add)["season"]
    assert (extra.result, extra.alertable) == ("only_on_amazon", False)
    assert (extra.label, extra.amazon) == ("Product detail (season)", ("Summer",))
    assert "season" not in _after(add, full=False)


def test_nothing_read_is_not_known() -> None:
    sent = _sent()
    assert {f.result for f in _results(sent, {}).values() if f.path != "product_type"} == {
        "not_known"
    }


def test_another_product_type_is_in_the_table_only() -> None:
    sent = _sent()
    found = _results(sent, _echo(sent), product_type="SHIRT")["product_type"]
    assert (found.result, found.alertable) == ("different", False)


def test_the_kuinn_fields_behind_a_value_are_named() -> None:
    fabric = _after(lambda read: None)["material"]
    assert {"attributes.fabric_type", "attributes.material"} <= fabric.covers


@pytest.mark.parametrize("junk", [None, 5, "x", [], {}, [None], [[1]], {"a": {"b": []}}])
def test_any_stored_json_gives_an_answer(junk: Any) -> None:
    sent = _sent()
    read = dict.fromkeys(_echo(sent), junk)
    found = _results(sent, read)
    assert found["item_name"].result in ("missing_on_amazon", "not_known", "different")
    for part in (junk, {"attributes": junk, "images": junk, "paths": junk}):
        sent_compare("amazon", part, content=junk, attributes=junk, offers=junk, full=True)


def test_another_marketplace_has_no_answer() -> None:
    assert sent_compare("flipkart", _sent(), content={}, attributes={}, offers=[], full=True) == []
