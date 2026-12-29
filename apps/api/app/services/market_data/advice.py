"""The advice of a research (V2 week 2 T31): fixed sentences for the client's five kinds, worked out
when the page is read. Pure, no AI.

`advice(items, own, ...)` gives at most one line of `price`, `photos`, `words` and `stand_out`, and at
most three of `facts`, in the order of `KINDS`. Each line names the products it rests on and, when
there is a place to act, the `action`: `product_facts`, `listing_text` or `photos`.

- `price`: where the seller's price sits among the prices, and the numbers. It never says what the
  price should be. No line without a range, or with a price in another currency.
- `facts`: what most similar products show: what the seller told and there is no text yet, what is
  missing from the text, and what the seller did not tell.
- `photos`: the usual number of pictures beside the seller's own, and the views still missing. No
  line when the usual number is not known, or when nothing is missing and there are as many.
- `words`: the words of similar titles that are true for this product, and not in its text yet.
- `stand_out`: the seller's own facts that fewer than half of the products show with the same value
  (`special_facts`). A product that shows no value is not called different. One whose value we
  cannot read may have the same, so it counts as one that has it; and a value of the seller that
  no list knows (`Boxy Fit`, a mix with shares) cannot be compared, so it is never special. The
  line says that a fact is on many products only when that was seen.

`own_photos(details, states, colours=)` counts the seller's photos as a buyer sees them: without a
photo that failed its checks and without the packaging label, which is never published. For a style
with colours it is the colour with the fewest, the photos of the whole style included. `states` is
the photo checklist (`photo_views.product_states`), None when it is switched off.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Final, Literal

from app.adapters.market import CatalogItemRead, MarketAmount
from app.services.market_data.comparables import PriceRange
from app.services.market_data.gaps import FactState, fact_states, named
from app.services.market_data.own_product import OwnProduct
from app.services.market_data.own_words import meanings_of, text_says
from app.services.market_data.product_words import tokens
from app.services.market_data.shown_facts import (
    FACTS,
    LABELS,
    ShownFact,
    most_show,
    shown_facts,
    title_values,
    usual_images,
)
from app.services.market_data.similar import gsm_number, item_facts
from app.services.market_data.title_words import recurring_words, words_missing
from app.services.photo_facts import canonical, title_colour

__all__ = [
    "KINDS",
    "Action",
    "Advice",
    "Kind",
    "OwnPhotos",
    "SpecialFact",
    "advice",
    "listed",
    "own_photos",
    "special_facts",
]

Kind = Literal["price", "facts", "photos", "words", "stand_out"]
Action = Literal["product_facts", "listing_text", "photos"]
KINDS: Final[tuple[Kind, ...]] = ("price", "facts", "photos", "words", "stand_out")
WORDS_SHOWN: Final = 8
SPECIAL_SHOWN: Final = 3  # in the sentence; the brief has them all
RUPEE: Final = "INR"

# the client's five: front, back, fabric, fit and size (`photo_views` names)
VIEWS: Final = ("front", "back", "close_up", "lifestyle", "size_chart")
CLOTHING_VIEWS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "front": "the front",
        "back": "the back",
        "close_up": "the fabric up close",
        "lifestyle": "the fit when worn",
        "size_chart": "the size chart",
    }
)
OTHER_VIEWS: Final[Mapping[str, str]] = MappingProxyType(
    {**CLOTHING_VIEWS, "close_up": "the material up close", "lifestyle": "the product in use"}
)
NEVER_PUBLISHED: Final = "packaging_label"

WORTH_IT: Final = " Show in the photos and the text what makes yours worth it."
COVERS: Final = " Check that it covers your costs."
FACT_ENDS: Final[Mapping[str, tuple[str, Action | None]]] = MappingProxyType(
    {
        "no_text": ("You told us yours: say it clearly in the title and the text.", None),
        "not_in_text": (
            "You told us yours, but the listing text does not say it. Add it to the text.",
            "listing_text",
        ),
        "not_told": (
            "You did not tell us yours. Add it to the product if you know it.",
            "product_facts",
        ),
    }
)
NOT_SURE: Final = (
    "Kuinn does not have yours for sure yet. Check the product and add only what is true."
)
NO_COPY: Final = " Do not copy the text or the photos of other sellers."


@dataclass(frozen=True, slots=True)
class Advice:
    kind: Kind
    text: str
    products: tuple[str, ...]
    action: Action | None = None


@dataclass(frozen=True, slots=True)
class OwnPhotos:
    count: int
    missing: tuple[str, ...] | None  # None: the photo checklist is switched off
    by_colour: bool = False


@dataclass(frozen=True, slots=True)
class SpecialFact:
    name: str
    value: str
    products: tuple[str, ...]  # the ones that show the same value
    at: datetime | None

    @property
    def said(self) -> str:
        return self.value if self.name == "gsm" else f"{LABELS[self.name]} {self.value}"


def listed(parts: Sequence[str]) -> str:
    return parts[0] if len(parts) == 1 else f"{', '.join(parts[:-1])} and {parts[-1]}"


# ---- price ----


def _money(price: MarketAmount) -> str:
    """`₹1,25,000`, `₹600.50`; another currency by its code."""
    whole, _, part = price.amount.partition(".")
    head, tail = whole[:-3], whole[-3:]
    groups: list[str] = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    rest = f".{part}" if part.strip("0") else ""
    amount = ",".join([*groups, tail]) + rest
    return f"₹{amount}" if price.currency == RUPEE else f"{price.currency} {price.amount}"


def _price(
    prices: Mapping[str, MarketAmount], spread: PriceRange | None, own: MarketAmount | None
) -> Advice | None:
    if spread is None or (own is not None and own.currency != spread.min.currency):
        return None
    low, middle, high = (Decimal(p.amount) for p in (spread.min, spread.median, spread.max))
    action: Action | None = None
    end = ""
    if own is None:
        start, action = "Kuinn does not know your price yet.", "product_facts"
    else:
        mine = Decimal(own.amount)
        if mine < low:
            place, end = "below the range", COVERS
        elif mine > high:
            place, end = "above the range", WORTH_IT
        elif mine == middle:
            place = "in the range, at the median"
        elif mine > middle:
            place, end = "in the range, above the median", WORTH_IT
        else:
            place = "in the range, below the median"
        start = f"Your price of {_money(own)} is {place}."
    text = (
        f"{start} Similar products cost {_money(spread.min)} to {_money(spread.max)}, and the"
        f" median is {_money(spread.median)}.{end}"
    )
    behind = tuple(asin for asin, p in prices.items() if p.currency == spread.min.currency)
    return Advice("price", text, behind, action)


# ---- facts ----


def _facts(
    common: Sequence[ShownFact],
    states: Mapping[str, FactState],
    own: OwnProduct,
    order: Sequence[str],
) -> list[Advice]:
    out = []
    for state, (end, action) in FACT_ENDS.items():
        rows = [shown for shown in common if states[shown.name] == state]
        if not rows:
            continue
        if state == "not_told" and any(own.facts[r.name].state != "missing" for r in rows):
            end = NOT_SURE
        seen = {asin for shown in rows for asin in shown.products}
        text = f"Most similar products show {listed([named(r.name) for r in rows])}. {end}"
        out.append(Advice("facts", text, tuple(a for a in order if a in seen), action))
    return out


# ---- photos ----


def own_photos(
    details: Iterable[Any], states: Iterable[Any] | None, *, colours: int = 0
) -> OwnPhotos:
    """The seller's own photos (module docstring)."""
    shown = [d for d in details if d.slot != NEVER_PUBLISHED and d.compliance_status != "failed"]
    each = Counter(d.colourway_id for d in shown if d.colourway_id is not None)
    shared = sum(d.colourway_id is None for d in shown)
    fewest = 0 if len(each) < colours else min(each.values(), default=0)
    missing = None
    if states is not None:
        open_views = {state.rule.view for state in states if state.status != "present"}
        missing = tuple(view for view in VIEWS if view in open_views)
    return OwnPhotos(shared + fewest, missing, by_colour=bool(each))


def _photos(
    items: Sequence[CatalogItemRead], own: OwnProduct, photos: OwnPhotos | None
) -> Advice | None:
    usual = usual_images(items)
    if usual is None or photos is None or (photos.count >= usual.count and not photos.missing):
        return None
    views = CLOTHING_VIEWS if own.facts["fabric"].state != "not_applicable" else OTHER_VIEWS
    whose = "Your colour with the fewest photos has" if photos.by_colour else "Yours has"
    pictures = "picture" if usual.count == 1 else "pictures"
    todo = (
        f"Add photos that show {listed([views[view] for view in photos.missing])}."
        if photos.missing
        else "Add more photos of real details of your product."
    )
    text = (
        f"Similar products usually have {usual.count} {pictures}."
        f" {whose} {f'{photos.count} in Kuinn' if photos.count else 'none in Kuinn yet'}. {todo}"
    )
    return Advice("photos", text, usual.products, "photos")


# ---- words ----


def _words(items: Sequence[CatalogItemRead], own: OwnProduct, text: str | None) -> Advice | None:
    true = tuple(word for word in recurring_words(items, own) if word.in_facts)
    if text is not None:
        true = words_missing(true, text)
    true = true[:WORDS_SHOWN]
    if not true:
        return None
    seen = {asin for word in true for asin in word.products}
    not_yet = "" if text is None else " Your text does not use them yet."
    return Advice(
        "words",
        "These words come back in similar titles and are true for your product:"
        f" {', '.join(word.text for word in true)}.{not_yet} Use them naturally in the title and"
        " the details.",
        tuple(item.asin for item in items if item.asin in seen),
        None if text is None else "listing_text",
    )


# ---- what stands out ----


@dataclass(frozen=True, slots=True)
class _Compared:
    """One fact the seller told, beside the products."""

    fact: SpecialFact
    known: bool  # the seller's value can be compared
    unsure: int  # the products that show a value we cannot compare

    def common(self, of: int) -> bool:
        return len(self.fact.products) * 2 >= of

    def special(self, of: int) -> bool:
        return self.known and (len(self.fact.products) + self.unsure) * 2 < of


def _meant(fact: str, value: str) -> frozenset[str]:
    if fact == "gsm":
        weight = gsm_number(value)
        return frozenset() if weight is None else frozenset({str(weight)})
    return meanings_of(fact, value)


def _theirs(item: CatalogItemRead, fact: str) -> frozenset[str]:
    """The values of the lists that a product shows, in its attributes or its title."""
    said = dict(item.attributes).get(fact)
    if fact == "gsm":
        weights = {gsm_number(value) for value in (said, *title_values(item).get(fact, ()))}
        return frozenset(str(weight) for weight in weights if weight is not None)
    if fact == "neck":
        necks = {canonical("neckline", said), *title_values(item).get(fact, ())}
        return frozenset(neck for neck in necks if neck is not None)
    value = (
        canonical("color", said) or title_colour(item.title or "")
        if fact == "color"
        else getattr(item_facts(item), fact)
    )
    return frozenset() if value is None else frozenset({value})


def _same(item: CatalogItemRead, fact: str, value: str, theirs: frozenset[str]) -> bool:
    said = dict(item.attributes).get(fact)
    if said is not None and tokens(said) == tokens(value):
        return True
    if fact in ("gsm", "neck") and text_says(item.title or "", fact, value):
        return True
    return bool(theirs & _meant(fact, value))


def _compared(items: Sequence[CatalogItemRead], own: OwnProduct) -> tuple[_Compared, ...]:
    shows = {shown.name: shown.products for shown in shown_facts(items)}
    out = []
    for fact in FACTS:
        mine = own.facts[fact]
        if mine.state != "told":
            continue
        value = mine.values[0]
        read = {item.asin: _theirs(item, fact) for item in items}
        same = tuple(item.asin for item in items if _same(item, fact, value, read[item.asin]))
        unsure = sum(asin not in same and not read[asin] for asin in shows.get(fact, ()))
        special = SpecialFact(fact, value, same, mine.at)
        out.append(_Compared(special, bool(_meant(fact, value)), unsure))
    return tuple(out)


def special_facts(items: Sequence[CatalogItemRead], own: OwnProduct) -> tuple[SpecialFact, ...]:
    """The seller's facts that fewer than half of the products show, or may show, with the same
    value (module docstring)."""
    return tuple(row.fact for row in _compared(items, own) if row.special(len(items)))


def _stand_out(items: Sequence[CatalogItemRead], own: OwnProduct) -> Advice:
    rows = _compared(items, own)
    special = [row.fact for row in rows if row.special(len(items))]
    everyone = tuple(item.asin for item in items)
    if special:
        said = ", ".join(fact.said for fact in special[:SPECIAL_SHOWN])
        text = f"Stand out with what is real in your product: {said}."
        return Advice("stand_out", text + NO_COPY, everyone)
    if rows and all(row.common(len(items)) for row in rows):
        text = "What you told us is also on many similar products. Add one more real feature."
    elif rows:
        text = (
            "Kuinn cannot tell yet what is special about your product. Add one more real feature."
        )
    else:
        text = "Tell us what is special about your product."
    return Advice("stand_out", text + NO_COPY, everyone, "product_facts")


def advice(
    items: Sequence[CatalogItemRead],
    own: OwnProduct,
    *,
    text: str | None,
    prices: Mapping[str, MarketAmount],
    spread: PriceRange | None,
    own_price: MarketAmount | None,
    photos: OwnPhotos | None,
) -> tuple[Advice, ...]:
    """The lines of one research (module docstring); none without a similar product. `prices`: the
    products' prices by ASIN; `spread`: their range (`comparables.price_range`)."""
    if not items:
        return ()
    common = most_show(shown_facts(items))
    states = fact_states(common, own, text)
    order = [item.asin for item in items]
    lines = [
        _price(prices, spread, own_price),
        *_facts(common, states, own, order),
        _photos(items, own, photos),
        _words(items, own, text),
        _stand_out(items, own),
    ]
    return tuple(line for line in lines if line is not None)
