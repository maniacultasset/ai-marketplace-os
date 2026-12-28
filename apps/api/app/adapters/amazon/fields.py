"""A stored read in the seller's words (V2 week 2, T50). Pure, and total: any stored JSON gives an
answer, nothing raises and nothing is logged.

- `compared_values(content, attributes)`: what two reads are compared on, by the path the digests
  use (`adapters.snapshots.field_digests`), the bullets as one list. The offer and the stock are
  left out, as they are of the digests.
- `field_of(path)`: the Kuinn path, the seller's word and the kind (`text`, `list` or `image`) of
  such a path. An attribute without a word here is `DETAIL`, with its name when that reads.
- `texts_of(path, value)`: the value as text, one entry per value of this marketplace; an image is
  its address. A value with no text gives none: the caller says that it is not known.
- `fact_texts(fact, attributes)`: the values of a fact of `snapshot.FACT_GROUPS`, whatever
  attribute carries them.
- `OWN_PATHS`: the seller's own title and main image, by the names of `snapshot.shown_values`.
- `TWIN_OF`: the attributes that hold a content value too, so one change is told once.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Final

from app.adapters.amazon import constants as c
from app.adapters.amazon.aliases import COLOUR_ATTRIBUTES, SIZE_ATTRIBUTES
from app.adapters.amazon.mapping import DEFAULT_MARKETPLACE_ID
from app.adapters.amazon.snapshot import FACT_GROUPS, NOT_CONTENT

__all__ = [
    "DETAIL",
    "OWN_PATHS",
    "TWIN_OF",
    "compared_values",
    "fact_field",
    "fact_texts",
    "field_of",
    "texts_of",
]

ATTRIBUTE: Final = "attributes."
TEXT, LIST, IMAGE = "text", "list", "image"
DETAIL: Final = "Product detail"
Field = tuple[str, str, str]

_CONTENT: Final[Mapping[str, Field]] = MappingProxyType(
    {
        "title": ("content.title", "Title", TEXT),
        "bullets": ("content.bullets", "Bullet points", LIST),
        "description": ("content.description", "Description", TEXT),
        "backend_terms": ("keywords.search_terms", "Search terms", TEXT),
        "brand": ("facts.brand_name", "Brand", TEXT),
        "product_type": ("product_type", "Product type", TEXT),
        "price": ("facts.selling_price", "Price", TEXT),
    }
)
TWIN_OF: Final[Mapping[str, str]] = MappingProxyType(
    {
        ATTRIBUTE + c.CONTENT_FIELDS["content.title"]: "title",
        ATTRIBUTE + c.CONTENT_FIELDS["content.bullets"]: "bullets",
        ATTRIBUTE + c.CONTENT_FIELDS["content.description"]: "description",
        ATTRIBUTE + c.KEYWORD_ATTRIBUTE: "backend_terms",
        ATTRIBUTE + c.BRAND_ATTRIBUTE: "brand",
    }
)
OWN_PATHS: Final[Mapping[str, str]] = MappingProxyType(
    {"title": "title", "image": ATTRIBUTE + c.MAIN_IMAGE}
)
"""T53: the seller's own value beside each one Amazon shows (`snapshot.shown_values`)."""
_LABELS: Final[Mapping[str, str]] = MappingProxyType(
    {
        **dict.fromkeys(SIZE_ATTRIBUTES, "Size"),
        **dict.fromkeys(COLOUR_ATTRIBUTES, "Colour"),
        "fabric_type": "Fabric",
        "material": "Material",
        "list_price": "MRP",
        "country_of_origin": "Country of origin",
        "manufacturer": "Manufacturer",
        c.MANUFACTURER_CONTACT: "Manufacturer contact",
        c.EXTERNAL_ID_ATTRIBUTE: "Barcode",
        c.EXEMPTION_ATTRIBUTE: "Barcode exemption",
        c.MODEL_NUMBER: "Style number",
        c.PART_NUMBER: "Style number",
        c.TARGET_GENDER: "Gender",
        c.DEPARTMENT: "Department",
        c.AGE_RANGE: "Age group",
        c.PACKAGE_DIMENSIONS: "Package size",
        c.PACKAGE_WEIGHT: "Package weight",
        "item_dimensions": "Product size",
        "item_weight": "Product weight",
        "care_instructions": "Care instructions",
        "closure_type": "Closure",
        "fit_type": "Fit",
        "neck_style": "Neck",
        "pattern": "Pattern",
        "sleeve_length_description": "Sleeve length",
        "sleeve_type": "Sleeve",
        "style": "Style",
        "number_of_items": "Number of items",
        "special_feature": "Special feature",
    }
)
_FACTS: Final[Mapping[str, tuple[str, str]]] = MappingProxyType(
    {
        "main_image": ("Main image", IMAGE),
        "other_images": ("Other images", IMAGE),
        "barcode": ("Barcode", TEXT),
        "fabric": ("Fabric", TEXT),
        "size": ("Size", TEXT),
        "color": ("Colour", TEXT),
    }
)
_READABLE: Final = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", re.ASCII)
_NAME_MAX: Final = 64
# keys of an attribute's entry that say where or in what form it holds, not what it says
_NOT_SAID: Final = frozenset({"marketplace_id", "language_tag", "audience", "type"})
_DEPTH: Final = 6


def compared_values(content: Any, attributes: Any) -> dict[str, Any]:
    """path -> value of one stored read (module docstring)."""
    out: dict[str, Any] = dict(content) if isinstance(content, Mapping) else {}
    if isinstance(attributes, Mapping):
        out |= {f"{ATTRIBUTE}{k}": v for k, v in attributes.items() if k not in NOT_CONTENT}
    return out


def field_of(path: str) -> Field:
    """`(Kuinn path, seller's word, kind)` of a compared path (module docstring)."""
    known = _CONTENT.get(TWIN_OF.get(path, path))
    if known is not None:
        return known
    name = path.removeprefix(ATTRIBUTE)
    if name == c.MAIN_IMAGE:
        return "images[0]", "Main image", IMAGE
    if name in c.OTHER_IMAGES:
        place = c.OTHER_IMAGES.index(name) + 1
        return f"images[{place}]", f"Image {place + 1}", IMAGE
    if name in _LABELS:
        return path, _LABELS[name], TEXT
    if len(name) <= _NAME_MAX and _READABLE.fullmatch(name):
        return path, f"{DETAIL} ({name.replace('_', ' ')})", TEXT
    return path, DETAIL, TEXT


def fact_field(fact: str) -> tuple[str, str]:
    """`(seller's word, kind)` of a fact of `FACT_GROUPS`."""
    return _FACTS.get(fact, (DETAIL, TEXT))


def texts_of(path: str, value: Any) -> list[str]:
    """`value` as text (module docstring)."""
    if path == "product_type" and isinstance(value, str):
        name = c.PRODUCT_TYPE_NAMES.get(value)
        return [f"{name} ({value})" if name else value]
    entries = value if isinstance(value, list) else [value]
    texts = [_said(entry) for entry in entries if _here(entry)]
    return [text for text in texts if text]


def fact_texts(fact: str, attributes: Any) -> list[str]:
    """The values of `fact`, the images in their order (module docstring)."""
    held = attributes if isinstance(attributes, Mapping) else {}
    names = sorted(FACT_GROUPS.get(fact, frozenset()) & held.keys())
    texts = [text for name in names for text in texts_of(ATTRIBUTE + name, held[name])]
    return list(dict.fromkeys(texts))


def _here(entry: Any) -> bool:
    if not isinstance(entry, Mapping):
        return True
    return entry.get("marketplace_id") in (None, DEFAULT_MARKETPLACE_ID)


def _said(value: Any, depth: int = 1) -> str:
    """One value in words, never its JSON: "10 centimeters", "length 10 centimeters"."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, int | float):
        return str(value)
    if depth > _DEPTH:
        return ""
    if isinstance(value, list):
        return ", ".join(text for v in value if (text := _said(v, depth + 1)))
    if not isinstance(value, Mapping):
        return ""
    if isinstance(value.get("media_location"), str):
        return str(value["media_location"]).strip()
    own = [_said(value.get(key), depth + 1) for key in ("value", "unit")]
    rest = [
        f"{key.replace('_', ' ')} {text}"
        for key in sorted(k for k in value if isinstance(k, str))
        if key not in _NOT_SAID
        and key not in ("value", "unit")
        and (text := _said(value[key], depth + 1))
    ]
    return ", ".join(part for part in (" ".join(t for t in own if t), *rest) if part)
