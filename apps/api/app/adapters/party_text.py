"""The manufacturer strings of a listing, taken out of a marketplace text (SI2, DPDP).

`PartySecrets` stands for a sorted list of strings: names, addresses, and every run of
consecutive address parts. The text left is the one that list gives when each string is replaced
in turn, longest first. The address parts are walked instead: a longer run is only read when the
shorter one is in the text. After each change the text is read again, so a string that the mark
`REDACTED` itself brings in is found too.
"""

from __future__ import annotations

import functools
import re
from bisect import bisect_right
from collections.abc import Callable, Collection, Iterable, Iterator
from typing import Final

from app.core.redaction import REDACTED
from app.core.text import one_case

PART_MIN: Final = 4  # shorter address parts ("IN", "GJ") would redact unrelated text
_ADDRESS_SPLIT: Final = re.compile(r"\s*[,\n]\s*")
_WORD: Final = re.compile(r"[^\W_]+")
_IOTA: Final = "\u03b9"
_IOTA_BELOW: Final = "\u0345"  # not a word character, and in another case the letter iota

_Key = tuple[int, str]  # the order of the list: longest first, then by text


@functools.lru_cache(maxsize=64)
def loose_patterns(parties: tuple[str, ...]) -> tuple[re.Pattern[str], ...]:
    out: list[re.Pattern[str]] = []
    for party in parties:
        words = _WORD.findall(party)
        if words and len(party) >= PART_MIN:
            out.append(re.compile(r"[\W_]+".join(map(re.escape, words)), re.IGNORECASE))
    return tuple(out)


def _phrase(party: str) -> str:
    """The words of one string as its loose matcher reads them; empty when it has none."""
    return one_case(" ".join(_WORD.findall(party))) if len(party) >= PART_MIN else ""


class _Exact:
    """A text read for exact strings."""

    def __init__(self, text: str) -> None:
        self.text = text

    def holds(self, phrase: str) -> bool:
        return phrase in self.text

    def without(self, party: str, phrase: str) -> str:
        return self.text.replace(party, REDACTED)


class _Loose:
    """A text read as the loose matchers read it: words in any case, joined by anything that is
    not a letter or a digit. `_IOTA_BELOW` in the text can be either, so a phrase with an iota is
    then looked for place by place."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.said = one_case(" ".join(_WORD.findall(text)))
        self.marked = _IOTA_BELOW in text
        if self.marked:
            self.letters = one_case(text)  # one for one with `text`
            self.gaps = 0  # one bit for each character that is not a letter or a digit
            self.gap_end = list(range(len(text) + 1))
            for at in range(len(text) - 1, -1, -1):
                if not _WORD.match(text, at):
                    self.gap_end[at] = self.gap_end[at + 1]
                    self.gaps |= 1 << at
            self.places: dict[str, list[int]] = {}
            self.place_bits: dict[str, int] = {}

    def holds(self, phrase: str) -> bool:
        if not self.marked or _IOTA not in phrase:
            return phrase in self.said
        first, *rest = phrase.split(" ")
        ends = self._bits(first) << len(first)
        for word in rest:
            if not ends:
                return False
            # each gap filled from the first end in it, then one step on: where a word can start
            at = ends & self.gaps
            filled = (((at + self.gaps) ^ self.gaps) | at) & self.gaps
            ends = ((filled << 1) & self._bits(word)) << len(word)
        return bool(ends)

    def without(self, party: str, phrase: str) -> str:
        if not self.marked or _IOTA not in phrase:
            (pattern,) = loose_patterns((party,))
            return pattern.sub(REDACTED, self.text)
        out: list[str] = []
        done = 0
        for start, end in sorted(self._spans(phrase).items()):
            if start >= done:
                out += (self.text[done:start], REDACTED)
                done = end
        return "".join(out) + self.text[done:]

    def _bits(self, word: str) -> int:
        if word not in self.place_bits:
            self.place_bits[word] = sum(1 << at for at in self._found(word))
        return self.place_bits[word]

    def _found(self, word: str) -> list[int]:
        if word not in self.places:
            at, found = self.letters.find(word), []
            while at >= 0:
                found.append(at)
                at = self.letters.find(word, at + 1)
            self.places[word] = found
        return self.places[word]

    def _spans(self, phrase: str) -> dict[int, int]:
        """Where the phrase starts -> where the loose matcher ends from there. Read from the last
        word back; each gap is the longest one the rest can follow, as the matcher picks it."""
        *before, last = phrase.split(" ")
        spans = {start: start + len(last) for start in self._found(last)}
        for word in reversed(before):
            follow = sorted(spans)
            joined: dict[int, int] = {}
            for start in self._found(word) if follow else ():
                end = start + len(word)
                nearest = bisect_right(follow, self.gap_end[end]) - 1
                if nearest >= 0 and follow[nearest] > end:
                    joined[start] = spans[follow[nearest]]
            spans = joined
        return spans


class _Party:
    """One manufacturer: its whole strings, and its address parts in order."""

    def __init__(self, name: str, address: str) -> None:
        both = f"{name}, {address}" if name and address else ""
        self.whole = tuple(s for s in dict.fromkeys((both, address, name)) if s)
        self.whole_phrases = tuple(map(_phrase, self.whole))
        parts = [p for p in _ADDRESS_SPLIT.split(address) if p]
        self.line = ", ".join(parts)
        self.starts: list[int] = []
        self.ends: list[int] = []
        words: list[str] = []
        self.first_word = [0]
        at = 0
        for part in parts:
            self.starts.append(at)
            self.ends.append(at + len(part))
            at += len(part) + 2
            words += map(one_case, _WORD.findall(part))
            self.first_word.append(len(words))
        self.words = " ".join(words)
        self.word_starts = [0]
        for word in words:
            self.word_starts.append(self.word_starts[-1] + len(word) + 1)

    def run(self, first: int, last: int) -> str:
        return self.line[self.starts[first] : self.ends[last]]

    def run_phrase(self, first: int, last: int) -> str:
        start, end = self.first_word[first], self.first_word[last + 1]
        return self.words[self.word_starts[start] : max(self.word_starts[end] - 1, 0)]

    def strings(self) -> Iterator[str]:
        yield from self.whole
        for first in range(len(self.starts)):
            for last in range(first, len(self.starts)):
                run = self.run(first, last)
                if len(run) >= PART_MIN:
                    yield run

    def next_in(self, text: _Exact | _Loose, after: _Key | None) -> tuple[_Key, str] | None:
        """The first string after `after` that is in the text, with its phrase."""
        loose = isinstance(text, _Loose)
        best: tuple[_Key, str] | None = None
        for party, phrase in zip(
            self.whole, self.whole_phrases if loose else self.whole, strict=True
        ):
            key = (-len(party), party)
            if phrase and (after is None or key > after) and (best is None or key < best[0]):
                best = (key, phrase) if text.holds(phrase) else best
        phrase_of: Callable[[int, int], str] = self.run_phrase if loose else self.run
        held = 0  # the parts before `held` that follow `first` are in the text as one run
        for first in range(len(self.starts)):
            held = max(held, first)
            while held < len(self.starts):
                phrase = phrase_of(first, held)
                if phrase and not text.holds(phrase):
                    break
                held += 1
            last = held - 1
            if after is not None:
                last = min(last, bisect_right(self.ends, self.starts[first] - after[0]) - 1)
                if last >= first and (-len(run := self.run(first, last)), run) <= after:
                    last -= 1
            if last < first or self.ends[last] - self.starts[first] < PART_MIN:
                continue
            run = self.run(first, last)
            key = (-len(run), run)
            if (best is None or key < best[0]) and (phrase := phrase_of(first, last)):
                best = (key, phrase)
        return best


class PartySecrets(Collection[str]):
    """The strings of `party_secrets`, longest first, between the strings of `first` and `last`
    in their own order."""

    def __init__(
        self,
        parties: Iterable[tuple[str, str]],
        *,
        first: Iterable[str] = (),
        last: Iterable[str] = (),
    ) -> None:
        self._parties = tuple(_Party(*party) for party in dict.fromkeys(parties))
        self._first = tuple(first)
        self._last = tuple(last)

    def between(self, first: Iterable[str] = (), last: Iterable[str] = ()) -> PartySecrets:
        """The same manufacturer strings with other strings around them."""
        other = PartySecrets((), first=first, last=last)
        other._parties = self._parties
        return other

    @functools.cached_property
    def _strings(self) -> tuple[str, ...]:
        found = {s for party in self._parties for s in party.strings()}
        return (*self._first, *sorted(found, key=lambda s: (-len(s), s)), *self._last)

    def __iter__(self) -> Iterator[str]:
        return iter(self._strings)

    def __len__(self) -> int:
        return len(self._strings)

    def __contains__(self, value: object) -> bool:
        return value in self._strings

    def without(self, text: str) -> str:
        """`text` with every exact copy of each string redacted."""
        return self._replaced(text, _Exact)

    def without_loose(self, text: str) -> str:
        """`text` with every loose echo (`party_patterns`) of each string redacted."""
        return self._replaced(text, _Loose)

    def _replaced(self, text: str, reader: type[_Exact] | type[_Loose]) -> str:
        read = self._each(reader(text), self._first)
        after: _Key | None = None
        while found := [n for p in self._parties if (n := p.next_in(read, after)) is not None]:
            after, phrase = min(found)
            read = reader(read.without(after[1], phrase))
        return self._each(read, self._last).text

    @staticmethod
    def _each(read: _Exact | _Loose, strings: Iterable[str]) -> _Exact | _Loose:
        for party in strings:
            phrase = _phrase(party) if isinstance(read, _Loose) else party
            if phrase and read.holds(phrase):
                read = type(read)(read.without(party, phrase))
        return read
