"""What the seller told Kuinn about a product, for the gaps, words and brief of a research (V2 week
2 T24, T30, T32). Pure.

`own_product(facts, saved_at=, sizes=, applies=)` gives an `OwnProduct`. For each fact of
`shown_facts.FACTS` it holds an `OwnFact`:

- `told`: the seller gave it; `values` are the seller's own words (GSM with its unit), `at` the time
  the fact was saved, else `saved_at`, the product's last change (never newer than the fact shows);
- `varies`: every size or colour has it and they differ, so no one value is the product's;
- `partly`: some sizes or colours have it and some do not;
- `unconfirmed`: only a value the AI read from the photos, which the seller has not confirmed;
- `not_applicable`: the seller wrote so, or the category does not take the fact (`applies`: the
  attribute keys of its Amazon template; None: not known, and then nothing is ruled out). No
  template lists GSM: it applies where the fabric does;
- `missing`: none of these.

A fact can sit under more than one key (`KEYS`): the first one with a value counts, so a seller who
gave the fibres has told the fabric.

`sizes` are the live sizes and colours of a style (its product rows), used only for what the style
itself does not say.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Any, Final, Literal

from app.adapters.market import TEXT_MAX, TITLE_MAX, clean_market_text
from app.core.category_registry import registry, row
from app.core.resolved_facts import ProductFacts, ResolvedFact, is_unconfirmed_ai
from app.services.market_data.fact_words import plain_words
from app.services.market_data.product_words import GENDER, phrases, tokens
from app.services.market_data.shown_facts import FACTS
from app.services.market_data.similar import gsm_number

__all__ = ["OwnFact", "OwnProduct", "OwnState", "own_product"]

OwnState = Literal["told", "varies", "partly", "unconfirmed", "not_applicable", "missing"]

KEYS: Final[Mapping[str, tuple[str, ...]]] = MappingProxyType(
    {
        "fit": ("fit",),
        "fabric": ("fabric_type", "fiber_composition"),
        "sleeve": ("sleeve_length", "sleeve_type"),
        "pattern": ("pattern", "print_type"),
        "gsm": ("gsm",),
        "neck": ("neckline", "collar_type"),
        "color": ("color",),
    }
)
# the keys whose words describe the product to a buyer, beside the facts above
DESCRIBING: Final = (
    "occasion",
    "garment_length",
    "season",
    "stretch",
    "weave_finish",
    "construction",
    "silhouette",
    "style",
    "kurta_type",
    "dress_type",
    "closure",
    "waist_style",
    "rise",
    "leg_style",
    "wash",
    "hem",
    "cuff_type",
    "embroidery",
)
NOT_FOR_IT: Final = frozenset({"n/a", "na", "not applicable"})
NOTHING: Final = frozenset({"none", "nil", "null", "-"})
COLOUR_KEY: Final = "color"


@dataclass(frozen=True, slots=True)
class OwnFact:
    state: OwnState
    values: tuple[str, ...] = ()
    at: datetime | None = None


MISSING: Final = OwnFact("missing")


@dataclass(frozen=True, slots=True)
class OwnProduct:
    facts: Mapping[str, OwnFact]
    gender: str | None = None
    kind: tuple[str, ...] = ()  # what it is: the seller's words and the category's name
    describing: Mapping[str, str] = field(default_factory=dict)
    brand: str | None = None


def _time(value: str | None) -> datetime | None:
    try:
        at = datetime.fromisoformat(value) if value else None
    except ValueError:
        return None
    return at if at is not None and at.utcoffset() is not None else None


def _fibres(value: Sequence[Any]) -> str | None:
    rows = [r for r in value if isinstance(r, Mapping) and isinstance(r.get("fibre"), str)]
    said = [" ".join(f"{r.get('percent', '')}% {r['fibre']}".lstrip("% ").split()) for r in rows]
    return ", ".join(said) or None


def _short(value: object, cap: int) -> str | None:
    """The seller's text at a length the comparison works with, in both of its written forms."""
    if isinstance(value, str):
        value = " ".join(value.split())  # a line break parts two words
    text = clean_market_text(value, cap)
    plain = unicodedata.normalize("NFKC", text or "")
    return text if len(plain) <= 2 * cap else clean_market_text(plain, cap)


def _said(fact: str, value: object) -> str | None:
    """The seller's value as a short text, or None when it says nothing."""
    if fact == "gsm" and (weight := gsm_number(value)) is not None:
        return f"{weight} GSM"
    text = _fibres(value) if isinstance(value, list) else value
    return _short(text, TEXT_MAX)


def _one(attributes: Mapping[str, ResolvedFact], fact: str, saved_at: datetime) -> OwnFact:
    state: OwnState = "missing"
    for key in KEYS[fact]:
        found = attributes.get(key)
        said = None if found is None else _said(fact, found.resolved)
        if found is None or said is None or said.casefold() in NOTHING:
            continue
        if is_unconfirmed_ai(found):
            state = "unconfirmed" if state == "missing" else state
        elif said.casefold() in NOT_FOR_IT:
            state = "not_applicable"
        else:
            return OwnFact("told", (said,), _time(found.updated_at) or saved_at)
    return OwnFact(state)


def _attributes(size: Any) -> dict[str, ResolvedFact]:
    """A size's or colour's own facts; its colour is also one of its two axes."""
    found = {
        key: ResolvedFact.model_validate({**fact, "key": key})
        for key, fact in (size.attributes or {}).items()
        if isinstance(fact, Mapping)
    }
    colour = (size.variant_attributes or {}).get(COLOUR_KEY)
    if colour and COLOUR_KEY not in found:
        found[COLOUR_KEY] = ResolvedFact(key=COLOUR_KEY, value=colour)
    return found


def _family(own: OwnFact, sizes: Sequence[OwnFact]) -> OwnFact:
    """The style's fact, else what its sizes and colours say together."""
    told = [size for size in sizes if size.state == "told"]
    if own.state in ("told", "not_applicable") or not told:
        return own
    if len(told) < len(sizes):
        return OwnFact("partly")
    values = {value.casefold(): value for size in told for value in size.values}
    at = max(size.at for size in told if size.at is not None)
    return OwnFact("told" if len(values) == 1 else "varies", tuple(values.values()), at)


def _applies(fact: str, applies: AbstractSet[str] | None) -> bool:
    keys = KEYS["fabric"] if fact == "gsm" else KEYS[fact]
    return applies is None or any(key in applies for key in keys)


def _gender(facts: ProductFacts) -> str | None:
    if is_unconfirmed_ai(facts.provenance.get("gender")):
        return None
    words = tokens(plain_words(facts.identity.gender))
    said = {value for _, _, means in phrases(words) for key, value in means if key == GENDER}
    return said.pop() if len(said) == 1 else None


def _kind(facts: ProductFacts) -> tuple[str, ...]:
    category = row(registry(), facts.classification.category)
    said = [facts.classification.sub_category, category.label if category else None]
    if not is_unconfirmed_ai(facts.provenance.get("product_type")):
        said.insert(0, facts.identity.product_type)
    return tuple(text for text in said if text)


def own_product(
    facts: ProductFacts,
    *,
    saved_at: datetime,
    sizes: Iterable[Any] = (),
    applies: AbstractSet[str] | None = None,
) -> OwnProduct:
    """What the seller told about the product (module docstring)."""
    children = [(_attributes(size), size.updated_at) for size in sizes]
    found: dict[str, OwnFact] = {}
    for fact in FACTS:
        own = _one(facts.attributes, fact, saved_at)
        own = _family(own, [_one(says, fact, at) for says, at in children])
        if own.state in ("missing", "unconfirmed") and not _applies(fact, applies):
            own = OwnFact("not_applicable")
        found[fact] = own
    describing = {}
    for key in DESCRIBING:
        value = facts.attributes.get(key)
        if value is None or is_unconfirmed_ai(value):
            continue
        if (text := _short(value.resolved, TITLE_MAX)) is not None:
            describing[key] = text
    return OwnProduct(
        facts=MappingProxyType(found),
        gender=_gender(facts),
        kind=_kind(facts),
        describing=MappingProxyType(describing),
        brand=facts.identity.brand_name,
    )
