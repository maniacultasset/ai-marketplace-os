"""Reading words of clothing in free text, for the counts, gaps and advice of a research (V2 week 2
T22, T24, T30, T32). Pure: the word lists are `photo_facts.VOCAB` and `title_facts`'s.

- `tokens(text)`: the lower-case words of a text; a dash separates (`T-Shirt` is `t`, `shirt`).
- `phrases(tokens)`: the known phrases in them, the longest first (`Half Sleeve`, `navy blue`,
  `cotton`), each with what it means, as (list, value) pairs. A word that means something else alone
  (`half`, `round`, `slim`) is no phrase: it is in `LOOSE`.
- `without_names(tokens, names)`: the tokens with every given brand name taken out (None in its
  place), also when it is written in one word or in two (`RiverTee`, `River Tee`).
- `is_product_word(name)`: a brand name that is itself a plain word of clothing (`Cotton`).
- `single(word)`: one form for one and many (`skirts` is `skirt`).
- `places(tokens, words)`: where the words stand one after the other, and not after a `not`.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from types import MappingProxyType
from typing import Final

from app.services.market_data.title_facts import (
    FABRICS,
    GENDER_WORDS,
    OTHER_FABRIC_WORDS,
    SAFE_WORDS,
)
from app.services.photo_facts import SYNONYMS, VOCAB, fold

__all__ = [
    "FABRIC",
    "GENDER",
    "KIND",
    "LOOSE",
    "NEGATIONS",
    "PHRASES",
    "Meaning",
    "is_product_word",
    "phrases",
    "places",
    "single",
    "spellings",
    "squash",
    "tokens",
    "without_names",
]

Meaning = tuple[str, str]  # the list a word is of, and its value there

FABRIC: Final = "fabric"
GENDER: Final = "gender"
KIND: Final = "kind"
T_SHIRT: Final = "t-shirt"
LISTS: Final = (
    "fit",
    "sleeve_length",
    "neckline",
    "pattern",
    "garment_length",
    "occasion",
    "color",
)
# single words of a list that mean that one thing alone; for a list not named, all of them do
SAFE_ALONE: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {
        **SAFE_WORDS,
        "neckline": frozenset({"vneck"}),
        "garment_length": frozenset({"crop", "cropped"}),
        "occasion": frozenset({"casual", "formal", "party", "festive", "wedding", "lounge"}),
    }
)
# what a fabric is mixed with or imitates: known words, and only some of them name a fabric
NOT_A_NAME: Final = frozenset(
    {
        "art",
        "artificial",
        "faux",
        "imitation",
        "synthetic",
        "tissue",
        "rich",
        "mix",
        "mixed",
        "blend",
        "blended",
    }
)
NOT_ALONE: Final = frozenset({"multi"})
NEGATIONS: Final = frozenset({"not", "no", "non", "without"})
NAME_WORDS_MAX: Final = 6
MANY_FROM: Final = 3  # `gas` stays `gas`
NOT_MANY: Final = frozenset({"shorts"})  # `short` is another word
# how much longer a text may be in its folded form
FOLD_ROOM: Final = 200
# one read asks for the words of the same texts many times: each is folded once
TEXTS_KEPT: Final = 256
WORDS_KEPT: Final = 2048

_WORD: Final = re.compile(r"[^\W_]+(?:'[^\W_]+)*")


@lru_cache(maxsize=TEXTS_KEPT)
def _tokens(text: str) -> tuple[str, ...]:
    folded = fold(text)[: len(text) + FOLD_ROOM]
    return tuple(_WORD.findall(folded.replace("\N{RIGHT SINGLE QUOTATION MARK}", "'")))


def tokens(text: object) -> list[str]:
    return list(_tokens(text)) if isinstance(text, str) else []


def single(word: str) -> str:
    """One form for one and many: `tee` for `tees`."""
    many = len(word) > MANY_FROM and word.endswith("s") and not word.endswith(("ss", "us", "is"))
    return word[:-1] if many and word not in NOT_MANY else word


def _entries() -> Iterable[tuple[tuple[str, ...], Meaning]]:
    for key in LISTS:
        safe = SAFE_ALONE.get(key)
        for text, value in [*((v, v) for v in VOCAB[key]), *SYNONYMS.get(key, {}).items()]:
            words = tuple(tokens(text))
            alone = len(words) > 1 or (
                (safe is None or words[0] in safe) and words[0] not in NOT_ALONE
            )
            if alone:
                yield words, (key, value)
    for fabric in FABRICS:
        yield tuple(tokens(fabric)), (FABRIC, fabric)
    for word in OTHER_FABRIC_WORDS:
        if word not in NOT_A_NAME:
            yield (word,), (FABRIC, word)
    for word, gender in GENDER_WORDS.items():
        yield tuple(tokens(word)), (GENDER, gender)
    for words in (("t", "shirt"), ("t", "shirts"), ("tshirt",), ("tshirts",), ("tee",), ("tees",)):
        yield words, (KIND, T_SHIRT)


def _table() -> Mapping[tuple[str, ...], tuple[Meaning, ...]]:
    found: dict[tuple[str, ...], dict[Meaning, None]] = {}
    for words, meaning in _entries():
        found.setdefault(words, {})[meaning] = None
    return MappingProxyType({words: tuple(means) for words, means in found.items()})


PHRASES: Final = _table()
_LONGEST: Final = max(len(words) for words in PHRASES)


def _loose() -> frozenset[str]:
    parts = {word for words in PHRASES if len(words) > 1 for word in words}
    singles = {
        words[0]
        for key in LISTS
        for text in (*VOCAB[key], *SYNONYMS.get(key, {}))
        if len(words := tokens(text)) == 1
    }
    return frozenset(w for w in parts | singles | NOT_A_NAME if (w,) not in PHRASES)


# words that say nothing sure alone: they are a part of a phrase, or loose spellings of one
LOOSE: Final = _loose()


def phrases(words: Sequence[str | None]) -> list[tuple[int, int, tuple[Meaning, ...]]]:
    """(start, end, meanings) of each known phrase, the longest at each place, none twice."""
    found = []
    at = 0
    while at < len(words):
        for length in range(min(_LONGEST, len(words) - at), 0, -1):
            part = words[at : at + length]
            means = PHRASES.get(tuple(w for w in part if w is not None))
            if means is not None and None not in part:
                found.append((at, at + length, means))
                at += length
                break
        else:
            at += 1
    return found


def spellings(key: str, value: str) -> set[tuple[str, ...]]:
    """Every way the lists write `value` of `key`, the loose ones too."""
    texts = [value, *(text for text, v in SYNONYMS.get(key, {}).items() if v == value)]
    return {tuple(tokens(text)) for text in texts}


def places(words: Sequence[str], wanted: Sequence[str]) -> list[int]:
    size = len(wanted)
    return [
        at
        for at in range(len(words) - size + 1)
        if size
        and list(words[at : at + size]) == list(wanted)
        and (at == 0 or words[at - 1] not in NEGATIONS)
    ]


# ---- brand names ----


@lru_cache(maxsize=WORDS_KEPT)
def squash(name: str) -> str:
    """The letters and digits of a name alone, so that two ways to write it are one."""
    return "".join(ch for ch in fold(name) if ch.isalnum())


def without_names(words: Sequence[str], names: Iterable[str]) -> list[str | None]:
    wanted = {key for name in names if (key := squash(name))}
    out: list[str | None] = list(words)
    for at in range(len(words)):
        for length in range(min(NAME_WORDS_MAX, len(words) - at), 0, -1):
            said = "".join(squash(w) for w in words[at : at + length])
            if said in wanted or (words[at + length - 1].endswith("'s") and said[:-1] in wanted):
                out[at : at + length] = [None] * length
                break
    return out


def is_product_word(name: str) -> bool:
    """Every word of `name` is a known word of clothing."""
    words = tokens(name)
    known = {at for start, end, _ in phrases(words) for at in range(start, end)}
    return bool(words) and all(at in known or w in LOOSE for at, w in enumerate(words))
