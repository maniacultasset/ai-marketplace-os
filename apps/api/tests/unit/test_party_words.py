"""The party strings and private values taken out of a marketplace text: only the strings the
text holds are read, and the text left is the same as with all of them."""

from __future__ import annotations

import importlib
import re
from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters import party_text
from app.adapters.base import issue_text, party_patterns, party_secrets
from app.adapters.error_map import scrub
from app.adapters.party_text import PartySecrets
from app.core import text
from app.core.redaction import REDACTED
from app.core.text import fold_case
from app.services.resolution import diagnosis
from hypothesis import given
from hypothesis import strategies as st

_sre: Any = importlib.import_module("_sre")
_casefix: Any = importlib.import_module("re._casefix")

MARK = party_text._IOTA_BELOW
ADDRESS = ", ".join(f"Unit {n} Lane {n}" for n in range(1, 25))


def _parties(*addresses: str, name: str = "Test Mills") -> PartySecrets:
    listing: Any = SimpleNamespace(
        unit_facts={
            place: SimpleNamespace(manufacturer_name=name, manufacturer_address=address)
            for place, address in enumerate(addresses)
        }
    )
    return party_secrets(listing)


def _with_every_matcher(raw: str, parties: Iterable[str]) -> str:
    for pattern in party_patterns(parties):
        raw = pattern.sub(REDACTED, raw)
    return raw


def _with_every_string(raw: str, strings: Iterable[str]) -> str:
    for string in strings:
        raw = raw.replace(string, REDACTED) if string else raw
    return raw


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The sources of the matchers built while the test runs."""
    sources: list[str] = []

    def compile_(source: str, flags: int = 0) -> re.Pattern[str]:
        sources.append(source)
        return re.compile(source, flags)

    counting = SimpleNamespace(compile=compile_, escape=re.escape, IGNORECASE=re.IGNORECASE)
    monkeypatch.setattr(party_text, "re", counting)
    monkeypatch.setattr(diagnosis, "re", counting)
    return sources


def test_fold_case_agrees_with_the_regex_engine() -> None:
    """Every letter IGNORECASE reads as another one folds to the same text, and is a word
    character when the other is (one mark is not: `party_text._IOTA_BELOW`). `one_case` gives
    them one letter, and no other letter gets it."""
    same: dict[int, set[int]] = {}
    for point in range(0x110000):
        lower = _sre.unicode_tolower(point)
        if lower != point:
            same.setdefault(lower, {lower}).add(point)
    mixed: set[str] = set()
    groups: dict[str, set[str]] = {}
    table = text._OneCase()  # the table of `one_case`, not kept
    for lower in {*same, *_casefix._EXTRA_CASES}:
        alike = (lower, *_casefix._EXTRA_CASES.get(lower, ()))
        letters = {chr(point) for other in alike for point in same.get(other, {other})}
        assert len({fold_case(letter) for letter in letters}) == 1, letters
        groups.update(dict.fromkeys(letters, letters))
        marks = {letter for letter in letters if not party_text._WORD.match(letter)}
        if marks != letters:
            mixed |= marks
    assert mixed == {party_text._IOTA_BELOW}
    read: dict[str, set[str]] = {}
    for letter in map(chr, range(0x110000)):
        one = letter.translate(table)
        table.clear()
        assert len(one) == 1
        if one != letter:
            read.setdefault(one, {one}).add(letter)
    assert all(groups[letter] == letters for letters in read.values() for letter in letters)
    assert set().union(*read.values()) == {k for k, letters in groups.items() if len(letters) > 1}


def test_issue_text_builds_a_matcher_for_words_in_the_text(built: list[str]) -> None:
    parties = _parties(ADDRESS)
    assert len(parties) > 250
    assert issue_text("The value is not valid.", [], {}, parties) == "The value is not valid."
    assert built == []
    text = issue_text(f"'{ADDRESS.upper()}' and unit-7 / LANE 7 are not valid.", [], {}, parties)
    assert text == f"'{REDACTED}' and {REDACTED} are not valid."
    assert len(built) < 5


@pytest.mark.parametrize("mark", ["", f" {MARK}"])
def test_issue_text_reads_the_parts_of_each_address(
    mark: str, built: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run of address parts is read only while the shorter run is in the text, for every
    address and with any mark in the text."""
    parties = _parties(*(f"{ADDRESS}, Gate {n}" for n in range(1, 9)))
    read: list[str] = []
    holds = party_text._Loose.holds

    def counted(text: party_text._Loose, phrase: str) -> bool:
        read.append(phrase)
        return holds(text, phrase)

    monkeypatch.setattr(party_text._Loose, "holds", counted)
    raw = f"The value{mark} is not valid."
    assert issue_text(raw, [], {}, parties) == raw
    assert len(read) <= 8 * (len(ADDRESS.split(", ")) + 4)
    raw = f"'{ADDRESS.upper()}' and gate-3{mark} are not valid."
    assert issue_text(raw, [], {}, parties) == f"'{REDACTED}' and {REDACTED}{mark} are not valid."
    assert len(built) <= 2
    assert "_strings" not in vars(parties)  # the whole list was never written out


def test_redact_builds_a_matcher_for_values_in_the_text(built: list[str]) -> None:
    secrets = [(value, "{value}") for value in _parties(ADDRESS)]
    assert diagnosis.redact("The size is not valid.", secrets) == "The size is not valid."
    out = diagnosis.DiagnosisOut(
        plain_cause="The size is not valid.",
        suggested_fix="Choose a size from the list.",
        lane_class="seller",
    )
    values = diagnosis.secret_values(secrets)
    kept = diagnosis.check(out, field_index=frozenset(), critical_keys=frozenset(), secrets=values)
    assert isinstance(kept, diagnosis.Proposed)
    assert built == []
    assert diagnosis.redact("UNIT 7 LANE 7 is not valid.", secrets) == "{value} is not valid."
    assert len(built) == 1


@pytest.mark.parametrize(
    ("party", "raw"),
    [
        ("1 Mill Road, Surat", "at 1_MILL-road;  surat."),
        ("1 Mill Road, Surat", "at 21 Mill Road / Surati"),
        ("İzmir Sokak", "near izmir SOKAK"),
        ("\u0131s\u0131 yolu", "near ISI YOLU"),
        ("Kesar Road", "near \u212aESAR road"),
        ("\u1fb3 \u03b9 road", "near \u03b1\u0345 \u0345 ROAD"),
        ("Straße 5", "near STRASSE 5, STRAẞE 5"),
        ("मिल रोड", "मिल - रोड पर"),
        ("\u03b9, \u03b9, \u03b9 road", f"{MARK * 4} road, {MARK} \u03b9{MARK}"),
        ("Redacted Mill, Acted", "redacted mill, reacted"),
        ("Surat, Redacted, Surat", "surat / surat surat"),
    ],
)
def test_the_text_left_is_the_same(party: str, raw: str) -> None:
    parties = _parties(party)
    assert issue_text(raw, [], {}, parties) == _with_every_matcher(raw, parties)


_words = st.sampled_from(
    [
        "Mill",
        "ROAD",
        "surat",
        "1",
        "22",
        "Σας",
        "İ",
        "\u0131",
        "\u017f",
        "\u212a",
        "ß",
        "\u03b9",
        "\u0345",
        "a",
        "मि",
        "Redacted",
    ]
)
_gaps = st.sampled_from([" ", ", ", ",", "_", "-", " / ", "\n", "\u0345"])


@st.composite
def _phrases(draw: st.DrawFn) -> str:
    return "".join(w + g for w, g in draw(st.lists(st.tuples(_words, _gaps), max_size=9)))


@given(address=_phrases(), name=_phrases(), before=_phrases(), after=_phrases())
def test_any_text_left_is_the_same(address: str, name: str, before: str, after: str) -> None:
    parties = _parties(address, f"{address}, {before}", name=name)
    around = parties.between(first=[before], last=[after])
    for raw in (before, f"{before}{address.swapcase()}{after}", f"{name.upper()} {after}"):
        assert issue_text(raw, [], {}, parties) == _with_every_matcher(raw, parties)
        assert scrub(raw, parties) == scrub(_with_every_string(raw, parties))
        assert scrub(raw, around) == scrub(_with_every_string(raw, [before, *parties, after]))
