"""XLSX cell values and their CSV text (v2-2 T3; AC9, D10, D11, B13; reader switch, VD answer 19).

The streaming reader (`xlsx_reader.py`) hands this module the raw text of each cell; nothing here
touches the file. Two steps:

`cell_value(kind, raw, number_format, ...)` turns a cell's `t` attribute and its cached `<v>`
text into a Python value, as a spreadsheet reader would (formulas are never evaluated; the
cached value is all there is):
- no `t` or `t="n"`: a number (`int` unless the text has `.`, `E` or `e`); on a date number
  format, a date-time from the workbook's epoch (1900 with Excel's leap-year offset, or 1904), a
  time for a value below 1, a duration (`timedelta`) on an elapsed-time format such as `[h]:mm`,
  and `CellError("#VALUE!")` when the serial is outside the calendar;
- `t="b"`: a boolean; `t="e"`: `CellError(code)`; `t="d"`: an ISO 8601 date-time;
- `t="s"`, `t="inlineStr"`, `t="str"`: the string, its `_xHHHH_` escapes decoded
  (`decode_escapes`); the reader resolves shared-string indices and joins rich-text runs.
Malformed raw text raises `ValueError`; the reader refuses the file as not readable.

`cell_text(value, number_format, is_date=...)` is the CSV text of that value (pure):
- empty → `""`; a string → verbatim; a boolean → `TRUE` / `FALSE`;
- a date-time at midnight → `YYYY-MM-DD`, any other date-time → ISO 8601 to the second, a date →
  `YYYY-MM-DD`, a time → `HH:MM:SS`;
- a number → plain digits with no exponent: an integral value has no decimals (`1399.0` →
  `1399`, a 13-digit barcode stays whole), any other value is its shortest round-trip form;
- on a non-date format: an all-zeros format (`00000`) pads an integral value to its width, and a
  `%` format shows the value x 100 (`0.12` → `12`), both computed in `Decimal`;
- a non-finite number → `NaN`, `Infinity` or `-Infinity`, so row validation refuses the field
  instead of receiving a silent blank (B13);
- an error cell (`#N/A`, `#REF!` and the rest of `ERROR_CODES`), passed as `CellError` → `""`
  (D10). A string the seller typed as `#N/A` is text and stays;
- a duration refuses the file: the import has no field that takes one.
"""

from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from app.services.imports.csv_file import ImportFileError, file_report

ERROR_CODES: Final[tuple[str, ...]] = (
    "#NULL!",
    "#DIV/0!",
    "#VALUE!",
    "#REF!",
    "#NAME?",
    "#NUM!",
    "#N/A",
)
DURATION: Final = "a cell holds a duration, which the import cannot read"
GENERAL: Final = "General"
_ZEROS: Final = re.compile(r"0+")
_HUNDRED: Final = Decimal(100)

# ECMA-376 Part 1 §18.8.30: the number formats every workbook has without declaring them. An id
# below 164 that is not listed (the locale-dependent ones) reads as General.
BUILTIN_FORMATS: Final[dict[int, str]] = {
    0: GENERAL,
    1: "0",
    2: "0.00",
    3: "#,##0",
    4: "#,##0.00",
    5: '"$"#,##0_);("$"#,##0)',
    6: '"$"#,##0_);[Red]("$"#,##0)',
    7: '"$"#,##0.00_);("$"#,##0.00)',
    8: '"$"#,##0.00_);[Red]("$"#,##0.00)',
    9: "0%",
    10: "0.00%",
    11: "0.00E+00",
    12: "# ?/?",
    13: "# ??/??",
    14: "mm-dd-yy",
    15: "d-mmm-yy",
    16: "d-mmm",
    17: "mmm-yy",
    18: "h:mm AM/PM",
    19: "h:mm:ss AM/PM",
    20: "h:mm",
    21: "h:mm:ss",
    22: "m/d/yy h:mm",
    37: "#,##0_);(#,##0)",
    38: "#,##0_);[Red](#,##0)",
    39: "#,##0.00_);(#,##0.00)",
    40: "#,##0.00_);[Red](#,##0.00)",
    41: r'_(* #,##0_);_(* \(#,##0\);_(* "-"_);_(@_)',
    42: r'_("$"* #,##0_);_("$"* \(#,##0\);_("$"* "-"_);_(@_)',
    43: r'_(* #,##0.00_);_(* \(#,##0.00\);_(* "-"??_);_(@_)',
    44: r'_("$"* #,##0.00_)_("$"* \(#,##0.00\)_("$"* "-"??_)_(@_)',
    45: "mm:ss",
    46: "[h]:mm:ss",
    47: "mmss.0",
    48: "##0.0E+0",
    49: "@",
}

# A format is a date when its first section, without quoted literals and bracketed locale or
# colour codes (elapsed `[h]`, `[m]`, `[s]` stay), has a date or time letter not escaped by `\`
# or `_`. An elapsed-time code makes it a duration.
_LITERAL_OR_LOCALE: Final = re.compile(r'".*?"|\[(?!hh?\]|mm?\]|ss?\])[^\]]*\]')
_DATE_LETTER: Final = re.compile(r"(?<![_\\])[dmhysDMHYS]")
_ELAPSED: Final = re.compile(
    r"\[hh?\](:mm(:ss(\.0*)?)?)?|\[mm?\](:ss(\.0*)?)?|\[ss?\](\.0*)?", re.IGNORECASE
)
_EPOCH_1900: Final = dt.datetime(1899, 12, 30)
_EPOCH_1904: Final = dt.datetime(1904, 1, 1)
_MS_PER_DAY: Final = 86_400_000
# OOXML escapes a character XML cannot carry as `_xHHHH_`; `_x005F_` escapes the underscore that
# would otherwise start one (ECMA-376 Part 1 §22.9.2.19).
_ESCAPE: Final = re.compile(r"_x([0-9A-Fa-f]{4})_")


@dataclass(frozen=True, slots=True)
class CellError:
    """An error-typed cell (`t="e"`): its cached code, such as `#N/A`."""

    code: str


def number_format(num_fmt_id: int, custom: dict[int, str]) -> str:
    """The format code of a style's `numFmtId`: the workbook's own, else the built-in one."""
    if num_fmt_id in custom:
        return custom[num_fmt_id]
    return BUILTIN_FORMATS.get(num_fmt_id, GENERAL)


def is_date_format(fmt: str) -> bool:
    first = _LITERAL_OR_LOCALE.sub("", fmt.split(";")[0])
    return _DATE_LETTER.search(first) is not None


def is_duration_format(fmt: str) -> bool:
    return _ELAPSED.search(fmt.split(";")[0]) is not None


def decode_escapes(text: str) -> str:
    """`_xHHHH_` escapes as the characters they stand for (`_x000D_` → a carriage return). A
    NUL or a lone surrogate decoded here is refused by the reader (B13)."""
    if "_x" not in text:
        return text
    return _ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), text)


def _number(raw: str) -> int | float:
    if "." in raw or "E" in raw or "e" in raw:
        return float(raw)
    return int(raw)


def from_serial(
    value: int | float, *, date1904: bool, duration: bool
) -> dt.datetime | dt.time | dt.timedelta | CellError:
    """A date serial as a date-time (a time below 1; a `timedelta` for a duration format), to the
    millisecond; `CellError("#VALUE!")` outside the calendar or for a non-finite serial."""
    try:
        if duration:
            return dt.timedelta(milliseconds=round(value * _MS_PER_DAY))
        day, fraction = divmod(value, 1)
        diff = dt.timedelta(milliseconds=round(fraction * _MS_PER_DAY))
        if 0 <= value < 1 and diff.days == 0:
            minutes, seconds = divmod(diff.seconds, 60)
            hours, minutes = divmod(minutes, 60)
            return dt.time(hours, minutes, seconds, diff.microseconds)
        epoch = _EPOCH_1904 if date1904 else _EPOCH_1900
        if not date1904 and 0 < value < 60:
            day += 1  # Excel counts a 29 February 1900 that never was
        return epoch + dt.timedelta(days=day) + diff
    except (OverflowError, ValueError):
        return CellError("#VALUE!")


def cell_value(
    kind: str,
    raw: str | None,
    fmt: str,
    *,
    is_date: bool,
    date1904: bool,
    duration: bool | None = None,
) -> tuple[object, bool]:
    """A non-string cell's value and whether it is a date (module docstring). `raw` is the
    cached `<v>` text, `None` when absent or empty. `duration` is `is_duration_format(fmt)`,
    passed in by a caller that computed it once per cell format; `None` computes it here.
    Raises `ValueError` on malformed text."""
    if raw is None:
        return None, False
    if kind == "n":
        number = _number(raw)
        if is_date:
            if duration is None:
                duration = is_duration_format(fmt)
            value = from_serial(number, date1904=date1904, duration=duration)
            return value, not isinstance(value, CellError)
        return number, False
    if kind == "b":
        return bool(int(raw)), False
    if kind == "e":
        return CellError(raw), False
    if kind == "d":
        return dt.datetime.fromisoformat(raw), True
    raise ValueError("unknown cell type")


def _text_of_number(value: int | float, fmt: str, is_date: bool) -> str:
    if fmt == GENERAL and type(value) is int:  # the common case, without Decimal
        return str(value)
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        exact = Decimal(repr(value))
    else:
        exact = Decimal(value)
    if not is_date and "%" in fmt:
        exact *= _HUNDRED
    if exact == exact.to_integral_value():
        digits = str(int(exact))
        if not is_date and _ZEROS.fullmatch(fmt):
            return digits.zfill(len(fmt))
        return digits
    return format(exact.normalize(), "f")


def cell_text(value: object, number_format: str, *, is_date: bool) -> str:
    """The CSV text of one cell (module docstring)."""
    if value is None or isinstance(value, CellError):
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, dt.datetime):
        if value.time() == dt.time(0, 0):
            return value.date().isoformat()
        return value.isoformat(timespec="seconds")
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, dt.time):
        return value.isoformat(timespec="seconds")
    if isinstance(value, dt.timedelta):
        raise ImportFileError(file_report(DURATION))
    if isinstance(value, int | float):
        return _text_of_number(value, number_format, is_date)
    raise TypeError(f"unexpected cell value type {type(value).__name__}")
