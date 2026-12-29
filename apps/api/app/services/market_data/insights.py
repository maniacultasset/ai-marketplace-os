"""What a research says beside its products (V2 week 2 T22, T24, T30, T31, T32), joined once for the
two reads. Pure: worked out at each read from the stored items and the product as it is now, so
nothing here is stored and nothing is old against the product.

`insights(...)` is the `ResearchInsightsOut` answer as a dict, or None without a similar product. Every
row carries where it comes from and when: what the products show is `amazon_catalog` at the time of
the research, their prices `amazon_price`, the seller's own facts `kuinn` at the time they were saved.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from app.adapters.market import CatalogItemRead, MarketAmount
from app.services.market_data.advice import Advice, OwnPhotos, advice, special_facts
from app.services.market_data.brief import Brief, BriefRefused, make_brief
from app.services.market_data.comparables import PriceRange
from app.services.market_data.gaps import Gap, fact_states, gaps
from app.services.market_data.own_price import OWN_FROM_KUINN
from app.services.market_data.own_product import OwnProduct
from app.services.market_data.shown_facts import (
    LABELS,
    ShownFact,
    UsualImages,
    most_show,
    shown_facts,
    usual_images,
)
from app.services.market_data.title_words import TitleWord, recurring_words

__all__ = ["FROM_CATALOG", "FROM_PRICE_READ", "NO_TEXT", "OwnSide", "Prices", "insights"]

# where what we read of the products comes from (`FactSourceOut.source`)
FROM_CATALOG: Final = "amazon_catalog"
FROM_PRICE_READ: Final = "amazon_price"
NO_TEXT: Final = "This product has no listing text yet, so nothing can be missing from it."

Source = dict[str, Any]


@dataclass(frozen=True, slots=True)
class OwnSide:
    """The seller's product, its listing text (None: there is none yet) and its photos."""

    product: OwnProduct
    text: str | None
    photos: OwnPhotos | None


@dataclass(frozen=True, slots=True)
class Prices:
    """The products' prices by ASIN, their range, and the own price with its source."""

    each: Mapping[str, MarketAmount]
    spread: PriceRange | None
    own: MarketAmount | None
    own_source: Source | None


def _source(source: str, at: datetime) -> Source:
    return {"source": source, "at": at}


def _own_source(at: datetime | None) -> Source | None:
    return None if at is None else _source(OWN_FROM_KUINN, at)


def _seen(shown: ShownFact) -> dict[str, Any]:
    return {
        "name": shown.name,
        "label": LABELS[shown.name],
        "products": list(shown.products),
        "of": shown.of,
    }


def _images(usual: UsualImages | None, seen: Source) -> dict[str, Any] | None:
    if usual is None:
        return None
    return {
        "count": usual.count,
        "products": list(usual.products),
        "of": usual.of,
        "source": seen,
    }


def _word(word: TitleWord, seen: Source) -> dict[str, Any]:
    return {
        "text": word.text,
        "products": list(word.products),
        "of": word.of,
        "in_facts": word.in_facts,
        "source": seen,
    }


def _gap(gap: Gap, seen: Source) -> dict[str, Any]:
    return {**_seen(gap.shown), "result": gap.result, "text": gap.text, "source": seen}


def _advice(line: Advice, sources: Sequence[Source | None]) -> dict[str, Any]:
    return {
        "kind": line.kind,
        "text": line.text,
        "products": list(line.products),
        "action": line.action,
        "sources": [source for source in sources if source is not None],
    }


def _money(price: MarketAmount) -> dict[str, str]:
    return {"amount": price.amount, "currency": price.currency}


def insights(
    items: Sequence[CatalogItemRead], side: OwnSide, prices: Prices, *, read_at: datetime
) -> dict[str, Any] | None:
    if not items:
        return None
    seen, priced = _source(FROM_CATALOG, read_at), _source(FROM_PRICE_READ, read_at)
    own = side.product
    common = most_show(shown_facts(items))
    states = fact_states(common, own, side.text)
    images = _images(usual_images(items), seen)
    missing = [_gap(gap, seen) for gap in gaps(common, own, side.text)]
    told = [s.at for s in special_facts(items, own) if s.at is not None]
    sources: dict[str, list[Source | None]] = {
        "price": [priced, prices.own_source],
        "stand_out": [seen, _own_source(max(told, default=None))],
    }
    lines = [
        _advice(line, sources.get(line.kind, [seen]))
        for line in advice(
            items,
            own,
            text=side.text,
            prices=prices.each,
            spread=prices.spread,
            own_price=prices.own,
            photos=side.photos,
        )
    ]
    found = make_brief(items, own)
    brief = refused = None
    if isinstance(found, BriefRefused):
        refused = {"field": found.field, "name": found.name, "why": found.why, "text": found.text}
    else:
        brief = {
            "products": len(items),
            **_range(prices.spread, priced),
            "usual_images": images,
            "gaps": missing,
            **_for_the_writer(found, seen),
            "photo_advice": next((line for line in lines if line["kind"] == "photos"), None),
        }
    return {
        "facts": [{**_seen(s), "state": states[s.name], "source": seen} for s in common],
        "usual_images": images,
        "words": [_word(word, seen) for word in recurring_words(items, own)],
        "text_note": NO_TEXT if side.text is None else None,
        "gaps": missing,
        "advice": lines,
        "brief": brief,
        "brief_refused": refused,
    }


def _range(spread: PriceRange | None, priced: Source) -> dict[str, Any]:
    if spread is None:
        return {"price_range": None, "price_source": None}
    return {
        "price_range": {
            "min": _money(spread.min),
            "median": _money(spread.median),
            "max": _money(spread.max),
        },
        "price_source": priced,
    }


def _for_the_writer(brief: Brief, seen: Source) -> dict[str, Any]:
    return {
        "facts_first": [
            {
                **_seen(fact.shown),
                "value": fact.value,
                "value_source": _own_source(fact.at),
                "source": seen,
            }
            for fact in brief.facts_first
        ],
        "allowed_words": [_word(word, seen) for word in brief.allowed_words],
        "special": [
            {
                "name": fact.name,
                "label": LABELS[fact.name],
                "value": fact.value,
                "products": list(fact.products),
                "source": _own_source(fact.at),
            }
            for fact in brief.special
        ],
    }
