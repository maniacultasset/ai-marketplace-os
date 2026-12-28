"""The HSN code and the packer contact on an Amazon item, and the name the manufacturer contact goes
under. Each is sent only when the seller gave it and the item's own stored definition declares the
attribute, in the shape and with the values that definition takes; with no stored definition the
payload is what it was before. The packer is scrubbed from issue texts like the manufacturer."""

from __future__ import annotations

import copy
import dataclasses
import json
import uuid
from typing import Any

import pytest
from app.adapters import registry
from app.adapters.amazon import constants as c
from app.adapters.amazon import mapping
from app.adapters.amazon.drift import align, blankable_names, diff, sellable_names
from app.adapters.amazon.repairs import REFUSED_ATTRIBUTES
from app.adapters.base import (
    PACKER_REJECTED_MESSAGE,
    PARTY_REJECTED_MESSAGE,
    SellerFacts,
    fact_paths,
    issue_text,
    party_secrets,
)
from app.core.redaction import redact
from app.core.resolved_facts import Classification, Commercial, Compliance, PartyFacts, ProductFacts
from app.services.hsn_suggest import suggest_hsn
from app.services.seller_facts import seller_facts
from app.services.submission_store import snapshot_bytes
from tests.adapters.amazon_support import (
    SELLER_FACTS,
    amazon_adapter,
    amazon_family,
    amazon_item,
    template,
    with_facts,
)
from tests.support.fake_marketplace import build_fake, ptd_fixture
from tests.unit.test_amazon_schema_check import ready

MID = mapping.DEFAULT_MARKETPLACE_ID
HSN, PACKER = c.EXTERNAL_PRODUCT_INFORMATION, c.PACKER_CONTACT
MAKER, RTIP_MAKER = c.MANUFACTURER_CONTACT, c.RTIP_MANUFACTURER_CONTACT
NEW = {HSN, PACKER, RTIP_MAKER}
GIVEN = dataclasses.replace(
    SELLER_FACTS,
    hsn_code="6211",
    packer_name="Sample Packers",
    packer_address="9 Dock Lane, Nashik, MH, 422001, IN",
)
PACKER_TEXT = "Sample Packers, 9 Dock Lane, Nashik, MH, 422001, IN"
MAKER_TEXT = "Test Mills Pvt Ltd, 1 Mill Road, Surat, GJ, 395003, IN"


def text(**value: Any) -> dict[str, Any]:
    """A `[{value, language_tag, marketplace_id}]` attribute as the definitions write one."""
    return {
        "type": "array",
        "items": {
            "type": "object",
            "required": ["value"],
            "properties": {
                "value": {"type": "string", **value},
                "language_tag": {"$ref": "#/$defs/language_tag"},
                "marketplace_id": {"$ref": "#/$defs/marketplace_id"},
            },
            "additionalProperties": False,
        },
    }


def hsn(entity: dict[str, Any] | None = None, **value: Any) -> dict[str, Any]:
    named = {"enum": ["gst_tax_code", "hsn_code"], "enumNames": ["GST Tax Code", "HSN Code"]}
    return {
        "type": "array",
        "items": {
            "type": "object",
            "required": ["entity", "value"],
            "properties": {
                "entity": {"type": "string", **(named if entity is None else entity)},
                "value": {"type": "string", **value},
                "marketplace_id": {"$ref": "#/$defs/marketplace_id"},
            },
            "additionalProperties": False,
        },
    }


def schema(
    properties: dict[str, Any] | None = None, *, required: tuple[str, ...] = ()
) -> dict[str, Any]:
    """The KURTA LISTING fixture with `properties` changed (None: the attribute is not declared)."""
    out: dict[str, Any] = copy.deepcopy(json.loads(ptd_fixture("KURTA.listing.schema.json")))
    for name, spec in (properties or {}).items():
        out["properties"].pop(name, None)
        if spec is not None:
            out["properties"][name] = spec
    out["required"] = [*out["required"], *required]
    return out


async def _built(facts: SellerFacts, stored: dict[str, Any] | None) -> tuple[Any, list[Any]]:
    ptd = None if stored is None else await ready(stored)
    (item,), errors = mapping.build(
        with_facts(amazon_item(sku="SKU-1", product_type_schema=ptd), facts)
    )
    return item, errors


def _attrs(item: Any) -> dict[str, Any]:
    return item.payload["attributes"]  # type: ignore[no-any-return]


# ---- what is sent ----


async def test_with_no_stored_definition_the_payload_is_what_it_was() -> None:
    before, _ = await _built(SELLER_FACTS, None)
    after, errors = await _built(GIVEN, None)
    assert errors == []
    assert json.dumps(after.payload) == json.dumps(before.payload)
    assert not NEW & set(_attrs(after))
    assert {"facts.hsn_code", "facts.packer"} <= set(after.skipped)


async def test_a_definition_that_declares_neither_changes_nothing() -> None:
    before, _ = await _built(SELLER_FACTS, schema())
    after, errors = await _built(GIVEN, schema())
    assert errors == []
    assert json.dumps(after.payload) == json.dumps(before.payload)


async def test_another_product_types_definition_is_not_asked() -> None:
    ptd = await ready(schema({HSN: hsn(), PACKER: text()}), product_type="SHIRT")
    (item,), _ = mapping.build(with_facts(amazon_item(product_type_schema=ptd), GIVEN))
    assert not NEW & set(_attrs(item))


async def test_both_go_in_the_shape_the_definition_declares() -> None:
    item, errors = await _built(GIVEN, schema({HSN: hsn(), PACKER: text()}))
    assert errors == [], [e.model_dump(mode="json") for e in errors]
    assert _attrs(item)[HSN] == [{"entity": "hsn_code", "value": "6211", "marketplace_id": MID}]
    assert _attrs(item)[PACKER] == [
        {"value": PACKER_TEXT, "language_tag": c.LANGUAGE_TAG, "marketplace_id": MID}
    ]
    assert {"facts.hsn_code", "facts.packer"} <= set(item.submitted)


async def test_a_definition_with_no_language_tag_is_sent_none() -> None:
    plain = text()
    del plain["items"]["properties"]["language_tag"]
    item, errors = await _built(GIVEN, schema({PACKER: plain}))
    assert errors == []
    assert _attrs(item)[PACKER] == [{"value": PACKER_TEXT, "marketplace_id": MID}]


@pytest.mark.parametrize(
    "facts",
    [
        SELLER_FACTS,
        dataclasses.replace(SELLER_FACTS, hsn_code="  ", packer_name=" ", packer_address=None),
    ],
)
async def test_what_the_seller_did_not_give_is_not_sent_or_guessed(facts: SellerFacts) -> None:
    """Never the manufacturer in the packer's place, never the suggested heading."""
    item, errors = await _built(facts, schema({HSN: hsn(), PACKER: text()}))
    assert errors == []
    assert not NEW & set(_attrs(item))
    assert not {"facts.hsn_code", "facts.packer"} & set(item.submitted)


async def test_a_packer_with_no_address_goes_by_name() -> None:
    facts = dataclasses.replace(GIVEN, packer_address=None)
    item, _ = await _built(facts, schema({PACKER: text()}))
    assert _attrs(item)[PACKER][0]["value"] == "Sample Packers"


@pytest.mark.parametrize(
    "entity",
    [
        {"enum": ["HSN Code"]},
        {"enum": ["a", "b"], "enumNames": ["GST Tax Code", "HSN code"]},
        {"anyOf": [{"type": "string"}, {"type": "string", "enum": ["HSN Code", "UPC"]}]},
    ],
)
async def test_the_hsn_entity_is_the_definitions_own_value(entity: dict[str, Any]) -> None:
    item, errors = await _built(GIVEN, schema({HSN: hsn(entity)}))
    assert errors == []
    assert _attrs(item)[HSN][0]["entity"] == ("b" if "enumNames" in entity else "HSN Code")


@pytest.mark.parametrize(
    "spec",
    [
        hsn({"enum": ["gst_tax_code"]}),
        hsn({}),  # free text: the wanted spelling is not known
        hsn(pattern="^[0-9]{8}$"),
        text(),  # no `entity`: another shape than the one we know
        {"type": "array", "items": {"type": "object", "properties": {}}},
    ],
)
async def test_an_optional_hsn_that_does_not_fit_is_left_out(spec: dict[str, Any]) -> None:
    item, errors = await _built(GIVEN, schema({HSN: spec}))
    assert errors == []
    assert HSN not in _attrs(item) and "facts.hsn_code" in item.skipped


async def test_an_optional_packer_that_does_not_fit_is_left_out() -> None:
    nested = {"type": "array", "items": {"type": "object", "properties": {"name": {}}}}
    for spec in (text(maxLength=20), nested):
        item, errors = await _built(GIVEN, schema({PACKER: spec}))
        assert errors == []
        assert PACKER not in _attrs(item) and "facts.packer" in item.skipped


async def test_a_required_value_that_does_not_fit_says_what_is_wrong() -> None:
    stored = schema({HSN: hsn(pattern="^[0-9]{8}$"), PACKER: text()}, required=(HSN, PACKER))
    _, errors = await _built(GIVEN, stored)
    assert [(e.field, e.error_code.value) for e in errors] == [
        ("facts.hsn_code", "PATTERN_MISMATCH")
    ]
    _, errors = await _built(SELLER_FACTS, stored)
    assert [(e.field, e.error_code.value) for e in errors] == [
        ("facts.hsn_code", "MISSING_ATTRIBUTE"),
        ("facts.packer", "MISSING_ATTRIBUTE"),
    ]


async def test_each_item_of_a_family_follows_its_own_definition() -> None:
    listing_type = await ready(schema({HSN: hsn(), PACKER: text()}))
    parent_type = await ready(json.loads(ptd_fixture("KURTA.schema.json")))
    sent = with_facts(
        amazon_family(product_type_schema=listing_type, parent_type_schema=parent_type), GIVEN
    )
    (parent, *children), errors = mapping.build(sent)
    assert errors == []
    assert not NEW & set(_attrs(parent))
    assert children and all({HSN, PACKER} <= set(_attrs(one)) for one in children)


# ---- the manufacturer contact's name ----


@pytest.mark.parametrize(
    ("changed", "names"),
    [
        ({}, {MAKER}),
        ({MAKER: None, RTIP_MAKER: text()}, {RTIP_MAKER}),
        ({RTIP_MAKER: text()}, {MAKER, RTIP_MAKER}),
        ({MAKER: None}, {MAKER}),  # neither declared: as today
        ({RTIP_MAKER: text(maxLength=5)}, {MAKER}),
    ],
)
async def test_the_manufacturer_contact_goes_under_the_declared_name(
    changed: dict[str, Any], names: set[str]
) -> None:
    item, errors = await _built(SELLER_FACTS, schema(changed))
    assert errors == [], [e.model_dump(mode="json") for e in errors]
    entry = {"value": MAKER_TEXT, "language_tag": c.LANGUAGE_TAG, "marketplace_id": MID}
    sent = {n: _attrs(item)[n] for n in (MAKER, RTIP_MAKER) if n in _attrs(item)}
    assert sent == {name: [entry] for name in names}


# ---- a live Kuinn listing's update ----


async def test_an_update_sends_both_once_the_definition_declares_them() -> None:
    adapter = amazon_adapter(build_fake())
    ptd = await ready(schema({HSN: hsn(), PACKER: text()}))
    sent = with_facts(amazon_item(product_type_schema=ptd), GIVEN)
    await adapter.create_listing(sent)
    unit = sent.units()[0]
    result = await adapter.update_listing(sent, fields={unit.seller_sku: list(fact_paths(unit))})
    status = {f.field: f.status for f in result.fields}
    assert status["facts.hsn_code"] == status["facts.packer"] == "succeeded"


# ---- the packer is personal data ----


@pytest.mark.parametrize(
    ("name", "message"), [(PACKER, PACKER_REJECTED_MESSAGE), (RTIP_MAKER, PARTY_REJECTED_MESSAGE)]
)
def test_an_issue_on_a_contact_attribute_keeps_a_fixed_text(name: str, message: str) -> None:
    index = mapping.reverse_index(template().template)
    assert issue_text("The value '9 dock lane' is invalid", [name], index) == message


@pytest.mark.parametrize("names", [None, ["item_name"], [PACKER]])
async def test_a_packer_echo_in_an_amazon_issue_is_scrubbed(names: list[str] | None) -> None:
    app = build_fake()
    ptd = await ready(schema({PACKER: text()}))
    sent = with_facts(amazon_item(product_type_schema=ptd), GIVEN)
    issue: dict[str, Any] = {
        "code": "90220",
        "message": "Packer 'SAMPLE PACKERS; 9 DOCK LANE / NASHIK - 422001' is not valid",
        "severity": "ERROR",
    }
    if names:
        issue["attributeNames"] = names
    app.state.fake.spapi_issues[sent.seller_sku] = [issue]
    result = await amazon_adapter(app).create_listing(sent)
    told = result.model_dump_json().casefold()
    assert "90220" in told
    for part in ("dock lane", "nashik", "422001", "sample packers"):
        assert part not in told, part


def test_the_packer_stays_out_of_logs_and_reprs() -> None:
    secrets = party_secrets(with_facts(amazon_item(), GIVEN))
    assert {PACKER_TEXT, MAKER_TEXT, "Sample Packers", "9 Dock Lane"} <= set(secrets)
    assert "9 Dock Lane" not in repr(GIVEN)
    for key in ("packer_address", PACKER, RTIP_MAKER):
        assert "Dock" not in json.dumps(redact({key: PACKER_TEXT}))
    assert NEW <= REFUSED_ATTRIBUTES


def test_a_live_read_never_takes_them_into_a_scan_or_an_import() -> None:
    """The packer must not reach a scan's request, and a new key there would turn every stored
    scan of a live listing into a paid new one."""
    index = registry.snapshot_index("amazon", template().template)
    assert not NEW & set(index)
    assert index[MAKER] == ("facts.manufacturer",)


# ---- where the facts come from ----


def test_seller_facts_carry_the_hsn_code_and_the_packer() -> None:
    def facts(**over: Any) -> SellerFacts:
        return seller_facts(
            ProductFacts(product_id=uuid.uuid4(), sku="S", level="standalone", **over)
        )

    packer = PartyFacts(legal_name="Sample Packers", address="9 Dock Lane")
    out = facts(compliance=Compliance(packer=packer), commercial=Commercial(hsn_code="6211"))
    assert (out.hsn_code, out.packer_name, out.packer_address) == (
        "6211",
        "Sample Packers",
        "9 Dock Lane",
    )
    empty = facts(compliance=Compliance(manufacturer=packer, packer=PartyFacts(address="9 Dock")))
    assert (empty.hsn_code, empty.packer_name, empty.packer_address) == (None, None, None)
    # the heading Kuinn suggests for the category is shown, never sent
    assert suggest_hsn("ethnic_wear_kurta_sets", None) is not None
    unanswered = facts(classification=Classification(category="ethnic_wear_kurta_sets"))
    assert unanswered.hsn_code is None


def test_the_submission_snapshot_names_them_only_when_given() -> None:
    def facts(given: SellerFacts) -> dict[str, Any]:
        sent = with_facts(amazon_item(), given)
        raw = json.loads(snapshot_bytes(sent, operation="create", field_paths=None, image_tags={}))
        (one,) = raw["facts"].values()
        return one  # type: ignore[no-any-return]

    keys = {"hsn_code", "packer_name", "packer_address"}
    assert not keys & set(facts(SELLER_FACTS))
    assert {k: facts(GIVEN)[k] for k in keys} == {
        "hsn_code": "6211",
        "packer_name": "Sample Packers",
        "packer_address": "9 Dock Lane, Nashik, MH, 422001, IN",
    }


def test_every_item_answers_for_them() -> None:
    for unit in amazon_family().units():
        assert {"facts.hsn_code", "facts.packer"} <= set(fact_paths(unit))


# ---- the definition reports ----


def test_a_definition_that_requires_them_is_not_unfed() -> None:
    assert set(NEW) <= set(sellable_names())
    assert {HSN, PACKER} <= set(blankable_names())
    stored = {"properties": {}, "required": sorted(NEW)}
    assert [d for d in diff(stored, [], "KURTA") if d.attribute in NEW] == []
    kinds = {r.attribute: r.kind for r in align(stored, template().template, "KURTA")}
    assert kinds == {
        HSN: "seller_optional",
        PACKER: "seller_optional",
        RTIP_MAKER: "seller_fixable",
    }
