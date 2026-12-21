"""Exact money values for profit (PROFIT-03; Q1: integer paise and integer basis points).

- `Paise`, `Bps`: integer types. 100 paise = 1 rupee; 10,000 bps = 100 %.
- `to_paise(value)`: rupees as exact paise. `value` is a `Decimal`, decimal text (`"499.50"`) or
  an int of whole rupees. Refused with `ValueError`: a bool, a float, anything else, blank or
  padded text, a sign, leading zeros, an exponent, more than 2 decimal places (even `"1.500"`),
  NaN, an infinity, and more than 12 rupee digits (the `MarketAmount` text cap). A value is never
  rounded or rewritten to fit.
- `to_bps(value)`: an int as basis points. Only an int (a bool is refused). No range is set here:
  the named limits come with the fee rules (PROFIT-B1).
- `paise_text(paise)`: the exact inverse of `to_paise` for text (`49950` -> `"499.50"`).

No rounding helper lives here: it waits on the rounding mode (PROFIT-B2, Q40). The module holds
no float and no division (the AST guard in tests/unit/test_money.py checks it).
"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Final, NewType

__all__ = [
    "MAX_RUPEE_DIGITS",
    "PAISE_PER_RUPEE",
    "Bps",
    "Paise",
    "paise_text",
    "to_bps",
    "to_paise",
]

Paise = NewType("Paise", int)
Bps = NewType("Bps", int)

PAISE_PER_RUPEE: Final = 100
# The integer-digit cap of app/adapters/market.py AMOUNT_PATTERN (pinned equal by test).
MAX_RUPEE_DIGITS: Final = 12
_RUPEES: Final = re.compile(r"(0|[1-9][0-9]{0,11})(?:\.([0-9]{1,2}))?", re.ASCII)


def to_paise(value: object) -> Paise:
    """`value` in rupees as exact paise, or `ValueError` (see the module doc)."""
    if isinstance(value, bool):
        raise ValueError("refused rupees: a bool")
    if type(value) is int:
        if value < 0 or len(str(value)) > MAX_RUPEE_DIGITS:
            raise ValueError("refused rupees: out of range")
        return Paise(value * PAISE_PER_RUPEE)
    if type(value) is str:
        match = _RUPEES.fullmatch(value)
        if match is None:
            raise ValueError("refused rupees text")
        whole, part = match.group(1), match.group(2) or ""
        return Paise(int(whole) * PAISE_PER_RUPEE + int(part.ljust(2, "0")))
    if isinstance(value, Decimal):
        return _decimal_paise(value)
    raise ValueError("refused rupees: not a Decimal, text or int")


def _decimal_paise(value: Decimal) -> Paise:
    # Read from the digits, never from Decimal arithmetic (its context rounds silently).
    if not value.is_finite():
        raise ValueError("refused rupees: not finite")
    sign, digits, exponent = value.as_tuple()
    if sign or not isinstance(exponent, int) or exponent > 0 or exponent < -2:
        raise ValueError("refused rupees: sign, exponent or sub-paise")
    if len(digits) + exponent > MAX_RUPEE_DIGITS:
        raise ValueError("refused rupees: out of range")
    units = int("".join(str(d) for d in digits))
    return Paise(units * 10 ** (2 + exponent))


def to_bps(value: object) -> Bps:
    """An int as basis points, or `ValueError` for a bool or any other type."""
    if type(value) is not int:
        raise ValueError("refused basis points: not an int")
    return Bps(value)


def paise_text(paise: object) -> str:
    """Non-negative paise as rupee text with 2 decimals (`5` -> `"0.05"`)."""
    if type(paise) is not int or paise < 0:
        raise ValueError("refused paise: not a non-negative int")
    whole, part = divmod(paise, PAISE_PER_RUPEE)
    return f"{whole}.{part:02d}"
