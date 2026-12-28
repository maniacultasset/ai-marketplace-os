"""What was sent to Amazon, and how it reads back (v2 week 2 T60).

Pure: no HTTP, socket or database.

`sent_record(item, operation, per_sku)` is kept in the submission's private `payload.json`
(`submission_store.snapshot_bytes(sent=...)`): per seller SKU the product type and the exact
attributes the request carries, read from the same mapping and the same PATCH rule as the adapter
(`mapping.build`, `mapping.patch_choice`). A photo is recorded by its slot name only: its link is
Kuinn's own and Amazon answers with another one. `paths` names the Kuinn fields behind each
attribute, so a field Amazon refused can be taken out again. The record holds no link, attempt number or key,
so an unchanged send records the same bytes.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from app.adapters.amazon.mapping import (
    IMAGE_NAMES,
    build,
    is_mapped,
    issue_index,
    item_index,
    patch_choice,
)
from app.adapters.base import AdapterListing, fields_by_sku

RECORD_VERSION: Final = 1


def sent_record(
    item: AdapterListing, *, operation: str, fields: Mapping[str, Sequence[str]] | None
) -> dict[str, Any] | None:
    """`{version, items: {sku: {product_type, attributes, images, paths}}}` of one send, or None when the
    category has no Amazon mapping (nothing is sent). `fields` are the paths of a PATCH, by SKU; a
    `create` puts every attribute. `item` must carry its photo links: without them no photo
    attribute is built, so its slot would be missing here."""
    if not is_mapped(item.template):
        return None
    create = operation == "create"
    mapped, errors = build(item, schema=False, require_identifier=False)
    per_sku = None if create else fields_by_sku(item, fields or {})
    index = issue_index(item)
    items: dict[str, Any] = {}
    for one in mapped:
        sku = one.unit.seller_sku
        attributes: Mapping[str, Any] = one.payload["attributes"]
        own = item_index(index, one)
        if per_sku is None:
            names = sorted(attributes)
        elif sku in per_sku:
            names = patch_choice(item, one, index, errors, per_sku[sku]).names
        else:
            continue
        if not names:
            continue
        items[sku] = {
            "product_type": one.payload["productType"],
            "attributes": {n: attributes[n] for n in names if n not in IMAGE_NAMES},
            "images": [n for n in names if n in IMAGE_NAMES],
            "paths": {n: sorted(own[n]) for n in names if own.get(n)},
        }
    return {"version": RECORD_VERSION, "items": items}
