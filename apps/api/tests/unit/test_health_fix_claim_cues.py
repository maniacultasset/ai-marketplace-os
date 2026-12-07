"""v2-5 B10 claim check (tester, round 3): ordinary words never state a weak size or country
code, a cue does, a field label is not a value, over the real seed vocabulary."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from app.services.listing_health.fix_routes import unbacked_claims
from hypothesis import given, settings
from hypothesis import strategies as st

_SEED = Path(__file__).resolve().parents[2] / "app/db/seed_data/platform_templates.json"
_CRITICAL = ("country_of_origin", "fabric_type", "size")
_FIELDS = frozenset({*_CRITICAL, "net_quantity", "size_measurements"})


def _vocabulary() -> dict[str, tuple[str, ...]]:
    out: dict[str, set[str]] = {key: set() for key in _CRITICAL}
    for row in json.loads(_SEED.read_text(encoding="utf-8")):
        for key, spec in row["template"]["specs"].items():
            if key in out:
                out[key] |= {str(v) for v in spec.get("allowed_values") or ()}
    return {key: tuple(sorted(values)) for key, values in out.items()}


_VOCAB = _vocabulary()


def _claim(text: object, backed: frozenset[str] = frozenset()) -> str | None:
    return unbacked_claims(lambda _p: text, _VOCAB, backed, fields=_FIELDS)("content.title")


@pytest.mark.parametrize(
    "text",
    [
        "Kuinn Women's Rayon Kurta",
        "Men's kurta, it fits us all, step in",
        ["Kid's kurta", "Soft on skin, easy to slip in"],
        "Net Quantity: 1 N",
        "Women's Kurta 100% pure",
        "",
        None,
    ],
)
def test_ordinary_words_state_no_weak_value(text: object) -> None:
    assert _claim(text, frozenset({"fabric_type"})) is None


@pytest.mark.parametrize(
    ("text", "key"),
    [
        ("Kurta Size: XL", "size"),
        ("Available in sizes 26 to 44", "size"),
        ("Country of Origin: IN", "country_of_origin"),
        ("Made in IT", "country_of_origin"),
        ("Pure Cotton kurta", "fabric_type"),
        ("Net dupatta, Net Quantity 1", "fabric_type"),
    ],
)
def test_a_cue_or_a_strong_value_is_a_claim(text: str, key: str) -> None:
    assert _claim(text) == key


def test_a_backed_key_is_never_claimed() -> None:
    assert _claim("Size: XL, Made in IT, Cotton", frozenset(_CRITICAL)) is None


_PLAIN = st.sampled_from(
    ["kurta", "women's", "men's", "soft", "it", "us", "in", "s", "m", "l", "is", "fits", "and"]
)


@settings(max_examples=200, deadline=None)
@given(st.lists(_PLAIN, max_size=20))
def test_property_no_cue_no_strong_value_no_claim(words: list[str]) -> None:
    """Text without a cue word or a strong vocabulary value never states a critical key."""
    assert _claim(" ".join(words)) is None
