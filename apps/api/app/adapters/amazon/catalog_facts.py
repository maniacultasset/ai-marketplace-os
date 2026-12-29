"""What one catalog item of the search says about its product (V2 week 2 T20): a short fixed list
of facts from its `attributes` and how many pictures it has, under the neutral names of
`app.adapters.market.FACT_NAMES`. Pure and total, as `amazon/market.py`.

`catalog_facts(item, marketplace_id=)` gives (name, value) pairs, each name at most once and in
the order of `FACT_NAMES`. A fact the item does not say is left out: it is not known.

- `fit`, `fabric`, `sleeve`, `pattern`, `neck`, `color`: Amazon's own value, from the first
  attribute in `TEXT_FACTS` that has one. Several values are all kept (`Cotton, Polyester`).
  A value of more than `VALUE_MAX` characters or `WORDS_MAX` words is another seller's sentence:
  it is left out, never cut and kept. So is a placeholder (`N/A`).
- `gender`: one word from `target_gender`, `department` and `age_range_description` together: `men`,
  `women`, `boys`, `girls`, `baby`, `kids` (a child of any gender) or `unisex`; `male` or `female`
  when the age is not said. `Girls` alone says no age: sellers write it on women's wear too. Two
  that contradict (`male` and `Women`) give none.
- `gsm`: the one number that the item's texts call GSM (`180 GSM`). Only the number is taken. Two
  different ones, or a range, give none.
- `image_count`: the different pictures. Amazon lists a picture once for each size it has, and the
  swatch (the small colour picture) is not one. No readable picture is not known, never 0. No link
  is kept: another seller's picture is never shown.

Only this marketplace's entries are read, and only the ones in English or with no language.

The attribute names are the ones this repository already sends or shows (`amazon/fields.py`). Which
of them amazon.in fills for other sellers' products is not known until the fill count ran on a real
account (`docs/runbooks/AMAZON-FILL-COUNT.md`). No name for the garment's length is known here, so
there is no such fact yet.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Any, Final

from app.adapters.amazon import constants as c
from app.adapters.market import FACT_NAMES, TEXT_MAX, clean_market_text

__all__ = ["TEXT_FACTS", "catalog_facts"]

TEXT_FACTS: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "fit": ("fit_type",),
        "fabric": ("fabric_type", "material"),
        "sleeve": ("sleeve_length_description", "sleeve_type"),
        "pattern": ("pattern",),
        "neck": ("neck_style",),
        "color": ("color",),
    }
)
GSM_TEXTS: Final = (
    "fabric_type",
    "material",
    "special_feature",
    "item_name",
    "bullet_point",
    "product_description",
)
SWATCH: Final = "SWCH"
VALUE_MAX: Final = 50
WORDS_MAX: Final = 5
ENTRIES_MAX: Final = 30  # of one attribute
LONG_TEXT_MAX: Final = 5_000  # the characters of one text the GSM is looked for in
NOTHING: Final = frozenset(
    {"n/a", "na", "none", "nil", "null", "not applicable", "not available", "unknown", "other"}
)
_LETTER_WORD: Final = re.compile(r"[^\W\d_]+")
_WORD: Final = re.compile(r"[a-z]+")
# `180-200 GSM` is a range: `low` is set and no single number is known
_GSM: Final = re.compile(
    r"(?<!\d)(?<!\d[.,])(?:(?P<low>\d{2,3})\s*(?:-|\u2013|\u2014|/|&|to|or|and)\s*)?"
    r"(?P<gsm>\d{2,3})\s*gsm\b",
    re.IGNORECASE,
)
GSM_LEAST: Final = 40  # `+/- 10 GSM` is no weight of a fabric

MALE: Final = "male"
FEMALE: Final = "female"
UNISEX: Final = "unisex"
_GENDERS: Final[Mapping[str, str]] = MappingProxyType(
    {
        **dict.fromkeys(("male", "man", "men", "mens", "boy", "boys"), MALE),
        **dict.fromkeys(("female", "woman", "women", "womens", "girl", "girls"), FEMALE),
        "unisex": UNISEX,
    }
)
ADULT: Final = "adult"
CHILD: Final = "child"
BABY: Final = "baby"
_AGES: Final[Mapping[str, str]] = MappingProxyType(
    {
        **dict.fromkeys(("adult", "adults", "man", "men", "mens", "woman", "women"), ADULT),
        "womens": ADULT,
        **dict.fromkeys(("kid", "kids", "child", "children", "toddler", "youth"), CHILD),
        **dict.fromkeys(("baby", "babies", "infant", "newborn"), BABY),
    }
)
_PEOPLE: Final[Mapping[tuple[str, str | None], str]] = MappingProxyType(
    {
        (MALE, ADULT): "men",
        (MALE, CHILD): "boys",
        (MALE, None): MALE,
        (FEMALE, ADULT): "women",
        (FEMALE, CHILD): "girls",
        (FEMALE, None): FEMALE,
        (UNISEX, ADULT): UNISEX,
        (UNISEX, CHILD): "kids",
        (UNISEX, None): UNISEX,
    }
)


def _values(attributes: Mapping[str, Any], name: str, marketplace_id: str) -> Iterable[str]:
    """The texts of one attribute for this marketplace, in English or with no language."""
    rows = attributes.get(name)
    for row in rows[:ENTRIES_MAX] if isinstance(rows, list) else ():
        if not isinstance(row, Mapping) or not isinstance(row.get("value"), str):
            continue
        language = row.get("language_tag")
        english = language is None or (isinstance(language, str) and language[:2].lower() == "en")
        if english and row.get("marketplace_id", marketplace_id) == marketplace_id:
            yield row["value"]


def _text(attributes: Mapping[str, Any], name: str, marketplace_id: str) -> str | None:
    """The attribute's short plain value, or None (module docstring)."""
    found: dict[str, str] = {}
    for value in _values(attributes, name, marketplace_id):
        text = clean_market_text(value, TEXT_MAX)
        if text is not None and _LETTER_WORD.search(text) and text.lower() not in NOTHING:
            found.setdefault(text.lower(), text)
    said = ", ".join(found.values())
    fits = len(said) <= VALUE_MAX and len(_LETTER_WORD.findall(said)) <= WORDS_MAX
    return said if said and fits else None


def _gender(attributes: Mapping[str, Any], marketplace_id: str) -> str | None:
    words = {
        word
        for name in c.AUDIENCE_ATTRIBUTES
        for word in _WORD.findall((_text(attributes, name, marketplace_id) or "").lower())
    }
    genders = {_GENDERS[w] for w in words if w in _GENDERS}
    ages = {_AGES[w] for w in words if w in _AGES}
    age = next(iter(ages)) if len(ages) == 1 else None
    if len(genders) > 1:
        return None
    if age == BABY:
        return BABY
    gender = next(iter(genders), None)
    return None if gender is None else _PEOPLE[gender, age]


def _gsm(attributes: Mapping[str, Any], marketplace_id: str) -> str | None:
    found: set[str | None] = set()
    for name in GSM_TEXTS:
        for value in _values(attributes, name, marketplace_id):
            for match in _GSM.finditer(value[:LONG_TEXT_MAX]):
                said = match["gsm"].lstrip("0") or "0"
                if match["low"] is not None:
                    found.add(None)
                elif int(said) >= GSM_LEAST:
                    found.add(said)
    return next(iter(found)) if len(found) == 1 else None


def _image_count(images: Any, marketplace_id: str) -> str | None:
    variants: set[str] = set()
    for block in images if isinstance(images, list) else ():
        if not isinstance(block, Mapping) or block.get("marketplaceId") != marketplace_id:
            continue
        rows = block.get("images")
        for row in rows if isinstance(rows, list) else ():
            variant = row.get("variant") if isinstance(row, Mapping) else None
            if isinstance(variant, str) and variant.strip():
                variants.add(variant.strip().upper())
    variants.discard(SWATCH)
    return str(len(variants)) if variants else None


def catalog_facts(item: Mapping[str, Any], *, marketplace_id: str) -> tuple[tuple[str, str], ...]:
    """The facts `item` says of its product (module docstring)."""
    raw = item.get("attributes")
    attributes: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    found: dict[str, str | None] = {
        fact: next(
            (said for n in names if (said := _text(attributes, n, marketplace_id)) is not None),
            None,
        )
        for fact, names in TEXT_FACTS.items()
    }
    found["gender"] = _gender(attributes, marketplace_id)
    found["gsm"] = _gsm(attributes, marketplace_id)
    found["image_count"] = _image_count(item.get("images"), marketplace_id)
    return tuple((name, said) for name in FACT_NAMES if (said := found.get(name)) is not None)
