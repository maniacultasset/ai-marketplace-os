"""Canonical listing -> Amazon Listings Items payloads (spec L10533; invariant 4; S20 T6, T7).

Pure and deterministic: no HTTP, socket or database, and the same input always builds the same
payloads. The pinned category template's adapter-only columns drive it: `product_type`, each
spec's `marketplace_field` and `value_map` (DATABASE.md:541-542, T49).

- `item_payload(listing, unit, template, *, marketplace_id)`: one item's PUT body, the field
  paths it sends, the paths it skips (unsupported or unmapped, images past nine, an image with
  no locator) and its value errors.
  - Attribute values go as `[{value, marketplace_id[, language_tag]}]`.
  - An enum value is looked up in the spec's `value_map` (normalized: strip, casefold, NFKC),
    else passed through in the template's spelling when it is an allowed value, else
    VALUE_NOT_ALLOWED with the submitted value.
  - A measurement is `{value, unit}`. Images are locators from `listing.image_refs`.
- `check(listing)`: every error that blocks a create, so nothing is sent:
  - no mapped template -> CATEGORY_NOT_MAPPED (`listing`); a template with a NULL
    `product_type` or no `marketplace_field` at all is not mapped;
  - a required attribute missing or blank -> MISSING_ATTRIBUTE;
  - an unmappable enum -> VALUE_NOT_ALLOWED;
  - a bad family (C10) -> VARIATION_INVALID (`variants`);
  - a seller SKU `.` or `..` (C16) -> VALUE_NOT_ALLOWED;
  - SI5: a sellable item with no barcode and no GTIN exemption -> IDENTIFIER_MISSING (a create
    only; the update path and the preview of a live listing, `AdapterListing.live`, pass
    `require_identifier=False`, CP-D14).
- `family_payloads(listing)`: the parent first (content, theme, `parentage_level parent`, and the
  relation field with no SKU where the stored definition takes it), then each child (content,
  attributes with its variant values, images, the parent link).
- `preview(listing)`: what a create would send, per item, and the mapping report.
- `reverse_index(template)`: Amazon attribute -> the field paths that feed it, so a marketplace
  issue on `generic_keyword` fails both keyword paths.
- DW2: with a stored Product Type Definition (`listing.product_type_schema`) for the template's
  product type, `build()` also checks each item's attributes against it
  (`schema_check.check_item`). Those errors have their own dedupe, keyed on (field, code,
  raw_code, message), and a schema `required` the template check already reported is left out.
  A definition for another product type is not used (one SCHEMA_INVALID warning); none at all
  changes nothing (AC10).

- SI2: each sellable item (standalone, child) carries the seller's offer (`purchasable_offer`
  with `our_price` and `maximum_retail_price`, `condition_type new_new`) under requirements
  `LISTING`; a parent stays `LISTING_PRODUCT_ONLY`. The seller facts `country_of_origin`,
  `fiber_composition` and `manufacturer` (plus `manufacturer_contact_information`) go through
  the template spec of the same key, at `facts.<key>` (`variants[<sku>].facts.<key>` for a
  child). A missing price, MRP, manufacturer or country is MISSING_ATTRIBUTE; a price above the
  MRP is PRICE_ABOVE_MRP; any other currency than INR, or a price out of range, is
  VALUE_NOT_ALLOWED. Messages name the field only: the manufacturer's address is never echoed.
  An image locator must be an https URL (`locator_ok`; `http://` only when the listing allows
  it, the `image:<id>` tag only in a preview). An enum VALUE_NOT_ALLOWED suggests the nearest
  allowed values.
- Item 15 (client, 2026-11-11): each sellable item carries the packed box as shipped,
  `item_package_dimensions` (length, width, height in centimeters) when all three sides are
  given and `item_package_weight` (grams) when the weight is, at `facts.package_dimensions` /
  `facts.package_weight`. A parent sends neither; a missing package is never an error here.
- SI8: every item (parent, child, standalone) carries `brand` (the effective brand) and
  `model_number` / `part_number` (the style number, else the style's or standalone's seller SKU);
  an apparel product type (`AUDIENCE_PRODUCT_TYPES`) also carries `target_gender`, `department`
  and `age_range_description` from the one `gender` fact (`c.AUDIENCE`). These facts are
  style-owned, so a problem is reported once per family at `facts.brand_name` / `facts.gender`
  for every role (CP-D2): no brand, or no gender on apparel, is MISSING_ATTRIBUTE; a gender
  outside the map is VALUE_NOT_ALLOWED (CP-D15). Every name and value is believed (DL-A).
- SI8 T5: a child's `item_name` is the family title plus ` - <Colour>, <Size>` (the template's
  mapped values for the family's axes only; `child_title`), cut to the stored definition's
  `item_name.maxLength` (else 200) by shortening the title at a word boundary, never the suffix.
- 28 December: the seller's HSN code (`facts.hsn_code`) and packer (`facts.packer`) go on every
  item whose own stored definition declares their attributes, in its shape (`compliance`); the
  manufacturer contact goes under the name or names that definition declares. With no stored
  definition, or one that declares none of them, the payload is what it was.
- Client item 5 (2026-11-12): every item of a mapped listing whose template names an Amazon
  browse node (`external_category_id`, digits only) sends it as `recommended_browse_nodes`
  (`[{value, marketplace_id}]`); with none set nothing is sent and nothing is guessed.

The adapter only adds errors; it never removes or downgrades a Rules Engine verdict (invariant
2): `required_attributes` and the enum vocabulary are the ones the engine checks.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Final, Literal
from uuid import UUID

from mkos_schemas.codes import ERROR_CODE_META, ErrorCode
from mkos_schemas.enums import ErrorSource, Marketplace, RetryClass, Severity
from mkos_schemas.errors import ErrorItem, ErrorReport
from mkos_schemas.jobs import AttributeSpec, CategoryTemplate
from mkos_schemas.listing import AttributeValue, CanonicalListing
from mkos_schemas.paths import is_valid_field_path

from app.adapters.amazon import compliance, schema_check, sizing
from app.adapters.amazon import constants as c
from app.adapters.amazon.repairs import apply_repairs
from app.adapters.base import (
    FACT_SPEC_KEYS,
    PACKAGE_PATHS,
    PACKER_PATH,
    PRICE_PATHS,
    STYLE_FACT_KEYS,
    AdapterItem,
    AdapterListing,
    AdapterPreview,
    AdapterTemplate,
    PreviewItem,
    ProductTypeSchema,
    SellerFacts,
    composition_text,
    fact_paths,
    locator_ok,
    nearest_values,
    submitted_fields,
    unit_images,
    whole_item,
)
from app.core.category_support import awaits_definition
from app.services.rules_engine.text import enum_match, submitted_keywords

DEFAULT_MARKETPLACE_ID: Final = "A21TJRUUN4KGV"
UNSAFE_SKUS: Final = frozenset({".", ".."})
_RETRYABLE: Final = frozenset({RetryClass.AUTO_RETRY, RetryClass.AI_CORRECT})

Payload = dict[str, Any]


@dataclass(frozen=True)
class MappedItem:
    unit: AdapterItem
    payload: Payload
    submitted: tuple[str, ...]
    skipped: tuple[str, ...]
    errors: tuple[ErrorItem, ...] = ()
    paths: tuple[str, ...] = field(default=())
    """Every field path this item answers for: `submitted` + `skipped`, sorted."""
    repaired: tuple[tuple[UUID, str, bytes, bytes], ...] = ()
    """SI11: the repairs applied (id, field path, from digest, to digest)."""
    stale_repairs: tuple[UUID, ...] = ()
    """SI11: the repairs whose seller value changed since (retired by the publish job)."""
    image_names: Mapping[str, str] = field(default_factory=dict)
    """SI8 CP-D4: the Amazon image attribute -> the `images[<version index>]` path it carries,
    for each image this item sent (a child's slots do not line up with the version index)."""


def normalize(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip().casefold()


def is_mapped(template: AdapterTemplate | None) -> bool:
    if template is None or not template.product_type:
        return False
    return any(spec.marketplace_field for spec in template.template.specs.values())


def error(
    path: str,
    code: ErrorCode,
    message: str,
    *,
    value: str | None = None,
    severity: Severity = Severity.ERROR,
    suggestion: str | None = None,
) -> ErrorItem:
    meta = ERROR_CODE_META[code]
    return ErrorItem(
        field=path if is_valid_field_path(path) else "listing",
        error_code=code,
        severity=severity,
        message=message,
        value_submitted=value,
        suggestion=suggestion,
        source=ErrorSource.AMAZON_ADAPTER,
        retryable=meta.retry_class in _RETRYABLE,
        marketplace=Marketplace.AMAZON,
        error_class=meta.error_class,
        retry_class=meta.retry_class,
    )


def sku_path(unit: AdapterItem) -> str:
    """Where an item-level problem is reported: `variants[<sku>]` for a child, else `listing`."""
    if unit.item_role == "child":
        path = f"variants[{unit.seller_sku}]"
        return path if is_valid_field_path(path) else "variants"
    return "listing"


def fact_path(unit: AdapterItem, key: str) -> str:
    """Where a seller-fact problem is reported: `facts.<key>`, or `variants[<sku>].facts.<key>`
    for a child (falling back to `facts.<key>` when the SKU makes no legal path)."""
    if unit.item_role == "child":
        path = f"variants[{unit.seller_sku}].facts.{key}"
        if is_valid_field_path(path):
            return path
    return f"facts.{key}"


# ---- values ----


def _entry(value: Any, marketplace_id: str, *, text: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = {"value": value, "marketplace_id": marketplace_id}
    if text:
        out["language_tag"] = c.LANGUAGE_TAG
    return out


def _is_blank(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list):
        return not any(not _is_blank(v) for v in value)
    return False


def map_enum(spec: AttributeSpec, value: str) -> str | None:
    """The Amazon spelling of an enum value, or None when it is not mappable."""
    key = normalize(value)
    for source, target in spec.value_map.items():
        if normalize(source) == key:
            return target
    if spec.allowed_values is None:
        return value if not spec.value_map else None
    for allowed in spec.allowed_values:
        if normalize(allowed) == key:
            return allowed
    # prod QA 2026-11-09: a photo or AI "regular fit" is the enum's "Regular"
    return enum_match(value, spec.allowed_values)


def _number(value: AttributeValue) -> int | float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return value
    if isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
        return int(number) if number.is_integer() else number
    return None


def _attribute_entries(
    key: str, spec: AttributeSpec, value: AttributeValue, marketplace_id: str, path: str
) -> tuple[list[dict[str, Any]] | None, ErrorItem | None]:
    values = value if isinstance(value, list) else [value]
    values = [v for v in values if not _is_blank(v)]
    entries: list[dict[str, Any]] = []
    for one in values:
        if spec.value_type == "enum":
            mapped = map_enum(spec, str(one))
            if mapped is None:
                shown = str(one)
                return None, error(
                    path,
                    ErrorCode.VALUE_NOT_ALLOWED,
                    f"{shown} is not an allowed Amazon value for {key}.",
                    value=shown,
                    suggestion=_suggest(spec, shown),
                )
            entries.append(_entry(mapped, marketplace_id))
        elif spec.value_type in ("number", "measurement"):
            number = _number(one)
            if number is None:
                shown = str(one)
                return None, error(
                    path, ErrorCode.VALUE_NOT_ALLOWED, f"{key} must be a number.", value=shown
                )
            if spec.value_type == "measurement":
                entries.append(
                    {"value": number, "unit": spec.unit, "marketplace_id": marketplace_id}
                )
            else:
                entries.append(_entry(number, marketplace_id, text=False))
        elif spec.value_type == "boolean":
            if not isinstance(one, bool):
                return None, error(
                    path,
                    ErrorCode.VALUE_NOT_ALLOWED,
                    f"{key} must be true or false.",
                    value=str(one),
                )
            entries.append(_entry(one, marketplace_id, text=False))
        else:
            entries.append(_entry(str(one), marketplace_id))
    return entries, None


def sent_entries(
    template: CategoryTemplate, key: str, value: AttributeValue
) -> list[dict[str, Any]]:
    """What a listing sends Amazon for the seller's `value` of `key`; empty when it sends nothing
    (no mapping for the key, or a value Amazon does not take)."""
    if _unsupported(template, key):
        return []
    entries, _ = _attribute_entries(
        key, template.specs[key], value, DEFAULT_MARKETPLACE_ID, f"attributes.{key}"
    )
    return entries or []


def _suggest(spec: AttributeSpec, value: str) -> str | None:
    if not spec.allowed_values:
        return None
    return "Allowed values include: " + ", ".join(nearest_values(value, spec.allowed_values))


# ---- SI2: the offer and the seller-fact attributes ----


def _money_error(unit: AdapterItem, key: str, amount: Decimal) -> ErrorItem | None:
    if amount <= 0 or amount > c.MAX_MONEY:
        return error(
            fact_path(unit, key),
            ErrorCode.VALUE_NOT_ALLOWED,
            f"{key} must be above 0 and at most {c.MAX_MONEY}.",
            value=str(amount),
        )
    return None


def _offer(
    unit: AdapterItem, facts: SellerFacts | None, marketplace_id: str
) -> tuple[dict[str, Any] | None, list[ErrorItem]]:
    """A sellable item's offer attributes, or None and the errors that keep it out."""
    errors: list[ErrorItem] = []
    mrp = None if facts is None else facts.mrp
    price = None if facts is None else facts.selling_price
    for key, amount in (("mrp", mrp), ("selling_price", price)):
        if amount is None:
            errors.append(
                error(
                    fact_path(unit, key),
                    ErrorCode.MISSING_ATTRIBUTE,
                    f"{key} is required to list the item for sale on Amazon.",
                )
            )
        elif (problem := _money_error(unit, key, amount)) is not None:
            errors.append(problem)
    currency = c.CURRENCY if facts is None or facts.currency is None else facts.currency
    if currency.strip().casefold() != c.CURRENCY.casefold():
        errors.append(
            error(
                fact_path(unit, "currency"),
                ErrorCode.VALUE_NOT_ALLOWED,
                f"currency must be {c.CURRENCY} on Amazon.in.",
                value=currency[:64],
            )
        )
    if not errors and mrp is not None and price is not None and price > mrp:
        errors.append(
            error(
                fact_path(unit, "selling_price"),
                ErrorCode.PRICE_ABOVE_MRP,
                "selling_price must not be above mrp.",
                value=str(price),
            )
        )
    if errors or mrp is None or price is None:
        return None, errors
    offer = {
        "marketplace_id": marketplace_id,
        "currency": c.CURRENCY,
        c.OUR_PRICE: [{"schedule": [{"value_with_tax": float(price)}]}],
        c.MRP_FIELD: [{"schedule": [{"value_with_tax": float(mrp)}]}],
    }
    return {
        c.OFFER_ATTRIBUTE: [offer],
        c.CONDITION_ATTRIBUTE: [{"value": c.CONDITION_NEW, "marketplace_id": marketplace_id}],
    }, []


def _identifier(
    unit: AdapterItem, facts: SellerFacts | None, marketplace_id: str, *, require: bool
) -> tuple[dict[str, Any], list[ErrorItem]]:
    """SI5 B2 (PLAN §2.7-2.8): a sellable item's barcode, else its GTIN exemption. With
    neither, a create (`require`) is IDENTIFIER_MISSING: the message names the SKU, never a
    value. An update of a live item is not refused (CP-D14). A parent sends neither."""
    if unit.item_role == "parent":
        return {}, []
    id_type = None if facts is None else c.IDENTIFIER_TYPES.get(facts.identifier_type or "")
    value = None if facts is None else facts.identifier_value
    if id_type is not None and value is not None and value.strip():
        entry = {"type": id_type, "value": value, "marketplace_id": marketplace_id}
        return {c.EXTERNAL_ID_ATTRIBUTE: [entry]}, []
    if facts is not None and facts.identifier_exempt:
        return {c.EXEMPTION_ATTRIBUTE: [{"value": True, "marketplace_id": marketplace_id}]}, []
    if not require:
        return {}, []
    message = (
        f"Amazon needs a barcode (EAN, UPC or GTIN) for {unit.seller_sku}, or mark it GTIN-exempt"
        " if Amazon approved an exemption for your brand."
    )
    return {}, [error(fact_path(unit, "identifier"), ErrorCode.IDENTIFIER_MISSING, message)]


def _measure(value: Decimal | int) -> int | float:
    number = Decimal(value)
    return int(number) if number == number.to_integral_value() else float(number)


def _package(
    unit: AdapterItem, facts: SellerFacts | None, marketplace_id: str
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Item 15: a sellable item's packed box (`c.PACKAGE_DIMENSIONS`, `c.PACKAGE_WEIGHT`) and
    the `facts.*` paths sent. The sides go only all three together; the weight on its own. A
    parent, or an item with no package facts, sends neither. Never an error: Amazon asks for the
    package and the "Needed" chips show it (`c.EXTRA_NEEDS`)."""
    if unit.item_role == "parent" or facts is None:
        return {}, []
    out: dict[str, list[dict[str, Any]]] = {}
    sent: list[str] = []
    sides = [facts.package_length_cm, facts.package_breadth_cm, facts.package_height_cm]
    given = [side for side in sides if side is not None and side > 0]
    if len(given) == len(sides):
        entry: dict[str, Any] = {
            name: {"value": _measure(side), "unit": c.PACKAGE_LENGTH_UNIT}
            for name, side in zip(("length", "width", "height"), given, strict=True)
        }
        entry["marketplace_id"] = marketplace_id
        out[c.PACKAGE_DIMENSIONS] = [entry]
        sent.append(PACKAGE_PATHS[0])
    weight = facts.package_weight_g
    if weight is not None and weight > 0:
        out[c.PACKAGE_WEIGHT] = [
            {
                "value": _measure(weight),
                "unit": c.PACKAGE_WEIGHT_UNIT,
                "marketplace_id": marketplace_id,
            }
        ]
        sent.append(PACKAGE_PATHS[1])
    return out, sent


def _sizing(
    listing: AdapterListing,
    unit: AdapterItem,
    mapped: CategoryTemplate | None,
    facts: SellerFacts | None,
    marketplace_id: str,
) -> tuple[dict[str, list[dict[str, Any]]], list[str]]:
    """Items 8 and 15 (`sizing`): a sellable item's product size and weight, its structured
    apparel size and its size-chart measurements, each only where the stored LISTING definition
    declares it, and the field paths that fed them."""
    if unit.item_role == "parent" or facts is None:
        return {}, []
    schema = listing.product_type_schema
    targets = frozenset(
        str(spec.marketplace_field)
        for spec in (mapped.specs.values() if mapped is not None else ())
        if spec.marketplace_field
    )
    out = sizing.item_size(facts, schema, marketplace_id, mapped=targets)
    sent: list[str] = []
    if sizing.ITEM_DIMENSIONS in out:
        sent.append(_attribute_or_fact(listing, unit, "product_dimensions"))
    if sizing.ITEM_WEIGHT in out:
        sent.append(_attribute_or_fact(listing, unit, "product_weight"))
    size = sizing.apparel_size(facts, schema, marketplace_id)
    if size is not None:
        out[sizing.APPAREL_SIZE] = [size]
        sent.append(sku_path(unit) if unit.item_role == "child" else "attributes.size")
    measures = sizing.chart_measures(facts, schema, marketplace_id)
    if measures:
        out.update(measures)
        sent.append(fact_path(unit, "size_measurements"))
    return out, sent


def _attribute_or_fact(listing: AdapterListing, unit: AdapterItem, key: str) -> str:
    return f"attributes.{key}" if key in listing.listing.attributes else fact_path(unit, key)


PACKAGE_WARNINGS: Final[Mapping[str, str]] = MappingProxyType(
    {
        PACKAGE_PATHS[0]: "Amazon asks for the package size: the packed box's length, breadth "
        "and height in cm. Add it before you publish.",
        PACKAGE_PATHS[1]: "Amazon asks for the package weight: the packed box with the product "
        "inside, in grams. Add it before you publish.",
    }
)


def package_warnings(listing: AdapterListing) -> list[ErrorItem]:
    """Item 15: one WARNING per package fact a sellable item would not send, at `facts.<key>`
    (once per listing, never per child). A warning, not a block: the stored LISTING definitions
    do not list the package as required. When a stored definition does, its schema check reports
    the missing attribute (an ERROR while enforced) and the caller keeps that one only."""
    missing: set[str] = set()
    for unit in listing.units():
        if unit.item_role == "parent":
            continue
        _, sent = _package(unit, listing.unit_facts.get(unit.product_id), DEFAULT_MARKETPLACE_ID)
        missing |= set(PACKAGE_PATHS) - set(sent)
    return [
        error(path, ErrorCode.MISSING_ATTRIBUTE, PACKAGE_WARNINGS[path], severity=Severity.WARNING)
        for path in PACKAGE_PATHS
        if path in missing
    ]


def _fact_attributes(
    unit: AdapterItem,
    mapped: CategoryTemplate | None,
    facts: SellerFacts | None,
    marketplace_id: str,
    schema: ProductTypeSchema | None,
) -> tuple[dict[str, list[dict[str, Any]]], list[str], list[ErrorItem]]:
    """(Amazon attribute -> entries, the `facts.*` paths sent, errors) for one item's seller
    facts. `schema`: the item's own stored definition. Each goes through the pinned template's spec
    of the same key; a missing manufacturer or country is MISSING_ATTRIBUTE whatever the template
    version (D6)."""
    out: dict[str, list[dict[str, Any]]] = {}
    sent: list[str] = []
    errors: list[ErrorItem] = []
    if mapped is None:
        return out, sent, errors
    for key in FACT_SPEC_KEYS:
        path = fact_path(unit, key)
        value: str | None
        if key == "country_of_origin":
            value = None if facts is None else facts.country_of_origin
        elif key == "manufacturer":
            value = None if facts is None else facts.manufacturer_name
        else:
            try:
                value = (
                    None
                    if facts is None
                    else composition_text(
                        facts.fiber_composition_text, facts.fiber_composition_parts
                    )
                )
            except ValueError:
                errors.append(
                    error(
                        path,
                        ErrorCode.VALUE_NOT_ALLOWED,
                        "fiber_composition must list each fibre with a percent, adding up to 100.",
                    )
                )
                continue
        if key in ("manufacturer", "country_of_origin") and _is_blank(value):
            errors.append(
                error(
                    path,
                    ErrorCode.MISSING_ATTRIBUTE,
                    f"{key} is required to list the item on Amazon.",
                )
            )
            continue
        if value is None or _is_blank(value) or _unsupported(mapped, key):
            continue
        spec = mapped.specs[key]
        shown = None if key == "manufacturer" else value
        entries, problem = _attribute_entries(key, spec, value, marketplace_id, path)
        if problem is not None:
            if shown is None:  # never echo a party value
                problem = problem.model_copy(update={"value_submitted": None, "suggestion": None})
            errors.append(problem)
            continue
        if not entries:
            continue
        out.setdefault(str(spec.marketplace_field), []).extend(entries)
        sent.append(f"facts.{key}")
        if key == "manufacturer" and facts is not None:
            address = (facts.manufacturer_address or "").strip()
            contact = f"{value}, {address}" if address else value
            second = c.RTIP_MANUFACTURER_CONTACT
            entries = compliance.contact(schema, second, contact, marketplace_id)
            if entries:
                out[second] = entries
            if schema_check.declares(schema, c.MANUFACTURER_CONTACT) or not schema_check.declares(
                schema, second
            ):
                out[c.MANUFACTURER_CONTACT] = [_entry(contact, marketplace_id)]
    if facts is None:
        return out, sent, errors
    # `seller_facts` gives no packer address without a name
    packer = ", ".join(
        part for one in (facts.packer_name, facts.packer_address) if (part := (one or "").strip())
    )
    for name, path, entries in (
        (
            c.PACKER_CONTACT,
            PACKER_PATH,
            compliance.contact(schema, c.PACKER_CONTACT, packer, marketplace_id),
        ),
        (
            c.EXTERNAL_PRODUCT_INFORMATION,
            "facts.hsn_code",
            compliance.hsn_code(schema, (facts.hsn_code or "").strip(), marketplace_id),
        ),
    ):
        if entries:
            out[name] = entries
            sent.append(path)
    return out, sent, errors


def _identity_attributes(
    unit: AdapterItem,
    product_type: str | None,
    facts: SellerFacts | None,
    style_sku: str,
    marketplace_id: str,
) -> tuple[dict[str, list[dict[str, Any]]], list[str], list[ErrorItem]]:
    """SI8 T3: (Amazon attribute -> entries, the `facts.*` paths sent, errors) for one item's
    brand, audience and model/part number. Errors are at `facts.<key>` for every role (CP-D2)."""
    out: dict[str, list[dict[str, Any]]] = {}
    sent: list[str] = []
    errors: list[ErrorItem] = []
    brand = None if facts is None else facts.brand_name
    if brand is None or _is_blank(brand):
        errors.append(
            error(
                "facts.brand_name",
                ErrorCode.MISSING_ATTRIBUTE,
                "brand_name is required to list the item on Amazon.",
            )
        )
    else:
        out[c.BRAND_ATTRIBUTE] = [_entry(brand.strip(), marketplace_id)]
        sent.append("facts.brand_name")
    if product_type in c.AUDIENCE_PRODUCT_TYPES:
        gender = None if facts is None else facts.gender
        audience = None if gender is None else c.AUDIENCE.get(gender.strip().casefold())
        if gender is None or _is_blank(gender):
            errors.append(
                error(
                    "facts.gender",
                    ErrorCode.MISSING_ATTRIBUTE,
                    "gender is required to list apparel on Amazon.",
                    suggestion="Add the gender on the product page, then check again.",
                )
            )
        elif audience is None:
            shown = gender[:64]
            errors.append(
                error(
                    "facts.gender",
                    ErrorCode.VALUE_NOT_ALLOWED,
                    f"{shown} is not an audience Amazon apparel takes.",
                    value=shown,
                    suggestion="Allowed values include: "
                    + ", ".join(nearest_values(shown, list(c.AUDIENCE))),
                )
            )
        else:
            for name in c.AUDIENCE_ATTRIBUTES:
                out[name] = [_entry(audience[name], marketplace_id, text=name in c.TEXT_IDENTITY)]
            sent.append("facts.gender")
    number = None if facts is None else facts.style_number
    model = number.strip() if number is not None and not _is_blank(number) else style_sku
    for name in (c.MODEL_NUMBER, c.PART_NUMBER):
        out[name] = [_entry(model, marketplace_id, text=False)]
    sent.append("facts.style_number")  # CP-D12: the SKU fallback counts as sent
    return out, sent, errors


_TITLE_TRAIL: Final = ",-\u2013|/"  # comma, hyphen, en dash, bar, slash


def child_title(title: str, colour: str | None, size: str | None, limit: int) -> str:
    """SI8 T5: `title` + ` - <colour>, <size>` (the parts present, in that order), at most
    `limit` code points. The title is cut (at the last whitespace when the cut lands inside a
    word; trailing whitespace, `,-|/`, the en dash and combining marks stripped), never the suffix. No part
    -> the title unchanged; no room for any title -> the title unchanged (the PTD check reports
    it)."""
    parts = [p for p in (colour, size) if p]
    if not parts:
        return title
    suffix = " - " + ", ".join(parts)
    if len(title) + len(suffix) <= limit:
        return title + suffix
    room = limit - len(suffix)
    if room < 1:
        return title
    cut = title[:room]  # len(title) > room here
    if not title[room].isspace() and not cut[-1].isspace():  # the cut lands inside a word
        space = max((i for i, ch in enumerate(cut) if ch.isspace()), default=-1)
        if space > 0:
            cut = cut[:space]
    cut = _trim(cut)
    if not cut:
        cut = _trim(title[:room]) or title[:room]
    return cut + suffix


def _trim(text: str) -> str:
    while True:
        before = text
        text = text.rstrip().rstrip(_TITLE_TRAIL)
        while text and unicodedata.combining(text[-1]):
            text = text[:-1]
        if text == before:
            return text


def _child_title(listing: AdapterListing, unit: AdapterItem, mapped: CategoryTemplate) -> str:
    title = listing.listing.content.title
    axes = _axes(listing) or frozenset()
    shown: dict[str, str | None] = {}
    for axis in ("color", "size"):
        value = unit.variant_attributes.get(axis)
        spec = mapped.specs.get(axis)
        if axis not in axes or value is None or spec is None or spec.value_type != "enum":
            shown[axis] = None
            continue
        shown[axis] = map_enum(spec, value)  # unmappable -> no part (already VALUE_NOT_ALLOWED)
    limit = (
        schema_check.value_max_length(
            listing.product_type_schema, c.CONTENT_FIELDS["content.title"]
        )
        or c.ITEM_NAME_MAX
    )
    return child_title(title, shown["color"], shown["size"], limit)


def _keywords(listing: CanonicalListing) -> str:
    """The Rules Engine's own joined keyword value, so what is sent is what was checked."""
    return submitted_keywords(listing.keywords)


def _unsupported(template: CategoryTemplate, key: str) -> bool:
    spec = template.specs.get(key)
    return (
        key in template.unsupported_attributes
        or spec is None
        or spec.requirement == "unsupported"
        or not spec.marketplace_field
    )


def required_keys(template: CategoryTemplate) -> list[str]:
    keys = set(template.required_attributes)
    keys |= {k for k, s in template.specs.items() if s.requirement == "required"}
    return sorted(keys)


def unit_attributes(listing: AdapterListing, unit: AdapterItem) -> dict[str, AttributeValue]:
    """The attribute values one item sends: the listing's, with a child's variant values on top;
    a parent leaves out the variation axes (its children carry them)."""
    attributes: dict[str, AttributeValue] = dict(listing.listing.attributes)
    if unit.item_role == "child":
        attributes.update(unit.variant_attributes)
    elif unit.item_role == "parent":
        for axis in _axes(listing) or frozenset():
            attributes.pop(axis, None)
    return attributes


def unit_paths(listing: AdapterListing, unit: AdapterItem) -> list[str]:
    paths = set(submitted_fields(listing.listing))
    paths |= {f"attributes.{k}" for k in unit.variant_attributes}
    return sorted(paths)


def item_payload(
    listing: AdapterListing,
    unit: AdapterItem,
    template: AdapterTemplate | None,
    *,
    marketplace_id: str = DEFAULT_MARKETPLACE_ID,
    preview: bool = False,
    require_identifier: bool = True,
) -> MappedItem:
    body = listing.listing
    attributes: dict[str, Any] = {}
    sent: list[str] = []
    skipped: list[str] = []
    errors: list[ErrorItem] = []

    attributes[c.CONTENT_FIELDS["content.title"]] = [_entry(body.content.title, marketplace_id)]
    bullets = [b for b in body.content.bullets if not _is_blank(b)]
    if bullets:
        attributes[c.CONTENT_FIELDS["content.bullets"]] = [
            _entry(b, marketplace_id) for b in bullets
        ]
        sent.append("content.bullets")
    else:
        skipped.append("content.bullets")
    attributes[c.CONTENT_FIELDS["content.description"]] = [
        _entry(body.content.description, marketplace_id)
    ]
    sent += ["content.title", "content.description"]
    keyword_paths = [p for p in c.KEYWORD_PATHS if getattr(body.keywords, p.split(".")[1])]
    if keyword_paths:
        attributes[c.KEYWORD_ATTRIBUTE] = [_entry(_keywords(body), marketplace_id)]
        sent += keyword_paths

    mapped = template.template if is_mapped(template) and template is not None else None
    values = unit_attributes(listing, unit)
    for key in sorted(set(body.attributes) | set(unit.variant_attributes)):
        path = f"attributes.{key}"
        if key not in values or mapped is None or _unsupported(mapped, key):
            skipped.append(path)
            continue
        spec = mapped.specs[key]
        where = path
        if unit.item_role == "child" and key in unit.variant_attributes:
            where = sku_path(unit)
        entries, problem = _attribute_entries(key, spec, values[key], marketplace_id, where)
        if problem is not None:
            errors.append(problem)
            skipped.append(path)
            continue
        if not entries:
            skipped.append(path)
            continue
        attributes.setdefault(str(spec.marketplace_field), []).extend(entries)
        sent.append(path)

    facts = listing.unit_facts.get(unit.product_id)
    own = _own_definition(listing, unit.item_role)
    if own is not None and template is not None and own.product_type != template.product_type:
        own = None  # another product type's definition says nothing about this item
    extra, fact_sent, fact_errors = _fact_attributes(unit, mapped, facts, marketplace_id, own)
    for name, entries in extra.items():
        attributes.setdefault(name, []).extend(entries)
    sent += fact_sent
    errors += fact_errors
    if mapped is not None and template is not None:
        style_sku = listing.seller_sku
        ident, ident_sent, ident_errors = _identity_attributes(
            unit, template.product_type, facts, style_sku, marketplace_id
        )
        attributes.update(ident)
        sent += ident_sent
        errors += ident_errors
    if unit.item_role == "child" and mapped is not None:
        attributes[c.CONTENT_FIELDS["content.title"]] = [
            _entry(_child_title(listing, unit, mapped), marketplace_id)
        ]
    if unit.item_role != "parent":
        offer, offer_errors = _offer(unit, facts, marketplace_id)
        errors += offer_errors
        if offer is not None:
            attributes.update(offer)
            sent += list(PRICE_PATHS)
    barcode, barcode_errors = _identifier(unit, facts, marketplace_id, require=require_identifier)
    attributes.update(barcode)
    errors += barcode_errors
    package, package_sent = _package(unit, facts, marketplace_id)
    attributes.update(package)
    attributes.update(_browse_node(template, marketplace_id))
    sent += package_sent
    sized, sized_sent = _sizing(listing, unit, mapped, facts, marketplace_id)
    attributes.update(sized)  # a structured item_dimensions replaces the template's text entry
    sent += sized_sent
    skipped += list(fact_paths(unit))

    image_names: dict[str, str] = {}
    skipped += [f"images[{i}]" for i in range(len(body.images))]  # the ones it does not send
    if unit.item_role != "parent":
        # SI8 T4: a colour child sends its own colourway's images, then the style-level ones
        for position, one in enumerate(unit_images(listing, unit)):
            path, locator = f"images[{one.index}]", one.locator
            if position >= c.MAX_IMAGES or not locator:
                skipped.append(path)
                continue
            if not locator_ok(locator, preview=preview, allow_http=listing.allow_http_images):
                errors.append(
                    error(
                        path,
                        ErrorCode.VALUE_NOT_ALLOWED,
                        "Each image must be a public https link.",
                    )
                )
                skipped.append(path)
                continue
            name = c.MAIN_IMAGE if position == 0 else c.OTHER_IMAGES[position - 1]
            attributes[name] = [{"media_location": locator, "marketplace_id": marketplace_id}]
            image_names[name] = path
            sent.append(path)

    axes = _axes(listing)
    if unit.item_role == "parent" and axes is not None and axes in c.AMAZON_THEMES:
        attributes[c.PARENTAGE_ATTRIBUTE] = [{"value": "parent", "marketplace_id": marketplace_id}]
        attributes[c.THEME_ATTRIBUTE] = [{"name": c.AMAZON_THEMES[axes]}]
        # Amazon's guide sends it on the parent too, with no SKU. Only where the stored definition
        # takes it like that: one that asks for a parent SKU would refuse the parent
        relation = [{"child_relationship_type": "variation", "marketplace_id": marketplace_id}]
        if schema_check.declares(own, c.RELATIONSHIP_ATTRIBUTE) and schema_check.fits(
            own, c.RELATIONSHIP_ATTRIBUTE, relation
        ):
            attributes[c.RELATIONSHIP_ATTRIBUTE] = relation
    elif unit.item_role == "child":
        attributes[c.PARENTAGE_ATTRIBUTE] = [{"value": "child", "marketplace_id": marketplace_id}]
        attributes[c.RELATIONSHIP_ATTRIBUTE] = [
            {
                "child_relationship_type": "variation",
                "parent_sku": listing.seller_sku,
                "marketplace_id": marketplace_id,
            }
        ]
        if axes is not None and axes in c.AMAZON_THEMES:
            attributes[c.THEME_ATTRIBUTE] = [{"name": c.AMAZON_THEMES[axes]}]

    # SI11 (T10): the listing's adapter-side repairs, while their seller value is unchanged
    applied = apply_repairs(attributes, listing, unit)
    attributes = applied.attributes
    sent += [path for _id, path, _from, _to in applied.repaired]
    payload: Payload = {
        "productType": template.product_type if mapped is not None and template else None,
        "requirements": (
            c.REQUIREMENTS_PARENT if unit.item_role == "parent" else c.REQUIREMENTS_SELLABLE
        ),
        "attributes": {k: attributes[k] for k in sorted(attributes)},
    }
    return MappedItem(
        unit=unit,
        payload=payload,
        submitted=tuple(sorted(set(sent))),
        skipped=tuple(sorted(set(skipped) - set(sent))),
        errors=tuple(errors),
        paths=tuple(sorted(set(sent) | set(skipped))),
        repaired=applied.repaired,
        stale_repairs=applied.stale,
        image_names=image_names,
    )


def browse_node(template: AdapterTemplate | None) -> str | None:
    """Client item 5: the template's Amazon browse node id (`external_category_id`), when it is
    set and is a node id (digits only); None otherwise, and then nothing is sent."""
    if template is None or not is_mapped(template):
        return None
    node = (template.external_category_id or "").strip()
    return node if re.fullmatch(c.BROWSE_NODE_PATTERN, node) else None


def _browse_node(template: AdapterTemplate | None, marketplace_id: str) -> Payload:
    """`recommended_browse_nodes` for every item of a mapped listing whose template names a
    node; an empty dict otherwise (no id is ever guessed)."""
    node = browse_node(template)
    if node is None:
        return {}
    return {c.BROWSE_NODE_ATTRIBUTE: [{"value": node, "marketplace_id": marketplace_id}]}


IMAGE_NAMES: Final = frozenset({c.MAIN_IMAGE, *c.OTHER_IMAGES})


def item_index(
    index: Mapping[str, tuple[str, ...]], item: MappedItem
) -> Mapping[str, tuple[str, ...]]:
    """SI8 CP-D4: `index` for one item: the listing-wide image rows replaced by the image
    attributes this item sent, each feeding its own `images[<version index>]` path."""
    out = {name: paths for name, paths in index.items() if name not in IMAGE_NAMES}
    out.update({name: (path,) for name, path in item.image_names.items()})
    return dict(sorted(out.items()))


def expand_paths(
    paths: Sequence[str], index: Mapping[str, tuple[str, ...]], carried: Sequence[str]
) -> list[str]:
    """`paths` plus every path that feeds the same Amazon attribute (C6)."""
    out = set(paths)
    for feeds in index.values():
        if out & set(feeds):
            out |= {p for p in feeds if p in carried}
    return sorted(out)


def asked_paths(one: MappedItem, paths: Sequence[str]) -> Sequence[str]:
    """The fields a PATCH of `paths` is about: a refusal that named no field (`whole_item`) is
    every field the item carries, as a full update sends it."""
    return one.paths if whole_item(one.unit.seller_sku, paths) else paths


@dataclass(frozen=True)
class PatchChoice:
    """What a PATCH of some field paths sends for one item."""

    scope: list[str]
    """Every path the PATCH answers for (`expand_paths`)."""
    blocked: dict[str, ErrorItem]
    names: list[str]
    """The attributes it replaces, sorted."""


def patch_choice(
    listing: AdapterListing,
    one: MappedItem,
    index: Mapping[str, tuple[str, ...]],
    errors: Sequence[ErrorItem],
    paths: Sequence[str],
) -> PatchChoice:
    """The one rule of which attributes a PATCH of `paths` carries: the adapter sends them, and the
    record of what was sent (`sent.sent_record`) names the same ones."""
    own = item_index(index, one)
    scope = expand_paths(asked_paths(one, paths), own, one.paths)
    blocked = {e.field: e for e in errors if e.field in scope}
    attributes = one.payload["attributes"]
    # SI11 (T10): a repaired attribute rides with its field path; a dropped one (`drop_locked`)
    # is simply not in the payload, so no `delete` op is sent
    repaired_ids = {rid for rid, _path, _from, _to in one.repaired}
    repaired = {
        r.attribute
        for r in listing.repairs
        if r.id in repaired_ids and r.field_path in scope and r.value is not None
    }
    names = {
        name
        for name, feeds in own.items()
        if name in attributes and any(p in scope and p not in blocked for p in feeds)
    }
    return PatchChoice(scope, blocked, sorted(names | (repaired & set(attributes))))


def reverse_index(template: CategoryTemplate | None) -> Mapping[str, tuple[str, ...]]:
    """Amazon attribute -> the field paths that feed it (sorted)."""
    index: dict[str, set[str]] = {}
    for path, name in c.CONTENT_FIELDS.items():
        index.setdefault(name, set()).add(path)
    index[c.KEYWORD_ATTRIBUTE] = set(c.KEYWORD_PATHS)
    index[c.MAIN_IMAGE] = {"images[0]"}
    for i, name in enumerate(c.OTHER_IMAGES, start=1):
        index[name] = {f"images[{i}]"}
    for name in c.VARIATION_ATTRIBUTES:
        index[name] = {"variants"}
    # SI2: the offer feeds the two price paths; `condition_type` is left out, so an issue on it
    # fails `listing` and a price retry patches the offer only
    index[c.OFFER_ATTRIBUTE] = set(PRICE_PATHS)
    index[c.MANUFACTURER_CONTACT] = {"facts.manufacturer"}
    index[c.RTIP_MANUFACTURER_CONTACT] = {"facts.manufacturer"}
    index[c.PACKER_CONTACT] = {PACKER_PATH}
    index[c.EXTERNAL_PRODUCT_INFORMATION] = {"facts.hsn_code"}
    # item 15: the packed box
    index[c.PACKAGE_DIMENSIONS] = {PACKAGE_PATHS[0]}
    index[c.PACKAGE_WEIGHT] = {PACKAGE_PATHS[1]}
    # SI8: the style identity facts
    index[c.BRAND_ATTRIBUTE] = {"facts.brand_name"}
    for name in c.AUDIENCE_ATTRIBUTES:
        index[name] = {"facts.gender"}
    index[c.MODEL_NUMBER] = {"facts.style_number"}
    index[c.PART_NUMBER] = {"facts.style_number"}
    if template is not None:
        for key, spec in template.specs.items():
            if spec.marketplace_field:
                path = f"facts.{key}" if key in FACT_SPEC_KEYS else f"attributes.{key}"
                index.setdefault(spec.marketplace_field, set()).add(path)
    return {name: tuple(sorted(paths)) for name, paths in sorted(index.items())}


SELLER_ATTRIBUTE_ROOT: Final = "attributes."


def issue_index(listing: AdapterListing) -> Mapping[str, tuple[str, ...]]:
    """`reverse_index` of the pinned template, plus each Amazon attribute only the listing's
    current template maps, fed by its seller attribute paths (18 Nov: a version pinned before
    `style` was mapped still lands an issue on `style` on `attributes.style`)."""
    pinned = listing.template.template if listing.template is not None else None
    index = dict(reverse_index(pinned))
    if listing.current_template is not None:
        for name, paths in reverse_index(listing.current_template).items():
            seller = tuple(p for p in paths if p.startswith(SELLER_ATTRIBUTE_ROOT))
            if name not in index and seller:
                index[name] = seller
    return index


def seller_paths(names: Sequence[str], index: Mapping[str, tuple[str, ...]]) -> list[str]:
    """The seller attribute paths (`attributes.<key>`) that feed the named Amazon attributes,
    sorted: where an issue on an attribute the item did not send belongs."""
    return sorted(
        {p for n in names for p in index.get(n, ()) if p.startswith(SELLER_ATTRIBUTE_ROOT)}
    )


# ---- families and checks ----


def _axes(listing: AdapterListing) -> frozenset[str] | None:
    if listing.variation_theme is None:
        return None
    return c.NEUTRAL_THEME_AXES.get(listing.variation_theme)


def _family_errors(listing: AdapterListing, template: CategoryTemplate | None) -> list[ErrorItem]:
    units = listing.units()
    children = [u for u in units if u.item_role == "child"]
    is_family = listing.is_family
    if not is_family and listing.variation_theme is None:
        return []
    if not is_family:
        return [error("variants", ErrorCode.VARIATION_INVALID, "A variation theme needs a parent.")]
    axes = _axes(listing)
    if axes is None:
        return [
            error(
                "variants",
                ErrorCode.VARIATION_INVALID,
                "The variation theme is not one of size, color or size_color.",
                value=listing.variation_theme,
            )
        ]
    if template is not None and axes not in {frozenset(t) for t in template.variation_themes}:
        return [
            error(
                "variants",
                ErrorCode.VARIATION_INVALID,
                "The category mapping does not allow this variation theme on Amazon.",
                value=listing.variation_theme,
            )
        ]
    if not children:
        return [error("variants", ErrorCode.VARIATION_INVALID, "The family has no children.")]
    bad = [u.seller_sku for u in children if set(u.variant_attributes) != axes]
    if bad:
        return [
            error(
                "variants",
                ErrorCode.VARIATION_INVALID,
                "Every child must carry exactly the theme's variation attributes.",
                value=", ".join(bad),
            )
        ]
    return []


def _awaits_definition(
    listing: AdapterListing, template: AdapterTemplate, *, dry_run: bool
) -> bool:
    """Feedback 17 Nov, W3C-20: the three-state definition guard (`category_support.
    awaits_definition`) on the registry's send state of the template's product type. A `cleared`
    type (bottomwear today) with no stored LISTING definition of its own (the names in its
    mapping are believed only) is not sent; a `guarded` one (none shipped; an unregistered type)
    is not sent even with one, except as a dry run."""
    stored = listing.product_type_schema
    own = stored is not None and stored.product_type == template.product_type
    return awaits_definition(c.send_of(template.product_type), own, dry_run=dry_run)


def listing_errors(
    listing: AdapterListing, *, definition_guard: bool, dry_run: bool = False
) -> list[ErrorItem]:
    """The errors that belong to no single item: the category, its stored definition, the theme."""
    template = listing.template if is_mapped(listing.template) else None
    errors: list[ErrorItem] = []
    if template is None:
        errors.append(
            error(
                "listing",
                ErrorCode.CATEGORY_NOT_MAPPED,
                f"Category {listing.listing.category} has no Amazon mapping yet.",
            )
        )
    elif definition_guard and _awaits_definition(listing, template, dry_run=dry_run):
        errors.append(error("listing", ErrorCode.CATEGORY_NOT_MAPPED, c.PTD_REQUIRED_MESSAGE))
    return errors + _family_errors(listing, None if template is None else template.template)


def _sku_errors(unit: AdapterItem) -> list[ErrorItem]:
    if unit.seller_sku.strip() not in UNSAFE_SKUS:
        return []
    return [
        error(
            sku_path(unit),
            ErrorCode.VALUE_NOT_ALLOWED,
            "A seller SKU may not be '.' or '..'.",
            value=unit.seller_sku,
        )
    ]


def _missing_errors(
    listing: AdapterListing, unit: AdapterItem, mapped: CategoryTemplate, seen: set[str]
) -> list[ErrorItem]:
    """The required attributes `unit` has no value for, each path once over all (`seen`)."""
    errors: list[ErrorItem] = []
    values = unit_attributes(listing, unit)
    axes = _axes(listing) or frozenset()
    for key in required_keys(mapped):
        if unit.item_role == "parent" and key in axes:
            continue
        path = f"attributes.{key}"
        if path in seen or not _is_blank(values.get(key)):
            continue
        seen.add(path)
        errors.append(
            error(
                path,
                ErrorCode.MISSING_ATTRIBUTE,
                f"{key} is required by the Amazon category mapping.",
            )
        )
    return errors


def item_errors(listing: AdapterListing, item: MappedItem) -> list[ErrorItem]:
    """The blocking errors of this one item, as a create of it alone would have them. `build` keeps
    one error for each path over all items, so it cannot say whose an error is."""
    template = listing.template if is_mapped(listing.template) else None
    if template is None:
        return []
    seen: set[str] = set()
    found = _sku_errors(item.unit) + _missing_errors(listing, item.unit, template.template, seen)
    found += item.errors
    seen |= {e.field for e in found if e.error_code is ErrorCode.MISSING_ATTRIBUTE}
    found += _schema_errors(listing, [item], template, seen)
    return [e for e in found if e.severity is Severity.ERROR]


def build(
    listing: AdapterListing,
    *,
    marketplace_id: str = DEFAULT_MARKETPLACE_ID,
    schema: bool = True,
    preview: bool = False,
    require_identifier: bool = True,
    definition_guard: bool | None = None,
    dry_run: bool = False,
) -> tuple[list[MappedItem], list[ErrorItem]]:
    """Every item's mapping and every blocking error (`check`), in item order. `schema=False`
    leaves out the stored-definition check: the update path (PATCH) is never blocked by it.
    `preview=True` (only from `preview()`) lets the opaque `image:<id>` tags through.
    `require_identifier=False` (the update path, CP-D14, and the preview of a live listing, whose
    next send is an update) does not refuse an item with no barcode and no exemption.
    `definition_guard` (default: `schema`) applies the three-state definition guard
    (`_awaits_definition`): a `PTD_REQUIRED_PRODUCT_TYPES` type with no stored definition of its
    own is refused; the update path turns it on, as publish loads the definition for every send.
    `dry_run=True` (only from `preview_remote`, Amazon's VALIDATION_PREVIEW) lets a `guarded`
    type through when its own definition is stored (W3C-20)."""
    template = listing.template if is_mapped(listing.template) else None
    mapped = template.template if template is not None else None
    errors = listing_errors(
        listing,
        definition_guard=schema if definition_guard is None else definition_guard,
        dry_run=dry_run,
    )
    items = [
        item_payload(
            listing,
            unit,
            template,
            marketplace_id=marketplace_id,
            preview=preview,
            require_identifier=require_identifier,
        )
        for unit in listing.units()
    ]
    for unit in listing.units():
        errors += _sku_errors(unit)
    seen: set[str] = set()
    if mapped is not None:
        for unit in listing.units():
            errors += _missing_errors(listing, unit, mapped, seen)
    seen_values: set[tuple[str, str | None]] = set()
    for item in items:
        for problem in item.errors:
            marker = (problem.field, problem.value_submitted)
            if marker not in seen_values:
                seen_values.add(marker)
                errors.append(problem)
    # SI8: a style fact the adapter already reported missing is not reported again by the schema
    style_paths = {f"facts.{k}" for k in STYLE_FACT_KEYS}
    seen |= {
        e.field
        for e in errors
        if e.error_code is ErrorCode.MISSING_ATTRIBUTE and e.field in style_paths
    }
    if schema:
        errors += _schema_errors(listing, items, template, seen)
    return items, errors


def _own_definition(listing: AdapterListing, role: str) -> ProductTypeSchema | None:
    """The stored definition an item of `role` is checked against (SI2: a parent has its own)."""
    return listing.parent_type_schema if role == "parent" else listing.product_type_schema


def _foreign_definition(
    listing: AdapterListing, template: AdapterTemplate
) -> ProductTypeSchema | None:
    """A stored definition of another product type than the template's (the check is skipped)."""
    for stored in (listing.product_type_schema, listing.parent_type_schema):
        if stored is not None and stored.product_type != template.product_type:
            return stored
    return None


def keyword_space(listing: AdapterListing) -> tuple[int, int] | None:
    """(bytes used, most bytes allowed) of the one backend keyword value Amazon is sent: the
    search and hidden terms together, counted and limited exactly as `check` refuses it (the
    same value, count and stored definition, `schema_check`). `used` may be over the limit. None
    when no stored definition limits it, so nothing would refuse it either."""
    template = listing.template if is_mapped(listing.template) else None
    if template is None or _foreign_definition(listing, template) is not None:
        return None
    limits = [
        limit
        for role in {unit.item_role for unit in listing.units()}
        if (
            limit := schema_check.value_max_bytes(
                _own_definition(listing, role), c.KEYWORD_ATTRIBUTE
            )
        )
        is not None
    ]
    return (schema_check.utf8_bytes(_keywords(listing.listing)), min(limits)) if limits else None


def _schema_errors(
    listing: AdapterListing,
    items: Sequence[MappedItem],
    template: AdapterTemplate | None,
    reported: set[str],
) -> list[ErrorItem]:
    """DW2: each item against the stored definition; schema errors have their own dedupe. SI2:
    a parent is checked against `parent_type_schema` (PRODUCT_ONLY), every other item against
    `product_type_schema` (LISTING); each is skipped when None (AC10)."""
    if template is None or not template.product_type:
        return []
    found: list[ErrorItem] = []
    foreign = _foreign_definition(listing, template)
    if foreign is not None:
        return [
            error(
                "listing",
                ErrorCode.SCHEMA_INVALID,
                f"The stored Amazon schema is for {foreign.product_type}, not "
                f"{template.product_type}; the listing was not checked against it.",
                severity=Severity.WARNING,
            )
        ]
    index = reverse_index(template.template)
    markers: set[tuple[str, str, str | None, str]] = set()
    for item in items:
        schema = _own_definition(listing, item.unit.item_role)
        if schema is None:
            continue
        attributes = item.payload.get("attributes") or {}
        own = item_index(index, item)
        for problem in schema_check.check_item(attributes, schema, own, reported=reported):
            marker = (problem.field, problem.error_code.value, problem.raw_code, problem.message)
            if marker not in markers:
                markers.add(marker)
                found.append(problem)
    return found


def check(listing: AdapterListing) -> list[ErrorItem]:
    return build(listing)[1]


def family_payloads(
    listing: AdapterListing, *, marketplace_id: str = DEFAULT_MARKETPLACE_ID
) -> list[MappedItem]:
    """The parent first, then each child (a standalone listing is its one item)."""
    return build(listing, marketplace_id=marketplace_id)[0]


def report_for(errors: Sequence[ErrorItem], listing: AdapterListing) -> ErrorReport:
    blocking = [e for e in errors if e.severity is Severity.ERROR]
    return ErrorReport(
        status="failed" if blocking else "passed",
        error_code=blocking[0].error_code if blocking else None,
        errors=list(errors),
        listing_id=listing.listing_id,
    )


def preview(
    listing: AdapterListing, *, marketplace_id: str = DEFAULT_MARKETPLACE_ID
) -> AdapterPreview:
    items, errors = build(
        listing, marketplace_id=marketplace_id, preview=True, require_identifier=not listing.live
    )
    template = listing.template
    product_type = template.product_type if template is not None and is_mapped(template) else None
    return AdapterPreview(
        product_type=product_type,
        items=tuple(
            PreviewItem(
                product_id=i.unit.product_id,
                seller_sku=i.unit.seller_sku,
                item_role=i.unit.item_role,
                payload=i.payload,
            )
            for i in items
        ),
        report=report_for(errors, listing),
    )


# ---- S26 (DATABASE.md:757, :842): the product page of a live item, built here, never user input
# Amazon.in's detail page for an ASIN (believed: the public URL shape, not an SP-API answer; DW1).
DETAIL_PAGE_BASE: Final = "https://www.amazon.in/dp/"
MAX_LIVE_URL_CHARS: Final = 2048


def live_url(external_id: str | None) -> str | None:
    """The detail page URL for `external_id` (the ASIN), percent-quoted; None when it is blank
    or the URL would pass the 2048-character `live_url` limit."""
    from urllib.parse import quote

    if not isinstance(external_id, str) or not external_id.strip():
        return None
    url = DETAIL_PAGE_BASE + quote(external_id.strip(), safe="")
    return url if len(url) <= MAX_LIVE_URL_CHARS else None


# ---- v2-5 W2-B: the variation role of a read listing (Bring into Kuinn refuses a family) ----


def variation_role(attributes: Mapping[str, Any]) -> Literal["standalone", "parent", "child"]:
    """A read listing's place in a variation family, from its raw attributes: `child` when it
    names a parent SKU or its `parentage_level` says `child` (the adapter reads it by this rule
    too), or when it has the relation field and its level is not `parent` (a parent may carry the
    field, with no SKU), `parent` when its `parentage_level` says `parent` or it carries a
    `variation_theme` (only a family carries one: a theme with no level reads as a parent, so it
    fails closed), else `standalone`."""
    levels = attributes.get(c.PARENTAGE_ATTRIBUTE)
    seen = {
        str(one.get("value", "")).strip().casefold()
        for one in (levels if isinstance(levels, list) else [])
        if isinstance(one, dict)
    }
    if "child" in seen:
        return "child"
    if c.RELATIONSHIP_ATTRIBUTE in attributes:
        relation = attributes[c.RELATIONSHIP_ATTRIBUTE]
        no_sku = isinstance(relation, list) and all(
            isinstance(one, dict) and not one.get("parent_sku") for one in relation
        )
        if not (no_sku and "parent" in seen):
            return "child"
    if "parent" in seen or c.THEME_ATTRIBUTE in attributes:
        return "parent"
    return "standalone"
    seen = {str(one.get("value", "")).strip().casefold() for one in levels if isinstance(one, dict)}
    if "child" in seen:
        return "child"
    if "parent" in seen:
        return "parent"
    return "standalone"
