"""The party strings and private values taken out of a marketplace text: a matcher is built only
for a string whose words the text holds, and the text left is the same as with all of them."""

from __future__ import annotations

import importlib
import re
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters import base
from app.adapters.base import issue_text, party_patterns, party_secrets
from app.core.redaction import REDACTED
from app.core.text import fold_case
from app.services.resolution import diagnosis
from hypothesis import given
from hypothesis import strategies as st

_sre: Any = importlib.import_module("_sre")
_casefix: Any = importlib.import_module("re._casefix")

ADDRESS = ", ".join(f"Unit {n} Lane {n}" for n in range(1, 25))


def _parties(address: str, name: str = "Test Mills") -> tuple[str, ...]:
    facts = SimpleNamespace(manufacturer_name=name, manufacturer_address=address)
    listing: Any = SimpleNamespace(unit_facts={"item": facts})
    return party_secrets(listing)


def _with_every_matcher(raw: str, parties: tuple[str, ...]) -> str:
    for pattern in party_patterns(parties):
        raw = pattern.sub(REDACTED, raw)
    return raw


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The sources of the matchers built while the test runs."""
    sources: list[str] = []

    def compile_(source: str, flags: int = 0) -> re.Pattern[str]:
        sources.append(source)
        return re.compile(source, flags)

    counting = SimpleNamespace(compile=compile_, escape=re.escape, IGNORECASE=re.IGNORECASE)
    monkeypatch.setattr(base, "re", counting)
    monkeypatch.setattr(diagnosis, "re", counting)
    return sources


def test_fold_case_agrees_with_the_regex_engine() -> None:
    """Every letter IGNORECASE reads as another one folds to the same text, and is a word
    character when the other is (one mark is not: `base._IOTA_BELOW`)."""
    same: dict[int, set[int]] = {}
    for point in range(0x110000):
        lower = _sre.unicode_tolower(point)
        if lower != point:
            same.setdefault(lower, {lower}).add(point)
    mixed: set[str] = set()
    for lower in {*same, *_casefix._EXTRA_CASES}:
        alike = (lower, *_casefix._EXTRA_CASES.get(lower, ()))
        letters = {chr(point) for other in alike for point in same.get(other, {other})}
        assert len({fold_case(letter) for letter in letters}) == 1, letters
        marks = {letter for letter in letters if not base._WORD.match(letter)}
        if marks != letters:
            mixed |= marks
    assert mixed == {base._IOTA_BELOW}


def test_issue_text_builds_a_matcher_for_words_in_the_text(built: list[str]) -> None:
    parties = _parties(ADDRESS)
    assert len(parties) > 250
    assert issue_text("The value is not valid.", [], {}, parties) == "The value is not valid."
    assert built == []
    text = issue_text(f"'{ADDRESS.upper()}' and unit-7 / LANE 7 are not valid.", [], {}, parties)
    assert text == f"'{REDACTED}' and {REDACTED} are not valid."
    assert len(built) < 5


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
    ]
)
_gaps = st.sampled_from([" ", ", ", ",", "_", "-", " / ", "\n", "\u0345"])


@st.composite
def _phrases(draw: st.DrawFn) -> str:
    return "".join(w + g for w, g in draw(st.lists(st.tuples(_words, _gaps), max_size=9)))


@given(address=_phrases(), name=_phrases(), before=_phrases(), after=_phrases())
def test_any_text_left_is_the_same(address: str, name: str, before: str, after: str) -> None:
    parties = _parties(address, name)
    for raw in (before, f"{before}{address.swapcase()}{after}", f"{name.upper()} {after}"):
        assert issue_text(raw, [], {}, parties) == _with_every_matcher(raw, parties)
