"""What the seller's product lacks beside what most similar products show (V2 week 2 T30). Pure;
worked out when the page is read, so it is never old against the product or its text.

`gaps(common, own, text)`: for each fact that most similar products show (`shown_facts.most_show`),
one of three results, or none when the text says it:

- `not_in_text`: the seller told it, and the listing's title, bullets and description do not say it;
- `not_told`: the seller did not tell it, told it for some sizes only, or did not confirm what the
  AI read from a photo;
- `not_applicable`: the category does not take this fact, or the seller wrote so.

`text` is the title, bullets and description of the listing, or None when there is no text yet: then
nothing is missing from it, and a told fact is no gap. A fact that differs between sizes or colours is
no gap either: no one text can say them all.

`fact_states` gives the state of each fact, also without a gap: `in_text`, `no_text` (told, and there
is no text yet), `varies`, or one of the three results.

A gap says how many products show the fact. It never gives their value: theirs is no fact of ours.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal

from app.services.market_data.own_product import OwnFact, OwnProduct
from app.services.market_data.own_words import text_says
from app.services.market_data.shown_facts import LABELS, ShownFact

__all__ = ["GAPS", "FactState", "Gap", "fact_states", "gaps", "named"]

FactState = Literal["in_text", "no_text", "varies", "not_in_text", "not_told", "not_applicable"]
GAPS: Final[tuple[FactState, ...]] = ("not_in_text", "not_told", "not_applicable")

NOT_IN_TEXT: Final = "You told us yours, but the listing text does not say it. Add it to the text."
NOT_TOLD: Final = "You did not tell us yours. Add it if you know it."
PARTLY_TOLD: Final = (
    "You told us yours for some sizes or colours only. Add the others if you know them."
)
NOT_CONFIRMED: Final = (
    "Kuinn read yours from a photo, and you did not confirm it yet. Check it on the product."
)
NOT_APPLICABLE: Final = "It does not apply to your product."
_NOT_TOLD: Final[Mapping[str, str]] = MappingProxyType(
    {"missing": NOT_TOLD, "partly": PARTLY_TOLD, "unconfirmed": NOT_CONFIRMED}
)


@dataclass(frozen=True, slots=True)
class Gap:
    shown: ShownFact
    result: FactState
    text: str

    @property
    def name(self) -> str:
        return self.shown.name


def named(fact: str) -> str:
    """The fact inside a sentence: `the fabric`, `GSM`."""
    label = LABELS[fact]
    return label if label.isupper() else f"the {label}"


def _state(fact: str, own: OwnFact, text: str | None) -> FactState:
    if own.state == "not_applicable":
        return "not_applicable"
    if own.state == "varies":
        return "varies"
    if own.state != "told":
        return "not_told"
    if text is None:
        return "no_text"
    said = all(text_says(text, fact, value) for value in own.values)
    return "in_text" if said else "not_in_text"


def fact_states(
    common: Iterable[ShownFact], own: OwnProduct, text: str | None
) -> dict[str, FactState]:
    return {shown.name: _state(shown.name, own.facts[shown.name], text) for shown in common}


def _sentence(shown: ShownFact, result: FactState, own: OwnFact) -> str:
    seen = f"{len(shown.products)} of {shown.of} similar products show {named(shown.name)}."
    if result == "not_told":
        return f"{seen} {_NOT_TOLD[own.state]}"
    return f"{seen} {NOT_IN_TEXT if result == 'not_in_text' else NOT_APPLICABLE}"


def gaps(common: Iterable[ShownFact], own: OwnProduct, text: str | None) -> tuple[Gap, ...]:
    rows = tuple(common)
    states = fact_states(rows, own, text)
    return tuple(
        Gap(shown, states[shown.name], _sentence(shown, states[shown.name], own.facts[shown.name]))
        for shown in rows
        if states[shown.name] in GAPS
    )
