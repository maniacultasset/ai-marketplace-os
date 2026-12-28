"""The search terms a product's own facts give (V2 week 2 T11): a person looking for this product
types what it is, who it is for, how it fits, what it is made of and its colour.

`fact_terms(facts)` gives at most two terms, lower case and without a comma (the marketplace takes
keywords comma-joined):

1. gender, fit, fabric and what it is: `men oversized cotton t-shirts`;
2. gender, colour and what it is: `men black t-shirts`.

A missing fact is left out, and so is a very long value. A term that would only say what the
product is (`t-shirts`) is dropped: it is the category's bare name and says nothing of this
product. What it is: the seller's own words (`identity.product_type`), else the category's label,
else nothing for the general category (its label names no product), and then there are no terms. A
value only the AI read from the photos is left out until the seller confirms it. Weight (GSM) is
never a search word.

Pure: no database, marketplace or AI.
"""

from __future__ import annotations

import re
from typing import Final

from app.core.category_registry import is_general, registry, row
from app.core.resolved_facts import ProductFacts, is_unconfirmed_ai
from app.services.photo_facts import canonical

__all__ = ["fact_terms", "plain_words", "said_attribute"]

# a longer value is a sentence, not a search word; with it every term stays within the 100
# characters the keyword search takes (the kind of product is at most 64: `ProductType`)
WORDS_MAX: Final = 30
KIND_MAX: Final = 64
TERM_MAX: Final = 100
# a very long fact value is left out before it is read: it is never one or two plain words
VALUE_MAX: Final = 200
# what a seller types for "nothing"
NOTHING: Final = frozenset({"n/a", "na", "none", "nil", "null", "not applicable"})
_LATIN: Final = re.compile(r"[a-z0-9]")
_SHARE: Final = re.compile(r"\d+(?:\.\d+)?\s*%")
_NOT_A_WORD: Final = re.compile(r"[^\w\s'&/-]|_")


def plain_words(value: object, limit: int = WORDS_MAX) -> str | None:
    """`value` as plain lower-case words, or None: not text, blank, a placeholder, in
    another script (Amazon's search takes English words here) or too long to be one."""
    if not isinstance(value, str) or len(value) > VALUE_MAX:
        return None
    text = " ".join(_NOT_A_WORD.sub(" ", _SHARE.sub(" ", value)).lower().split())
    if text in NOTHING or _LATIN.search(text) is None:
        return None
    return text if len(text) <= limit else None


def said_attribute(facts: ProductFacts, key: str) -> object:
    """The product's value for `key`, or None: not given, or only read by the AI so far."""
    fact = facts.attributes.get(key)
    return None if fact is None or is_unconfirmed_ai(fact) else fact.resolved


def _kind(facts: ProductFacts) -> str | None:
    if not is_unconfirmed_ai(facts.provenance.get("product_type")):
        said = plain_words(facts.identity.product_type, KIND_MAX)
        if said is not None:
            return said
    slug = facts.classification.category
    found = row(registry(), slug)
    return None if found is None or is_general(slug) else plain_words(found.label, KIND_MAX)


def fact_terms(facts: ProductFacts | None) -> tuple[str, ...]:
    """At most two search terms from the product's facts (module docstring); `()` for none."""
    kind = None if facts is None else _kind(facts)
    if facts is None or kind is None:
        return ()
    guessed = is_unconfirmed_ai(facts.provenance.get("gender"))
    gender = None if guessed else plain_words(facts.identity.gender)
    fit = canonical("fit", said_attribute(facts, "fit"))
    fabric = plain_words(said_attribute(facts, "fabric_type"))
    colour = plain_words(said_attribute(facts, "color"))
    wanted = [(gender, fit, fabric)]
    if colour is not None:
        wanted.append((gender, colour, None))
    terms: list[str] = []
    for parts in wanted:
        said_words = [p for p in parts if p is not None]
        term = " ".join([*said_words, kind])
        if said_words and len(term) <= TERM_MAX:
            terms.append(term)
    return tuple(terms)
