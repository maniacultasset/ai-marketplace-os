"""The words that come back in the titles of similar products (V2 week 2 T24). Pure; worked out when
the page is read.

`recurring_words(items, own)`: at most `WORDS_MAX`, the most used first. Rules:

- a word counts once for each product, and only when products of at least `MIN_BRANDS` different
  brands use it: a word one brand uses five times says nothing. A product with no brand (or
  `Generic`) is no brand of its own: it adds to the count, never to the brands;
- a brand's name is never shown. Every brand of the research and the seller's own is taken out of
  every title, in one word or in two, and so is each part of such a name. Only a brand that is
  itself a plain word of clothing (`Cotton`) goes from its own title alone. A name that no product
  of the research has as its brand cannot be known as one;
- a known phrase counts as one word (`half sleeve`, `navy blue`); a word that says nothing alone
  (`half`, `fit`), a size, a number, a filler or a word after `not` is left out, and so
  is a run of more than `LONGEST` letters: the answer refuses a very long word, and the page
  would not open;
- one and more than one are one word (`tee`, `tees`), shown in the spelling most titles use.

Each word says whether it is true for the seller's product (`own_words.true_of`). False means "not in
your facts": it is not a claim that the word is wrong.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from app.adapters.market import CatalogItemRead
from app.services.market_data.own_product import OwnProduct
from app.services.market_data.own_words import true_of
from app.services.market_data.product_words import (
    GENDER,
    LOOSE,
    NEGATIONS,
    PHRASES,
    Meaning,
    is_product_word,
    phrases,
    single,
    squash,
    tokens,
    without_names,
)
from app.services.market_data.similar import NO_BRAND, brand_key

__all__ = [
    "MIN_BRANDS",
    "WORDS_MAX",
    "TitleWord",
    "real_brand",
    "recurring_words",
    "words_missing",
]

MIN_BRANDS: Final = 2
WORDS_MAX: Final = 20
SHORTEST: Final = 3
LONGEST: Final = 40  # no word of clothing is longer: a script without spaces, or junk
FILLERS: Final = frozenset(
    [
        "and",
        "for",
        "with",
        "the",
        "from",
        "new",
        "your",
        "our",
        "this",
        "that",
        "all",
        "any",
        "set",
        "pack",
        "pcs",
        "piece",
        "pieces",
        "combo",
        "size",
        "sizes",
        "small",
        "medium",
        "large",
        "xxl",
        "xxxl",
        "plus",
        "free",
        "year",
        "years",
        "month",
        "months",
        "yrs",
        "old",
        "gsm",
        "made",
    ]
)


@dataclass(frozen=True, slots=True)
class TitleWord:
    text: str
    key: str  # one form for one and more than one
    products: tuple[str, ...]
    of: int
    in_facts: bool


@dataclass(slots=True)
class _Found:
    meanings: tuple[Meaning, ...]
    products: list[str] = field(default_factory=list)
    brands: set[str] = field(default_factory=set)
    written: Counter[str] = field(default_factory=Counter)


def real_brand(brand: str | None) -> str | None:
    """The key of a brand, None for no brand: the marketplace writes `Generic` for none."""
    key = brand_key(brand)
    return None if key is None or key == NO_BRAND else key


def _words(title: Sequence[str | None]) -> dict[str, tuple[str, tuple[Meaning, ...]]]:
    """Each word of one title by its key: how it is written and what it means."""
    out: dict[str, tuple[str, tuple[Meaning, ...]]] = {}
    taken: set[int] = set()
    for start, end, means in phrases(title):
        taken.update(range(start, end))
        if start and title[start - 1] in NEGATIONS:
            continue
        written = " ".join(str(w) for w in title[start:end])
        gender = next((value for key, value in means if key == GENDER), None)
        if gender is not None:
            written = gender
        elif written.replace(" ", "").startswith("tshirt"):
            written = "t-shirt"
        elif written.endswith(" fit") and (written.removesuffix(" fit"),) in PHRASES:
            written = written.removesuffix(" fit")  # `oversized fit` is `oversized`
        words = written.split()
        key = " ".join([*words[:-1], single(words[-1])])
        out.setdefault(key, (written, means))
    for at, word in enumerate(title):
        if word is None or at in taken or (at and title[at - 1] in NEGATIONS):
            continue
        plain = word.removesuffix("'s")
        if not SHORTEST <= len(plain) <= LONGEST or any(ch.isdigit() for ch in plain):
            continue
        if plain in FILLERS or plain in NEGATIONS or plain in LOOSE:
            continue
        out.setdefault(single(plain), (plain, ()))
    return out


def recurring_words(items: Sequence[CatalogItemRead], own: OwnProduct) -> tuple[TitleWord, ...]:
    """The words that products of several brands use in their titles (module docstring)."""
    named = {name for name in (*(i.brand for i in items), own.brand) if name and real_brand(name)}
    everywhere = {name for name in named if not is_product_word(name)}
    parts = {
        squash(word) for name in everywhere for word in tokens(name) if not is_product_word(word)
    }
    found: dict[str, _Found] = {}
    for item in items:
        names = everywhere | ({item.brand} if item.brand else set())
        title = [
            None if word is None or squash(word) in parts else word
            for word in without_names(tokens(item.title), names)
        ]
        brand = real_brand(item.brand)
        for key, (written, means) in _words(title).items():
            row = found.setdefault(key, _Found(means))
            row.products.append(item.asin)
            row.written[written] += 1
            if brand is not None:
                row.brands.add(brand)
    out = []
    for key, row in found.items():
        if len(row.brands) < MIN_BRANDS:
            continue
        text = min(row.written, key=lambda w: (-row.written[w], w))
        true = true_of(own, row.meanings, tokens(text))
        out.append(TitleWord(text, key, tuple(row.products), len(items), true))
    out.sort(key=lambda w: (-len(w.products), w.text))
    return tuple(out[:WORDS_MAX])


def words_missing(words: Sequence[TitleWord], text: str) -> tuple[TitleWord, ...]:
    """The words that `text` does not use yet: for one or many, and also the other way round
    (`Fit: slim` uses `slim fit`)."""
    said = tokens(text)
    used, plain = _words(said), [single(word) for word in said]

    def turned(key: str) -> bool:
        parts = sorted(single(part) for part in key.split())
        size = len(parts)
        return any(sorted(plain[at : at + size]) == parts for at in range(len(plain) - size + 1))

    return tuple(word for word in words if word.key not in used and not turned(word.key))
