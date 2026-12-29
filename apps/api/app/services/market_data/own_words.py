"""Does the seller's own text or product say a word (V2 week 2 T24, T30)? Pure.

- `text_says(text, fact, value)`: the listing text says this value of the seller's fact, in any
  spelling the word lists know (`half sleeves` for `Short Sleeve`). A word that means something
  else alone needs its noun near it (`Fit: Slim`), a number of GSM its unit, and a mix all of its
  fabrics. A fabric the lists do not know is looked for without its shares and without `pure`. Of a
  list (`Black, White`) each part is looked for on its own, unless the whole is one name (`Tie and
  Dye`). A garment can say the neck (`Polo T-Shirt`), but a brand does not (`Polo Assn`). A fit the
  lists do not know needs no noun (`Boxy tee`), and `printed` is `print`. `not cotton` does not say
  cotton.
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
from app.services.market_data.similar import NOT_THE_FABRIC, plain_fabric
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
ALSO: Final[Mapping[tuple[str, str], frozenset[tuple[str, ...]]]] = MappingProxyType(
    {  # other ways a text says a value, which mean nothing in a list of their own
        ("neck", "polo collar"): frozenset(
            ("polo", kind) for kind in ("t", "tshirt", "tshirts", "tee", "tees", "shirt", "shirts")
        ),
        ("neck", "collared neck"): frozenset({("with", "collar"), ("with", "a", "collar")}),
    }
)
NEAR: Final = 2  # the words between a loose word and its noun, at most one
ORGANIC_COTTON: Final = "organic cotton"
_NUMBER: Final = re.compile(r"\d+")
_PARTS: Final = re.compile(r"[,;/|&]|\band\b")
_SHARE: Final = re.compile(r"\d+(?:\.\d+)?\s*%")
_FREE: Final = NEGATIONS | {"free"}


def _near(words: Sequence[str], at: int, reach: int, nouns: frozenset[str]) -> bool:
    around = [*words[max(0, at - reach) : at], *words[at + 1 : at + 1 + reach]]
    return any(word in nouns for word in around)


def _weight(text: str, value: str) -> bool:
    number = _NUMBER.search(value)
    if number is None:
        return False
    n = number.group(0)
    unit = r"(?:gsm|g ?/ ?m2|g/sqm)"
    return bool(re.search(rf"(?<![\d.]){n} ?{unit}\b|\bgsm ?:? ?{n}(?![\d.])", fold(text)))


def _listed(value: str) -> list[str]:
    return [part for part in _PARTS.split(fold(value)) if tokens(part)]


def _fabrics(value: str) -> list[list[str]]:
    """The words of each fabric in `value`: the ones the lists know, else each part of it."""
    said = tokens(value)
    named = [said[a:b] for a, b, means in phrases(said) if any(k == FABRIC for k, _ in means)]
    if named:
        return named
    parts = [
        [word for word in tokens(part) if word not in NOT_THE_FABRIC]
        for part in _listed(_SHARE.sub(",", value))
    ]
    return [part for part in parts if part] or [said]


def _plain(words: Sequence[str]) -> list[str]:
    return ["print" if word == "printed" else single(word) for word in words]


def _unlisted(words: Sequence[str], fact: str, value: str) -> bool:
    """The text says a value the lists do not know, one or many, and a fit without its noun."""
    wanted = tokens(value)
    if fact == "fit":
        wanted = [word for word in wanted if word not in NOUNS["fit"]]
    if not wanted or (len(wanted) == 1 and wanted[0] in LOOSE):
        return False
    return bool(places(_plain(words), _plain(wanted)))


def _says(words: Sequence[str], fact: str, value: str, reach: int = NEAR) -> bool:
    """The text says `value` as one thing, in any spelling the lists know."""
    wanted = {tuple(tokens(value))}
    meant = canonical(FACT_LISTS[fact], value)
    if meant is None and _unlisted(words, fact, value):
        return True
    if meant is not None:
        wanted |= spellings(FACT_LISTS[fact], meant) | ALSO.get((fact, meant), frozenset())
    nouns = NOUNS.get(fact)
    return any(
        nouns is None or len(want) > 1 or want[0] not in LOOSE or _near(words, at, reach, nouns)
        for want in wanted
        if want
        for at in places(words, want)
    )


def text_says(text: str, fact: str, value: str) -> bool:
    words = tokens(text)
    if fact == "gsm":
        return bool(places(words, tokens(value))) or _weight(text, value)
    if fact == "fabric":
        return all(places(words, name) for name in _fabrics(value))
    if _says(words, fact, value):
        return True
    parts = _listed(value)
    if len(parts) < 2 or canonical(FACT_LISTS[fact], value) is not None:
        return False
    # one noun can stand for the whole list: `slim and regular fit`
    return all(_says(words, fact, part, NEAR + len(parts) - 1) for part in parts)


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
