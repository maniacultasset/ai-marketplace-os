"""What the similar products of a research show (V2 week 2 T22): how many of them show each fact,
and their usual number of pictures. Pure; worked out when the page is read, never stored.

- `found_items(rows)`: the stored items as `CatalogItemRead`; a row that cannot be read is left out.
- `shown_facts(items)`: for each of `FACTS` the products that show it, the most shown first. A
  product shows a fact when Amazon's catalog has it or its title says it, also when the two do not
  agree on the value. No value of another product is given here. A product where we saw no fact is
  only that: it is never counted as one without it.
- `title_values(item)`: the necks, colours and GSM that a title says, by fact.
- `most_show(shown)`: the facts that more than half of the products show, and at least
  `MIN_PRODUCTS`.
- `usual_images(items)`: the middle one of the known picture counts (the lower one of two), so it
  is always a count that a product has, as with the prices. None with fewer than `MIN_PRODUCTS`
  known counts. An older research knows none.

The gender is not counted: the products are chosen by it.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

from app.adapters.market import CatalogItemRead
from app.services.market_data.product_words import phrases, tokens, without_names
from app.services.market_data.title_facts import title_facts

__all__ = [
    "FACTS",
    "LABELS",
    "MIN_PRODUCTS",
    "ShownFact",
    "UsualImages",
    "found_items",
    "most_show",
    "shown_facts",
    "title_values",
    "usual_images",
]

FACTS: Final = ("fit", "fabric", "sleeve", "pattern", "gsm", "neck", "color")
LABELS: Final[Mapping[str, str]] = MappingProxyType(
    {
        "fit": "fit",
        "fabric": "fabric",
        "sleeve": "sleeve length",
        "pattern": "pattern",
        "gsm": "GSM",
        "neck": "neck",
        "color": "colour",
    }
)
IMAGE_COUNT: Final = "image_count"
MIN_PRODUCTS: Final = 2
# facts `title_facts` does not read: the list of `product_words` that says them in a title
_TITLE_LISTS: Final[Mapping[str, str]] = MappingProxyType({"neckline": "neck", "color": "color"})
_GSM: Final = re.compile(r"(?<![\d.])\d{2,3} ?gsm\b", re.IGNORECASE)
_COUNT: Final = re.compile(r"[1-9]\d?")


@dataclass(frozen=True, slots=True)
class ShownFact:
    name: str
    products: tuple[str, ...]  # the ASINs, in the order of the research
    of: int

    @property
    def label(self) -> str:
        return LABELS[self.name]


@dataclass(frozen=True, slots=True)
class UsualImages:
    count: int
    products: tuple[str, ...]  # the ones whose count is known
    of: int


def found_items(rows: Iterable[object]) -> tuple[CatalogItemRead, ...]:
    out = []
    for row in rows:
        item = _item(row)
        if item is not None:
            out.append(item)
    return tuple(out)


def _item(row: object) -> CatalogItemRead | None:
    if not isinstance(row, Mapping):
        return None
    stored: Mapping[str, Any] = row
    says = stored.get("attributes")
    try:
        return CatalogItemRead(
            asin=stored["asin"],
            title=stored["title"],
            brand=stored.get("brand"),
            attributes=tuple((a["name"], a["value"]) for a in says or ()),
        )
    except (KeyError, TypeError, ValueError):
        return None


def title_values(item: CatalogItemRead) -> dict[str, set[str]]:
    """What the title says of the facts that `title_facts` does not read."""
    found: dict[str, set[str]] = {}
    words = without_names(tokens(item.title), [item.brand] if item.brand else [])
    for _, _, means in phrases(words):
        for key, value in means:
            if key in _TITLE_LISTS:
                found.setdefault(_TITLE_LISTS[key], set()).add(value)
    weights = set(_GSM.findall(item.title or ""))
    return {**found, "gsm": weights} if weights else found


def _in_title(item: CatalogItemRead) -> set[str]:
    read = title_facts(item.title, item.brand)
    found = {
        fact for fact in ("fit", "fabric", "sleeve", "pattern") if getattr(read, fact) is not None
    }
    return found | set(title_values(item))


def shown_facts(items: Sequence[CatalogItemRead]) -> tuple[ShownFact, ...]:
    shows = [(item.asin, {name for name, _ in item.attributes} | _in_title(item)) for item in items]
    rows = [
        ShownFact(fact, tuple(asin for asin, says in shows if fact in says), len(items))
        for fact in FACTS
    ]
    return tuple(sorted((r for r in rows if r.products), key=lambda r: -len(r.products)))


def most_show(shown: Iterable[ShownFact]) -> tuple[ShownFact, ...]:
    return tuple(s for s in shown if len(s.products) >= MIN_PRODUCTS and len(s.products) * 2 > s.of)


def usual_images(items: Sequence[CatalogItemRead]) -> UsualImages | None:
    known = {
        item.asin: int(said)
        for item in items
        if (said := dict(item.attributes).get(IMAGE_COUNT)) is not None and _COUNT.fullmatch(said)
    }
    if len(known) < MIN_PRODUCTS:
        return None
    counts = sorted(known.values())
    return UsualImages(counts[(len(counts) - 1) // 2], tuple(known), len(items))
