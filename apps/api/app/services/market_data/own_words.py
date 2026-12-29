"""Does the seller's own text or product say a word (V2 week 2 T24, T30)? Pure.

- `text_says(text, fact, value)`: the listing text says this value of the seller's fact, in any
  spelling the word lists know (`half sleeves` for `Short Sleeve`). A word that means something
  else alone needs its noun near it (`Fit: Slim`), a number of GSM its unit, and a mix all of its
  fabrics. `not cotton` does not say cotton.
- `true_of(own, meanings, words)`: a word of a title is true for the seller's product, by what the
  seller told: the list it belongs to decides (a colour is compared with the colour alone, never
  with the lining's), and a word of no list must stand in what describes the product. A fact that
  differs between sizes or colours makes a word true only when it is true of each.
- `meanings_of(fact, value)`: the values of the word lists that the seller's words mean.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from types import MappingProxyType
from typing import Final

from app.services.market_data.own_product import OwnProduct
from app.services.market_data.product_words import (
    FABRIC,
    GENDER,
    KIND,
    LOOSE,
    NEGATIONS,
    Meaning,
    phrases,
    places,
    single,
    spellings,
    tokens,
)
from app.services.market_data.similar import plain_fabric
from app.services.photo_facts import canonical, fold

__all__ = ["FACT_LISTS", "meanings_of", "text_says", "true_of"]

FACT_LISTS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "fit": "fit",
        "fabric": FABRIC,
        "sleeve": "sleeve_length",
        "pattern": "pattern",
        "neck": "neckline",
        "color": "color",
    }
)
_LIST_FACTS: Final = {key: fact for fact, key in FACT_LISTS.items()}
NOUNS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "fit": frozenset({"fit", "fits", "fitted", "fitting"}),
        "sleeve": frozenset({"sleeve", "sleeves", "sleeved"}),
        "neck": frozenset({"neck", "neckline", "collar"}),
    }
)
NEAR: Final = 2  # the words between a loose word and its noun, at most one
ORGANIC_COTTON: Final = "organic cotton"
_NUMBER: Final = re.compile(r"\d+")
_PARTS: Final = re.compile(r"[,;/|&]|\band\b")
_FREE: Final = NEGATIONS | {"free"}


def _near(words: Sequence[str], at: int, size: int, nouns: frozenset[str]) -> bool:
    around = [*words[max(0, at - NEAR) : at], *words[at + size : at + size + NEAR]]
    return any(word in nouns for word in around)


def _weight(text: str, value: str) -> bool:
    number = _NUMBER.search(value)
    if number is None:
        return False
    n = number.group(0)
    unit = r"(?:gsm|g ?/ ?m2|g/sqm)"
    return bool(re.search(rf"(?<![\d.]){n} ?{unit}\b|\bgsm ?:? ?{n}(?![\d.])", fold(text)))


def text_says(text: str, fact: str, value: str) -> bool:
    words, said = tokens(text), tokens(value)
    if fact == "gsm":
        return bool(places(words, said)) or _weight(text, value)
    if fact == "fabric":
        named = [said[a:b] for a, b, means in phrases(said) if any(k == FABRIC for k, _ in means)]
        return all(places(words, name) for name in named or [said])
    wanted = {tuple(said)}
    meant = canonical(FACT_LISTS[fact], value)
    if meant is not None:
        wanted |= spellings(FACT_LISTS[fact], meant)
    nouns = NOUNS.get(fact)
    return any(
        nouns is None or len(want) > 1 or want[0] not in LOOSE or _near(words, at, 1, nouns)
        for want in wanted
        if want
        for at in places(words, want)
    )


def meanings_of(fact: str, value: str) -> frozenset[str]:
    if fact == "fabric":
        fabric = plain_fabric(value)
        return frozenset() if fabric is None else frozenset({fabric})
    parts = [value, *_PARTS.split(value)]
    return frozenset(m for part in parts if (m := canonical(FACT_LISTS[fact], part)) is not None)


def _means(own: OwnProduct, meaning: Meaning) -> bool:
    key, value = meaning
    if key == GENDER:
        return own.gender == value
    if key == KIND:
        return any(meaning in means for kind in own.kind for _, _, means in phrases(tokens(kind)))
    if key not in _LIST_FACTS:
        parts = _PARTS.split(own.describing.get(key, ""))
        return any(canonical(key, part) == value for part in parts)
    fact = own.facts[_LIST_FACTS[key]]
    if fact.state not in ("told", "varies"):
        return False
    said = [meanings_of(_LIST_FACTS[key], v) for v in fact.values]
    if key == FABRIC and value == "cotton":
        return all(s & {value, ORGANIC_COTTON} for s in said)
    return all(value in s for s in said)


def _stands_in(own: OwnProduct, words: Sequence[str]) -> bool:
    texts = [*own.kind, *own.describing.values()]
    wanted = [single(word) for word in words]
    return any(
        places([single(word) for word in said], wanted) and not _FREE & set(said)
        for said in (tokens(text) for text in texts)
    )


def true_of(own: OwnProduct, meanings: Sequence[Meaning], words: Sequence[str]) -> bool:
    if meanings:
        return any(_means(own, meaning) for meaning in meanings)
    return _stands_in(own, words)
