"""What another seller's product title says about the product (V2 week 2 T23): who it is for, its
fit, fabric, sleeve and pattern. No AI call and no marketplace call.

`title_facts(title, brand=None)` reads only what the title says in so many words. When in doubt it
says nothing: a missing fact means "not known", never "different". Rules:

- the brand's name is taken out first (`Cotton King` sells polyester too);
- a value counts only as its whole word or phrase, never as a part of a longer word;
- a word that means something else alone is not used alone: `long`, `short`, `full`, `3/4`,
  `plain`, `regular` need their second word (`full sleeve`, `regular fit`);
- two different values of one fact give none (`Slim Fit and Relaxed Fit`). `printed` steps back
  for a named print (`floral print` is floral), not for a plain or an embroidered piece beside it;
- what follows `with` tells about another piece (`with Plain Palazzo`): it gives no value, and
  still counts as a second value;
- `not` before a value, or `feel`, `look`, `like`, `finish` after a fabric, takes it away;
- a word of a mix or an imitation (`poly`, `blend`, `spandex`, `art`) counts as a second fabric
  that is never named: `Cotton Linen Blend` and `Art Silk` give no fabric, `Cotton Blend` does.

The fit, sleeve and pattern values are `photo_facts.VOCAB`'s, the fabrics the category packs'
(a test holds both true), so a title's fact compares with a seller's own.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from app.services.photo_facts import SYNONYMS, VOCAB, fold

__all__ = ["FABRICS", "TitleFacts", "title_facts"]

# the plain words only: `man`, `lady`, `boy`, `girl` and `baby` also stand in names and colours
# (`Wonder Woman`, `Game Boy`, `baby pink`)
GENDER_WORDS: Final[Mapping[str, str]] = MappingProxyType(
    {
        **dict.fromkeys(("men", "mens", "men's", "gents", "gent's"), "men"),
        **dict.fromkeys(("women", "womens", "women's", "ladies"), "women"),
        **dict.fromkeys(("boys", "boy's"), "boys"),
        **dict.fromkeys(("girls", "girl's"), "girls"),
        "unisex": "unisex",
        **dict.fromkeys(("infant", "newborn"), "baby"),
    }
)
# the packs' `fabric_type` values, folded, without `net`: `net quantity` is on many titles
FABRICS: Final = (
    "chanderi",
    "chiffon",
    "cotton",
    "cotton blend",
    "cotton lycra",
    "crepe",
    "denim",
    "georgette",
    "khadi",
    "linen",
    "modal",
    "muslin",
    "organic cotton",
    "polyester",
    "rayon",
    "satin",
    "silk",
    "velvet",
    "viscose",
    "wool",
)
# single words that mean one thing in a title of clothing; every other single word is left out
SAFE_WORDS: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        "fit": frozenset({"oversized", "oversize"}),
        "sleeve_length": frozenset({"sleeveless"}),
        "pattern": frozenset(
            {
                "solid",
                "printed",
                "floral",
                "striped",
                "checked",
                "geometric",
                "abstract",
                "paisley",
                "embroidered",
                "bandhani",
                "ikat",
            }
        ),
    }
)
PRINTED: Final = "printed"
NAMED_PRINTS: Final = frozenset(
    {
        "floral",
        "geometric",
        "abstract",
        "paisley",
        "polka dot",
        "ethnic motif",
        "animal print",
        "tie and dye",
        "bandhani",
        "ikat",
        "colour block",
    }
)
# beside a fabric these say it is not that fabric alone; none of them is a value of its own
OTHER_FABRIC: Final = "another fabric"
OTHER_FABRIC_WORDS: Final = (
    "poly",
    "art",
    "artificial",
    "faux",
    "imitation",
    "synthetic",
    "nylon",
    "spandex",
    "elastane",
    "lycra",
    "acrylic",
    "organza",
    "tissue",
    "rich",
    "mix",
    "mixed",
    "blend",
    "blended",
)
# the length of trousers too (`Three Quarter Pants`)
NOT_A_SLEEVE: Final = frozenset({"three quarter"})
_NOT_BEFORE: Final = r"(?<!\bnot )(?<!\bno )(?<!\bnon )"
_NOT_REALLY: Final = r"(?! (?:feel|look|like|finish|touch)\b)"
_EDGE: Final = r"[\w']"


@dataclass(frozen=True, slots=True)
class TitleFacts:
    """None: the title does not say it, or says two things. `gsm` (the fabric weight) is never read
    from a title: it comes from the seller's facts and the other products' attributes (`similar`).
    """

    gender: str | None = None
    fit: str | None = None
    fabric: str | None = None
    sleeve: str | None = None
    pattern: str | None = None
    gsm: int | None = None


def _phrases(key: str) -> dict[str, str]:
    """The folded phrases of one `photo_facts` fact that are safe in free text."""
    words = {fold(v): v for v in VOCAB[key]} | {fold(k): v for k, v in SYNONYMS[key].items()}
    safe = SAFE_WORDS[key]
    return {
        phrase: v
        for phrase, v in words.items()
        if (" " in phrase or phrase in safe) and phrase not in NOT_A_SLEEVE
    }


def _pattern(phrases: Mapping[str, str], *, after: str = "") -> re.Pattern[str]:
    """One whole-word alternation, the longest phrase first."""
    longest = sorted(phrases, key=lambda p: (-len(p), p))
    words = "|".join(re.escape(p) for p in longest)
    return re.compile(rf"{_NOT_BEFORE}(?<!{_EDGE})(?:{words})(?!{_EDGE}){after}")


_FABRIC_WORDS: Final = {f: f for f in FABRICS} | dict.fromkeys(OTHER_FABRIC_WORDS, OTHER_FABRIC)
_READERS: Final[Mapping[str, tuple[re.Pattern[str], Mapping[str, str]]]] = MappingProxyType(
    {
        "gender": (_pattern(GENDER_WORDS), GENDER_WORDS),
        "fit": (_pattern(_phrases("fit")), _phrases("fit")),
        "fabric": (_pattern(_FABRIC_WORDS, after=_NOT_REALLY), _FABRIC_WORDS),
        "sleeve": (_pattern(_phrases("sleeve_length")), _phrases("sleeve_length")),
        "pattern": (_pattern(_phrases("pattern")), _phrases("pattern")),
    }
)


def _said(text: str, fact: str) -> set[str]:
    pattern, values = _READERS[fact]
    found = {values[m.group(0)] for m in pattern.finditer(text)}
    if fact == "pattern" and len(found) > 1 and found - {PRINTED} <= NAMED_PRINTS:
        return found - {PRINTED}
    return found


def _text(value: object) -> str:
    return (
        fold(value).replace("\N{RIGHT SINGLE QUOTATION MARK}", "'")
        if isinstance(value, str)
        else ""
    )


def title_facts(title: str | None, brand: str | None = None) -> TitleFacts:
    """The facts `title` states (module docstring). Never raises."""
    text, own = _text(title), _text(brand)
    if own:
        text = re.sub(rf"(?<!{_EDGE}){re.escape(own)}(?!{_EDGE})", " | ", text)
    main = re.split(r"\bwith\b", text, maxsplit=1)[0]
    out: dict[str, str] = {}
    for fact in _READERS:
        first, everywhere = _said(main, fact), _said(text, fact)
        if len(first) == 1 and first == everywhere and OTHER_FABRIC not in first:
            out[fact] = next(iter(first))
    return TitleFacts(
        gender=out.get("gender"),
        fit=out.get("fit"),
        fabric=out.get("fabric"),
        sleeve=out.get("sleeve"),
        pattern=out.get("pattern"),
    )
