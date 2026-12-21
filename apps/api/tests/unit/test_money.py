"""PROFIT-03: exact rupees to paise, the Bps type, and the no-float guard on money modules."""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import pytest
from app.adapters import market
from app.services.market_data import money as m
from hypothesis import given, settings
from hypothesis import strategies as st

APP = Path(__file__).resolve().parents[2] / "app"
# Money modules under the guard. Profit (PROFIT-B1, P3) adds its module here.
GUARDED = [APP / "services" / "market_data" / "money.py"]


@pytest.mark.parametrize(
    ("value", "paise"),
    [
        (Decimal("499.50"), 49950),
        (Decimal("0.01"), 1),
        (Decimal("9999999999.99"), 999999999999),
        (Decimal("999999999999"), 99999999999900),
        (Decimal("500"), 50000),
        (Decimal("0"), 0),
        (Decimal("0.00"), 0),
        (Decimal("1.5"), 150),
        # a Decimal holds no leading zeros, so Decimal("007") is 7 rupees (the text "007" is refused)
        (Decimal("007"), 700),
        ("499.50", 49950),
        ("0.01", 1),
        ("9999999999.99", 999999999999),
        ("1.5", 150),
        ("0", 0),
        ("12", 1200),
        (0, 0),
        (5, 500),
        (999999999999, 99999999999900),
    ],
)
def test_exact_paise(value: object, paise: int) -> None:
    got = m.to_paise(value)
    assert got == paise
    assert type(got) is int


@pytest.mark.parametrize(
    "value",
    [
        # sub-paise, even when the extra places are zeros (strict: loosening later is safe)
        "1.005",
        Decimal("1.005"),
        "1.500",
        Decimal("499.500"),
        # not finite
        "NaN",
        "Infinity",
        "-Infinity",
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        # signs, including minus zero
        "-1",
        "+1",
        "-0",
        Decimal("-1"),
        Decimal("-0"),
        Decimal("-0.00"),
        -1,
        # exponent forms
        "5E+2",
        "1e2",
        Decimal("5E+2"),
        Decimal("0E+2"),
        Decimal("1E-3"),
        # text shape
        "",
        " ",
        " 1.00",
        "1.00 ",
        "007",
        "01.50",
        ".5",
        "1.",
        "1,000.00",
        "1_000",
        "١٢",  # Arabic-Indic digits
        "१२",  # Devanagari digits
        # over the 12-digit cap
        "1000000000000",
        Decimal("1000000000000"),
        Decimal("1000000000000.00"),
        1_000_000_000_000,
        # other types
        1.5,
        0.0,
        True,
        False,
        None,
        b"1.00",
        [1],
    ],
)
def test_refused(value: object) -> None:
    with pytest.raises(ValueError):
        m.to_paise(value)


def test_int_subclass_is_refused() -> None:
    class Rupees(int):
        pass

    with pytest.raises(ValueError):
        m.to_paise(Rupees(5))


def test_decimal_text_round_trips() -> None:
    for text in ["0.00", "0.05", "1.50", "499.50", "9999999999.99", "999999999999.00"]:
        paise = m.to_paise(text)
        assert m.paise_text(paise) == text
        assert m.to_paise(Decimal(text)) == paise


@settings(deadline=None)
@given(st.integers(min_value=0, max_value=10**14 - 1))
def test_paise_text_inverse(paise: int) -> None:
    text = m.paise_text(paise)
    assert m.to_paise(text) == paise
    assert m.to_paise(Decimal(text)) == paise
    assert Decimal(text) * 100 == paise


@settings(deadline=None)
@given(st.decimals(allow_nan=False, allow_infinity=False, places=2, min_value=0, max_value=10**6))
def test_decimal_matches_scaled(value: Decimal) -> None:
    if value.is_signed():  # hypothesis may give -0.00
        return
    assert m.to_paise(value) == int(value * 100)


@pytest.mark.parametrize("paise", [-1, True, 1.0, "100", None, Decimal("1")])
def test_paise_text_refused(paise: object) -> None:
    with pytest.raises(ValueError):
        m.paise_text(paise)


@pytest.mark.parametrize("value", [0, 1, 1250, 10_000, -1, 2_800])
def test_bps_takes_ints(value: int) -> None:
    got = m.to_bps(value)
    assert got == value
    assert type(got) is int


@pytest.mark.parametrize("value", [True, False, 1.0, "1250", Decimal("1250"), None])
def test_bps_refused(value: object) -> None:
    with pytest.raises(ValueError):
        m.to_bps(value)


def test_rupee_digit_cap_matches_market_amount() -> None:
    assert "[1-9][0-9]{0,11}" in market.AMOUNT_PATTERN.pattern
    assert m.MAX_RUPEE_DIGITS == 12
    assert m.PAISE_PER_RUPEE == 100


# --- the no-float guard -------------------------------------------------------------------------

BANNED_NAMES = {"float", "round", "quantize", "Fraction", "math"}


def float_findings(source: str) -> list[str]:
    """What breaks the money rule in `source`: the float name or a float literal, true division,
    a rounding call or a `ROUND_*` mode."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and type(node.value) in (float, complex):
            found.append(f"float literal at {node.lineno}")
        elif isinstance(node, ast.Name) and (
            node.id in BANNED_NAMES or node.id.startswith("ROUND_")
        ):
            found.append(f"{node.id} at {node.lineno}")
        elif isinstance(node, ast.Attribute) and (
            node.attr in BANNED_NAMES or node.attr.startswith("ROUND_")
        ):
            found.append(f".{node.attr} at {node.lineno}")
        elif isinstance(node, ast.alias) and (
            node.name.split(".")[0] in BANNED_NAMES or node.name.startswith("ROUND_")
        ):
            found.append(f"import {node.name}")
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in BANNED_NAMES:
            found.append(f"from {node.module} import")
        elif isinstance(node, ast.BinOp | ast.AugAssign) and isinstance(node.op, ast.Div):
            found.append(f"/ at {node.lineno}")
    return found


@pytest.mark.parametrize("path", GUARDED, ids=lambda p: p.name)
def test_money_modules_hold_no_float(path: Path) -> None:
    assert float_findings(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "bad",
    [
        "x = float('1.5')",
        "x = 1.5",
        "x = 1e3",
        "x = a / b",
        "x /= 2",
        "x = round(a)",
        "x = d.quantize(q)",
        "from decimal import ROUND_HALF_UP",
        "x = decimal.ROUND_HALF_EVEN",
        "import math",
        "from math import floor",
        "from fractions import Fraction",
        "isinstance(v, float)",
    ],
)
def test_guard_catches_float_and_rounding(bad: str) -> None:
    # guard-must-fail: each line alone breaks the rule, so the guard must name it.
    assert float_findings(bad) != []


def test_guard_allows_integer_maths() -> None:
    assert float_findings("a, b = divmod(x, 100)\ny = x // 100\nz = 10 ** 2\n") == []
