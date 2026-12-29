"""Which found products are most like the seller's own (V2 week 2 T12, T27), from what the seller's
facts and the other products' titles and attributes say. No marketplace call, no AI, no database.

- `own_facts(facts)`: the seller's product as `TitleFacts`, in the very words a title is read in, so
  the two compare. A value only the AI read is not known until the seller confirms it, and a part of
  a fabric (`60% Cotton`) is not that fabric.
- `item_facts(item)`: a found product as `TitleFacts`, from its title and its own attributes (T20).
  When only one of the two says a fact, that is the fact. When they say two different things it is
  not known, except that a named print goes before `printed`. An attribute we cannot read (`Boxy`)
  says nothing, but a fabric we cannot name (a mix) takes the title's fabric away. The gender is
  the title's: `closest` weighs the attributes' gender itself.
- `closest(items, own)`: the items most like the product first.
  1. An item for a clear other gender is out. An unknown gender, on either side, never puts an item
     out, and neither does `unisex`; `baby` is no clear other of `boys` or `girls` (`Baby Boys`).
     Sellers write `Girls` on women's wear and `Boys` on men's: such an item stays for a women's or
     a men's product, unless its title states an age. For a girls' or boys' product, women's and
     men's wear is out. A title with a child word (`kids`, `infant`, `toddler`, `baby boy`) is out
     for a women's or men's product, also when it names no gender: its price is a child's. `baby`
     alone is no such word (`Baby Pink Top`).
     The gender in the attributes puts an item out too (`WEARERS`), so a women's shirt whose title
     says no gender is out for a men's product. There `boys` and `girls` are children, because the
     age was read with them. Only when the title clearly says that it is for a man or a woman, as
     the product is, or unisex (and the attributes do not say a child), does the item stay, as one
     whose gender is not known.
  2. The same gender comes first, then every other one that stays.
  3. Then the most shared facts of fit, fabric, sleeve, pattern and fabric weight (the same GSM
     number). A fact one side does not say is not known: it is not shared, and never counted as
     different.
  4. Then the sales rank (none last), then the ASIN.
  The items of one product are joined: the first of them in this order stands for it, and the
  others follow it in the same tuple. Each ASIN is there once. Which items are one product:
  - the ones the marketplace files under one parent (`parent_asin`), every size and colour, and
    the parent itself when it was found too. Only within one brand: under one parent, an item of
    another brand, or of no brand beside a named one, is another product;
  - an item the marketplace gives no parent for: the ones with its `family_key`. When some of
    those have a parent, it joins the family of the first of them. Two families with one title
    stay two.
- `family_key(brand, title)`: what two sizes of one product have in common: the brand and the title
  without its size. None (never joined) with no brand (`Generic` is none), or when the title is only a size. A size is
  cut only at the end, in brackets or after the word `size`, and a bare number only after `size` or
  as a waist or chest size alone in brackets, so `Large Floral Print` and `Pack of 32` stay whole.
  When in doubt nothing is cut: two entries of one product do less harm than a hidden product.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from operator import itemgetter
from types import MappingProxyType
from typing import Final

from mkos_schemas.health import keyword_key

from app.adapters.market import CatalogItemRead
from app.core.resolved_facts import ProductFacts, is_unconfirmed_ai
from app.services.market_data.fact_words import plain_words, said_attribute
from app.services.market_data.title_facts import (
    FABRICS,
    GENDER_WORDS,
    NAMED_PRINTS,
    PRINTED,
    TitleFacts,
    title_facts,
)
from app.services.photo_facts import canonical, fold

__all__ = [
    "brand_key",
    "closest",
    "family_key",
    "gsm_number",
    "item_facts",
    "own_facts",
    "plain_fabric",
    "rank_order",
]

UNISEX: Final = "unisex"
CHILDREN: Final = frozenset({"boys", "girls", "baby"})
YOUNG_WORD: Final[Mapping[str, str]] = MappingProxyType({"women": "girls", "men": "boys"})
NO_BRAND: Final = "generic"  # what the marketplace writes for a product without a brand
SHARED: Final = ("fit", "fabric", "sleeve", "pattern", "gsm")
# who an item can be for, by the gender its attributes say (`adapters.market.FACT_NAMES`)
WEARERS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "men": frozenset({"men"}),
        "women": frozenset({"women"}),
        "boys": frozenset({"boys", "baby"}),
        "girls": frozenset({"girls", "baby"}),
        "baby": CHILDREN,
        "kids": CHILDREN,
        "male": frozenset({"men", "boys", "baby"}),  # no age said
        "female": frozenset({"women", "girls", "baby"}),
    }
)
# the fabrics whose name already says that they are a mix
MIXES: Final = frozenset({"cotton blend", "cotton lycra"})
# beside a fabric these say nothing about which one it is
NOT_THE_FABRIC: Final = frozenset({"pure", "premium", "fabric"})

_LETTER: Final = (
    r"(?:(?:extra |double |triple |x{1,3} ?|\dx )?(?:small|large)|medium"
    r"|x{0,3}s|m|x{0,5}l|\d{1,2}xl|(?:free|one) ?size)"
)
_AGE: Final = r"(?:\d{1,2} ?(?:to ?\d{1,2} ?)?(?:years?|yrs?|months?|mths?)(?: old)?)"
_SIZE: Final = rf"(?:{_LETTER}|{_AGE})"
_WORD_END: Final = r"(?![\w'])"
_AFTER_SIZE: Final = re.compile(
    rf"(?<![\w'])(?<!plus )(?<!free )(?<!one )size ?:? ?(?:{_SIZE}|\d{{1,3}}){_WORD_END}"
)
_AT_END: Final = re.compile(rf"(?:^|(?<=[ ,;:|/])){_SIZE}(?: ?/ ?{_SIZE})*(?: size)?$")
# children's wear in a title that states no age
_CHILD_WORD: Final = re.compile(r"\b(?:kids?|infants?|toddlers?|baby (?:boys?|girls?))\b")
_BRACKETS: Final = re.compile(r"[(\[{]([^()\[\]{}]*)[)\]}]")
_WAIST_OR_CHEST: Final = re.compile(r"2[4-9]|[345]\d|60")
# not after `of`: `Pack of 2-5 Years` is two of them, not an age from 2
_RANGE: Final = re.compile(r"(?<!\bof \d)(?<=\d) ?[-\N{EN DASH}\N{EM DASH}] ?(?=\d)", re.IGNORECASE)
_STATED_AGE: Final = re.compile(
    rf"(?<![\w'])(?:{_AGE}|\d{{1,2}} ?(?:to ?\d{{1,2}} ?)?y){_WORD_END}"
)
_BETWEEN: Final = re.compile(r"[ ,;:|/()\[\]{}]+")
_EDGES: Final = " ,;:|/"


# ---- the seller's own facts ----


def plain_fabric(value: object) -> str | None:
    said = plain_words(value)  # its shares are cut, and a very long value is left out
    if said is None or not isinstance(value, str):
        return None
    fabric = " ".join(word for word in fold(said).split() if word not in NOT_THE_FABRIC)
    partly = "%" in "".join(value.split()).replace("100%", "")
    if fabric not in FABRICS or (partly and fabric not in MIXES):
        return None
    return fabric


def gsm_number(value: object) -> int | None:
    """A fabric weight as a whole number (`220`, `"220 GSM"`), or None: a range is not one."""
    if isinstance(value, str):
        said = re.fullmatch(r"(\d{1,4})(?:\.0+)?(?: ?gsm)?", " ".join(value.casefold().split()))
        value = int(said[1]) if said else None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    weight = round(value)
    return weight if weight > 0 else None


def own_facts(facts: ProductFacts | None) -> TitleFacts:
    """What the seller's product is, as far as the seller has said it (module docstring)."""
    if facts is None:
        return TitleFacts()
    guessed = is_unconfirmed_ai(facts.provenance.get("gender"))
    gender = None if guessed else plain_words(facts.identity.gender)
    return TitleFacts(
        gender=gender if gender in GENDER_WORDS.values() else GENDER_WORDS.get(gender or ""),
        fit=canonical("fit", said_attribute(facts, "fit")),
        fabric=plain_fabric(said_attribute(facts, "fabric_type")),
        sleeve=canonical("sleeve_length", said_attribute(facts, "sleeve_length")),
        pattern=canonical("pattern", said_attribute(facts, "pattern")),
        gsm=gsm_number(said_attribute(facts, "gsm")),
    )


# ---- what a found item says ----


def _agreed(titled: str | None, stated: str | None) -> str | None:
    """The fact when one says it or both say the same; two different ones are not known."""
    if titled is None or stated is None or titled == stated:
        return titled or stated
    if PRINTED in (titled, stated):
        named = stated if titled == PRINTED else titled
        return named if named in NAMED_PRINTS else None
    return None


def item_facts(item: CatalogItemRead) -> TitleFacts:
    """What a found product is, from its title and its attributes (module docstring)."""
    titled = title_facts(item.title, item.brand)
    says = dict(item.attributes)

    def words(fact: str) -> TitleFacts:
        return title_facts(says.get(fact))

    cloth = says.get("fabric")
    whole = cloth is not None and "%" not in "".join(cloth.split()).replace("100%", "")
    fabric = plain_fabric(cloth) or (words("fabric").fabric if whole else None)
    return TitleFacts(
        gender=titled.gender,
        fit=_agreed(titled.fit, canonical("fit", says.get("fit")) or words("fit").fit),
        fabric=(None if cloth is not None and fabric is None else _agreed(titled.fabric, fabric)),
        sleeve=_agreed(
            titled.sleeve,
            canonical("sleeve_length", says.get("sleeve")) or words("sleeve").sleeve,
        ),
        pattern=_agreed(
            titled.pattern, canonical("pattern", says.get("pattern")) or words("pattern").pattern
        ),
        gsm=gsm_number(says.get("gsm")),
    )


# ---- one of each product ----


def brand_key(brand: str | None) -> str | None:
    """The form two brands are compared by (`NIKE` and ` nike ` are one brand), or None."""
    if not isinstance(brand, str):
        return None
    key = " ".join(keyword_key(brand).split())
    return key or None


def _folded(title: str) -> str:
    """`title` folded, a range of numbers kept as one (`5-6 Years` is `5 to 6 years`)."""
    return fold(_RANGE.sub(" to ", title))


def _cut_end(text: str) -> str:
    return _AT_END.sub("", text.strip(_EDGES)).strip(_EDGES)


def _bracket(found: re.Match[str]) -> str:
    """What is left in one pair of brackets: `(black, l)` says `black`, `(l)` nothing."""
    parts = (part.strip() for part in re.split(r"[,;|/]", found.group(1)))
    kept = [_cut_end(p) for p in parts if not _WAIST_OR_CHEST.fullmatch(p)]
    return " , ".join(["", *(p for p in kept if p), ""])


def family_key(brand: str | None, title: str | None) -> tuple[str, str] | None:
    """What every size of one product has in common, or None (module docstring)."""
    own = brand_key(brand)
    if own is None or own == NO_BRAND or not isinstance(title, str):
        return None
    text = _folded(title).replace("\N{RIGHT SINGLE QUOTATION MARK}", "'")
    text = _BRACKETS.sub(_bracket, _AFTER_SIZE.sub(" ", text))
    text = _BETWEEN.sub(" ", _cut_end(" ".join(text.split()))).strip()
    return (own, text) if text else None


# ---- the order ----


def _other_gender(own: str | None, theirs: str | None, title: str | None) -> bool:
    """True only when one clearly excludes the other (module docstring)."""
    if own in YOUNG_WORD and own != theirs and _CHILD_WORD.search(_folded(title or "")):
        return True
    if own is None or theirs is None or own == theirs or UNISEX in (own, theirs):
        return False
    if YOUNG_WORD.get(own) == theirs:
        return _STATED_AGE.search(_folded(title or "")) is not None
    return "baby" not in (own, theirs) or not {own, theirs} <= CHILDREN


def _not_for(own: str | None, stated: str | None) -> bool:
    """True when the attributes say it is for somebody else. Unknown and unisex fit everybody."""
    wearers = WEARERS.get(stated or "")
    return own is not None and own != UNISEX and wearers is not None and own not in wearers


def _title_disagrees(own: str | None, titled: str | None, stated: str | None) -> bool:
    """True when the title clearly says that an item the attributes put out is for `own`, a man
    or a woman: by its gender, or `unisex` where the attributes do not say a child."""
    if own not in YOUNG_WORD:
        return False
    return titled == own or (titled == UNISEX and not WEARERS[stated or ""] <= CHILDREN)


def _shared(own: TitleFacts, theirs: TitleFacts) -> int:
    return sum(
        getattr(own, fact) is not None and getattr(own, fact) == getattr(theirs, fact)
        for fact in SHARED
    )


def rank_order(item: CatalogItemRead) -> tuple[bool, int, str]:
    """Best sales rank first, none last, then the ASIN."""
    rank = item.sales_rank
    return (rank is None, rank or 0, item.asin)


def _products(found: Sequence[CatalogItemRead]) -> list[tuple[CatalogItemRead, ...]]:
    """`found` (each ASIN once, best first) by the product they are (module docstring)."""
    parents = {(brand_key(i.brand), i.parent_asin) for i in found if i.parent_asin is not None}

    def by_parent(item: CatalogItemRead) -> tuple[object, ...] | None:
        brand = brand_key(item.brand)
        parent = item.parent_asin or (item.asin if (brand, item.asin) in parents else None)
        return None if parent is None else ("parent", brand, parent)

    titled: dict[tuple[str, str], tuple[object, ...]] = {}
    for item in found:
        family, title = by_parent(item), family_key(item.brand, item.title)
        if family is not None and title is not None:
            titled.setdefault(title, family)
    products: dict[tuple[object, ...], list[CatalogItemRead]] = {}
    for item in found:
        key = by_parent(item)
        if key is None:
            title = family_key(item.brand, item.title)
            # with no title family it is never joined
            key = ("item", item.asin) if title is None else titled.get(title, ("title", *title))
        products.setdefault(key, []).append(item)
    return [tuple(sizes) for sizes in products.values()]


def closest(items: Iterable[CatalogItemRead], own: TitleFacts) -> list[tuple[CatalogItemRead, ...]]:
    """The products most like `own` first, each with its other sizes and colours behind the one
    that stands for it (module docstring)."""
    ranked = []
    for item in items:
        theirs = item_facts(item)
        if _other_gender(own.gender, theirs.gender, item.title):
            continue
        stated = dict(item.attributes).get("gender")
        other = _not_for(own.gender, stated)
        if other and not _title_disagrees(own.gender, theirs.gender, stated):
            continue
        same = own.gender is not None and not other and own.gender in (theirs.gender, stated)
        ranked.append(((not same, -_shared(own, theirs), *rank_order(item)), item))
    ranked.sort(key=itemgetter(0))
    once: dict[str, CatalogItemRead] = {}
    for _, item in ranked:
        once.setdefault(item.asin, item)
    return _products(list(once.values()))
