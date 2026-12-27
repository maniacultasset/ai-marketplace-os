"""SI1 T2: the pure fabric composition parser (AC2, D1, D9(a))."""

from __future__ import annotations

import time
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from app.core.errors import InputError
from app.repositories.attribute_definitions import AttributeDef
from app.services.composition import CompositionError, Fibre, normalized, parse_composition
from app.services.inbox_groups import _answer_group, _key
from app.services.listing_health.seller_truth import _same_fibres
from hypothesis import given
from hypothesis import strategies as st
from tests.timing import budget


def _pairs(text: str) -> list[tuple[str, Decimal]]:
    return [(f.fibre, f.percent) for f in parse_composition(text)]


# ---- happy paths ----


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("60% Cotton, 40% Polyester", [("Cotton", Decimal(60)), ("Polyester", Decimal(40))]),
        ("Cotton 60%, Polyester 40%", [("Cotton", Decimal(60)), ("Polyester", Decimal(40))]),
        ("100% cotton", [("cotton", Decimal(100))]),
        ("Cotton 95% / Spandex 5%", [("Cotton", Decimal(95)), ("Spandex", Decimal(5))]),
        (
            "12.5% Elastane, 87.5% Nylon",
            [("Elastane", Decimal("12.5")), ("Nylon", Decimal("87.5"))],
        ),
        (
            "50% Cotton; Viscose 30% + 15% Linen and Silk 5%",
            [
                ("Cotton", Decimal(50)),
                ("Viscose", Decimal(30)),
                ("Linen", Decimal(15)),
                ("Silk", Decimal(5)),
            ],
        ),
    ],
)
def test_happy(text: str, expected: list[tuple[str, Decimal]]) -> None:
    assert _pairs(text) == expected


def test_normalized_shape() -> None:
    fibres = parse_composition("60% Cotton, 40%   Recycled  Polyester")
    assert normalized(fibres) == [
        {"fibre": "cotton", "percent": 60},
        {"fibre": "recycled polyester", "percent": 40},
    ]
    half = normalized(parse_composition("12.5% Elastane, 87.5% Nylon"))
    assert half == [{"fibre": "elastane", "percent": 12.5}, {"fibre": "nylon", "percent": 87.5}]
    assert isinstance(half[0]["percent"], float)
    assert isinstance(normalized(parse_composition("100% cotton"))[0]["percent"], int)


# ---- refusals ----


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("59% a, 40% b", "sum"),
        ("101% a", "percent"),
        ("60% a, 40% A", "duplicate"),
        ("0% a, 100% b", "percent"),
        ("60% , 40% b", "blank"),
        ("60.25% a, 39.75% b", "format"),
        ("NaN% a", "format"),
        ("inf% a", "format"),
        ("-10% a", "format"),
        ("", "blank"),
        ("   ", "blank"),
        (", ".join(f"{p}% f{i}" for i, p in enumerate([10] * 9 + [5, 5])), "count"),
        ("100% " + "x" * 61, "format"),
        ("60 Cotton", "format"),
    ],
)
def test_refusals(text: str, reason: str) -> None:
    with pytest.raises(CompositionError) as caught:
        parse_composition(text)
    assert caught.value.reason == reason


def test_sum_refusal_named() -> None:
    with pytest.raises(CompositionError) as caught:
        parse_composition("59% a, 40% b")
    assert caught.value.reason == "sum"


# ---- Unicode ----


def test_unicode_fibres_kept() -> None:
    assert _pairs("60% Coton égyptien, 40% 綿") == [
        ("Coton égyptien", Decimal(60)),
        ("綿", Decimal(40)),
    ]


def test_nfc_normalized() -> None:
    decomposed = "Coté"  # "Coté" with a combining accent
    (fibre,) = parse_composition(f"100% {decomposed}")
    assert fibre.fibre == "Coté"


def test_nul_refused() -> None:
    with pytest.raises(CompositionError) as caught:
        parse_composition("100% cot\x00ton")
    assert caught.value.reason == "format"


def test_fullwidth_percent_refused() -> None:
    with pytest.raises(CompositionError) as caught:
        parse_composition("100\uff05 cotton")
    assert caught.value.reason == "format"


def test_sixty_character_fibre_passes() -> None:
    (fibre,) = parse_composition("100% " + "x" * 60)
    assert len(fibre.fibre) == 60


# ---- whitespace ----

_SPACES = [chr(c) for c in range(0x3001) if chr(c).isspace()]


@pytest.mark.parametrize("space", _SPACES, ids=[f"U+{ord(c):04X}" for c in _SPACES])
def test_every_space_reads_as_one_space(space: str) -> None:
    gap = space * 3
    text = (
        f"{gap}60{gap}%{gap}Recycled{gap}Cotton{gap},{gap}Silk{gap}30%{gap}AND{gap}10% Linen{gap}"
    )
    assert _pairs(text) == [
        ("Recycled Cotton", Decimal(60)),
        ("Silk", Decimal(30)),
        ("Linen", Decimal(10)),
    ]


def test_and_needs_a_space_on_both_sides() -> None:
    assert _pairs("60% band, 40% sand") == [("band", Decimal(60)), ("sand", Decimal(40))]
    assert _pairs("60% a and, 40% b") == [("a and", Decimal(60)), ("b", Decimal(40))]
    for text in ("60% a, and 40% b", "60% a and and 40% b"):
        with pytest.raises(CompositionError) as caught:
            parse_composition(text)
        assert caught.value.reason == "format"


@pytest.mark.parametrize("space", [" ", "\t", "\n", "\u00a0"], ids=["space", "tab", "line", "nbsp"])
def test_spaces_are_tidied_before_the_split(space: str) -> None:
    text = "60% a" + space * 1000 + "b, 40% c"
    start = time.perf_counter()
    assert _pairs(text) == [("a b", Decimal(60)), ("c", Decimal(40))]
    assert time.perf_counter() - start < budget(0.1)


def test_live_and_own_fibres_compare_with_spaces_tidied() -> None:
    live = "60% Cotton" + " " * 1000 + "Blend, 40% Silk"
    start = time.perf_counter()
    assert _same_fibres(live, "Silk 40% / cotton blend 60%")
    assert not _same_fibres(live, "Silk 50% / cotton blend 50%")
    assert time.perf_counter() - start < budget(0.1)


async def test_group_answer_reads_the_text_with_spaces_tidied() -> None:
    """One composition for a whole group, checked for each of its questions."""
    target = "facts.attributes.fiber_composition"
    tasks = {
        (task_id := uuid.uuid4()): SimpleNamespace(
            id=task_id,
            product_id=uuid.uuid4(),
            kind="missing_fact",
            status="open",
            reason=None,
            question="What is the fabric made of?",
            target_path=target,
            expected_answer={"kind": "percent_composition"},
        )
        for _ in range(100)
    }
    columns = ("gender", "brand_name", "hsn_code", "country_of_origin", "identifier_status")
    parties = ("manufacturer", "marketer", "packer", "importer")
    product = SimpleNamespace(
        id=uuid.uuid4(),
        parent_product_id=None,
        variation_theme=None,
        attributes={},
        **dict.fromkeys((*columns, *(f"{role}_party_id" for role in parties))),
    )
    fibres = AttributeDef(
        "fiber_composition", "attributes", ("standalone",), (), value_type="composition"
    )

    @asynccontextmanager
    async def begin_nested() -> Any:
        yield

    resolve = AsyncMock(return_value=[fibres])
    uow = SimpleNamespace(
        session=SimpleNamespace(begin_nested=begin_nested),
        inbox_groups=SimpleNamespace(tasks=SimpleNamespace(by_ids=AsyncMock(return_value=tasks))),
        products=SimpleNamespace(get_for_update=AsyncMock(return_value=product)),
        human_tasks=SimpleNamespace(
            get_by_id=AsyncMock(side_effect=tasks.get),
            get_for_update=AsyncMock(side_effect=tasks.get),
        ),
        attribute_definitions=SimpleNamespace(resolve=resolve),
    )
    group = _key(next(iter(tasks.values())))
    value = "60% a" + " " * 250 + "b, 30% c"  # refused: the percents add up to 90
    start = time.perf_counter()
    with pytest.raises(InputError) as caught:
        await _answer_group(cast("Any", uow), cast("Any", None), group, list(tasks), value)
    assert time.perf_counter() - start < budget(0.3)
    assert caught.value.field == "value"
    assert resolve.await_count == len(tasks)


# ---- properties ----

_fibre_names = st.lists(
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=12),
    min_size=1,
    max_size=10,
    unique=True,
)


@st.composite
def _compositions(draw: st.DrawFn) -> list[tuple[str, int]]:
    names = draw(_fibre_names)
    n = len(names)
    # n positive integers summing to 100
    cuts = sorted(draw(st.lists(st.integers(1, 99), min_size=n - 1, max_size=n - 1, unique=True)))
    bounds = [0, *cuts, 100]
    percents = [bounds[i + 1] - bounds[i] for i in range(n)]
    return list(zip(names, percents, strict=True))


@given(_compositions())
def test_round_trip_both_forms(parts: list[tuple[str, int]]) -> None:
    front = ", ".join(f"{p}% {name}" for name, p in parts)
    back = ", ".join(f"{name} {p}%" for name, p in parts)
    want = [Fibre(fibre=name, percent=Decimal(p)) for name, p in parts]
    assert list(parse_composition(front)) == want
    assert list(parse_composition(back)) == want


@given(st.lists(st.integers(1, 100), min_size=1, max_size=10).filter(lambda ps: sum(ps) != 100))
def test_not_summing_to_100_raises_sum(percents: list[int]) -> None:
    text = ", ".join(f"{p}% fibre{chr(97 + i)}" for i, p in enumerate(percents))
    with pytest.raises(CompositionError) as caught:
        parse_composition(text)
    assert caught.value.reason == "sum"
