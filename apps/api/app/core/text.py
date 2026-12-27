"""Free-text hygiene for request bodies (S18 fix round: NUL and C0 controls).

PostgreSQL `jsonb` and `text` refuse `\\u0000`, and other C0 control characters have no place in
listing copy or instructions. `\\n` and `\\t` stay allowed; `\\r` is refused (one line ending,
the plan's `\\n`/`\\t`-only rule). Kept API-side so the released contract (`mkos_schemas`) does not
change.
"""

from __future__ import annotations

import re
from typing import Any, Final

from pydantic_core import PydanticCustomError

_DOTLESS: Final = str.maketrans({"\u0130": "i", "\u0131": "i"})
_ONE_LETTER: Final = {"\u1fd3": "\u0390", "\u1fe3": "\u03b0", "\ufb05": "\ufb06"}
_CONTROL: Final = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
CONTROL_CHAR_MESSAGE: Final = "Text may not contain control characters other than newline and tab."


def fold_case(text: str) -> str:
    """`text` in one spelling for every letter `re.IGNORECASE` reads as the same: when a literal
    matches somewhere in a text in any case, its folded form is a part of the folded text."""
    return text.translate(_DOTLESS).casefold()


class _OneCase(dict[int, str]):
    def __missing__(self, point: int) -> str:
        letter = chr(point)
        folded = fold_case(letter)
        if len(folded) > 1:
            folded = _ONE_LETTER.get(letter, letter.lower())
        self[point] = folded
        return folded


_one_case: Final = _OneCase()


def one_case(text: str) -> str:
    """`text` with one letter for one: two letters are the same here exactly when
    `re.IGNORECASE` reads them as the same."""
    return text.translate(_one_case)


def has_control_char(value: Any) -> bool:
    """True when any string in `value` (nested dicts and lists, keys included) has one."""
    if isinstance(value, str):
        return _CONTROL.search(value) is not None
    if isinstance(value, dict):
        return any(has_control_char(k) or has_control_char(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(has_control_char(item) for item in value)
    return False


def reject_control_chars(value: str) -> str:
    """An `AfterValidator` for one free-text string."""
    if has_control_char(value):
        raise PydanticCustomError("mkos_invalid", CONTROL_CHAR_MESSAGE)
    return value
