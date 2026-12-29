"""The brief of a research (V2 week 2 T32): fixed fields that the seller reads now and the writer can
use later. Pure; worked out when the page is read and not stored.

`make_brief(items, own)` gives the fields that are meant for the writer:

- `facts_first`: the facts most similar products show and this product can have, each with the
  seller's own value. No value means that the seller did not tell it: it is not to be written, and
  the value of the others is never given;
- `allowed_words`: the words of similar titles that are true for this product;
- `special`: the seller's own facts that few of the products show with the same value.

The numbers, the gaps and the photo advice of the brief are the ones of the research (`insights`):
they are made by Kuinn from counts and fixed sentences, and hold no text of a seller.

It gives `BriefRefused` instead when one of these fields holds, by `refused`:

- `another_brand`: the name of a brand of the research, in one word or in two. A brand named by a
  plain word of clothing (`Black`) is not looked for, and neither is the seller's own;
- `copied_text`: `RUN` words in a row that are also in another product's title, or a whole title of
  `WHOLE` words or more, unless they are only words of clothing and numbers.

Such a text comes from the seller's own facts, so the sentence says which fact to change. It does
not repeat the other brand's name.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal

from app.adapters.market import TEXT_MAX, CatalogItemRead, clean_market_text
from app.services.market_data.advice import SpecialFact, special_facts
from app.services.market_data.gaps import named
from app.services.market_data.own_product import OwnProduct
from app.services.market_data.product_words import (
    is_product_word,
    squash,
    tokens,
    without_names,
)
from app.services.market_data.shown_facts import LABELS, ShownFact, most_show, shown_facts
from app.services.market_data.title_words import TitleWord, real_brand, recurring_words

__all__ = ["Brief", "BriefRefused", "FirstFact", "Why", "make_brief", "refused"]

Why = Literal["another_brand", "copied_text"]
WriterField = Literal["facts_first", "allowed_words", "special"]
RUN: Final = 5
WHOLE: Final = 3
OWN_WORDS: Final = 2  # a copied run has at least this many words that are not of clothing
CHANGE_IT: Final = " Change it on the product to see the brief."
WHY: Final[dict[Why, str]] = {
    "another_brand": "holds the name of another brand.",
    "copied_text": "has the same words as the title of another product.",
}


@dataclass(frozen=True, slots=True)
class FirstFact:
    shown: ShownFact
    value: str | None
    at: datetime | None

    @property
    def name(self) -> str:
        return self.shown.name


@dataclass(frozen=True, slots=True)
class Brief:
    facts_first: tuple[FirstFact, ...]
    allowed_words: tuple[TitleWord, ...]
    special: tuple[SpecialFact, ...]


@dataclass(frozen=True, slots=True)
class BriefRefused:
    field: WriterField
    name: str
    why: Why

    @property
    def text(self) -> str:
        what = f"Your text for {named(self.name)}" if self.name in LABELS else "One of the words"
        return f"The brief is not shown. {what} {WHY[self.why]}{CHANGE_IT}"


def _telling(words: Sequence[str]) -> bool:
    """More than a list of facts: some of its words are not of clothing."""
    plain = [w for w in words if any(ch.isdigit() for ch in w) or is_product_word(w)]
    return len(words) - len(plain) >= OWN_WORDS


def _holds(words: Sequence[str], run: Sequence[str]) -> bool:
    size = len(run)
    return any(list(words[at : at + size]) == list(run) for at in range(len(words) - size + 1))


def refused(text: str, items: Iterable[CatalogItemRead], own_brand: str | None) -> Why | None:
    """Why `text` may not stand in a field for the writer, or None (module docstring)."""
    rows, words = tuple(items), tokens(text)
    ours = squash(own_brand or "")
    names = {
        item.brand
        for item in rows
        if item.brand
        and real_brand(item.brand) is not None
        and squash(item.brand) != ours
        and not is_product_word(item.brand)
    }
    if None in without_names(words, names):
        return "another_brand"
    for item in rows:
        title = tokens(item.title)
        if len(title) >= WHOLE and _telling(title) and _holds(words, title):
            return "copied_text"
        for at in range(len(words) - RUN + 1):
            run = words[at : at + RUN]
            if _telling(run) and _holds(title, run):
                return "copied_text"
    return None


def make_brief(items: Sequence[CatalogItemRead], own: OwnProduct) -> Brief | BriefRefused:
    first = []
    for shown in most_show(shown_facts(items)):
        mine = own.facts[shown.name]
        if mine.state != "not_applicable":
            value = clean_market_text(", ".join(mine.values), TEXT_MAX)
            first.append(FirstFact(shown, value, mine.at))
    words = tuple(word for word in recurring_words(items, own) if word.in_facts)
    special = special_facts(items, own)
    entries: list[tuple[WriterField, str, str]] = [
        *(("facts_first", fact.name, fact.value) for fact in first if fact.value is not None),
        *(("allowed_words", word.text, word.text) for word in words),
        *(("special", fact.name, fact.value) for fact in special),
    ]
    for field, name, text in entries:
        why = refused(text, items, own.brand)
        if why is not None:
            return BriefRefused(field, name, why)
    return Brief(tuple(first), words, special)
