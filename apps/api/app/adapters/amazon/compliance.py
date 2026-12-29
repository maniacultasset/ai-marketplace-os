"""The HSN code and the contacts of the packer and the manufacturer on an Amazon item.

Pure: no HTTP, socket or database. No Amazon page we read shows these attributes' shapes, so each
goes only where the item's own stored Product Type Definition declares it, and the definition is
asked for the shape (`schema_check.members`) and for the verdict on the value (`schema_check.fits`).
With no stored definition nothing here is sent. A value the definition does not take is left out,
unless the attribute is required: then it goes, so the seller reads what is wrong with it and not
that it is missing.

- `contact(schema, attribute, text, marketplace_id)`: a party as one text, `[{value, ...}]`.
- `hsn_code(schema, code, marketplace_id)`: `[{entity, value}]` of `external_product_information`,
  with the definition's own value for the HSN entity; none listed: nothing is sent.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from app.adapters.amazon import constants as c
from app.adapters.amazon import schema_check
from app.adapters.base import ProductTypeSchema

Entries = list[dict[str, Any]]
_HSN_NAMES: Final = frozenset({"hsn code", "hsn"})


def _taken(schema: ProductTypeSchema | None, attribute: str, entry: dict[str, Any]) -> Entries:
    entries = [entry]
    if schema_check.fits(schema, attribute, entries) or schema_check.requires(schema, attribute):
        return entries
    return []


def _shared(parts: Mapping[str, Any], marketplace_id: str) -> dict[str, Any]:
    """The members every entry carries, of those the definition has."""
    known = {"language_tag": c.LANGUAGE_TAG, "marketplace_id": marketplace_id}
    return {name: value for name, value in known.items() if name in parts}


def contact(
    schema: ProductTypeSchema | None, attribute: str, text: str, marketplace_id: str
) -> Entries:
    """The entries of a contact attribute, or [] when it cannot be sent (module docstring)."""
    parts = schema_check.members(schema, attribute)
    if not text or "value" not in parts:
        return []
    return _taken(schema, attribute, {"value": text, **_shared(parts, marketplace_id)})


def _hsn_entity(member: Any) -> str | None:
    """The definition's own value for the HSN entity, by the value or its display name; None when
    it lists none (free text included: the spelling Amazon wants is then not known)."""
    if not isinstance(member, Mapping):
        return None
    options = member.get("anyOf")
    for one in (member, *(options if isinstance(options, list) else ())):
        values = one.get("enum") if isinstance(one, Mapping) else None
        if not isinstance(values, list):
            continue
        names = one.get("enumNames")
        named = names if isinstance(names, list) and len(names) == len(values) else values
        for value, name in zip(values, named, strict=True):
            if {_fold(value), _fold(name)} & _HSN_NAMES:
                return str(value)
    return None


def _fold(value: object) -> str:
    return " ".join(str(value).replace("_", " ").split()).casefold()


def hsn_code(schema: ProductTypeSchema | None, code: str, marketplace_id: str) -> Entries:
    """The entries of `external_product_information`, or [] when it cannot be sent."""
    parts = schema_check.members(schema, c.EXTERNAL_PRODUCT_INFORMATION)
    entity = _hsn_entity(parts.get("entity"))
    if not code or entity is None or "value" not in parts:
        return []
    entry = {"entity": entity, "value": code, **_shared(parts, marketplace_id)}
    return _taken(schema, c.EXTERNAL_PRODUCT_INFORMATION, entry)
