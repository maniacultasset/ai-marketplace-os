"""One XLSX cell value as the text a CSV cell would carry (v2-2 T3; AC9, D10, D11, B13).

`cell_text(value, number_format, is_date=...)` is pure. The reader (`xlsx_file.py`) hands it the
cached value openpyxl read (formulas are never evaluated), the cell's number format, and whether
that format is a date format:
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
- a duration (`timedelta`, from a `[h]:mm` format) refuses the file: the import has no field
  that takes one.
"""

from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from openpyxl.cell.cell import ERROR_CODES as _OPENPYXL_ERROR_CODES

from app.services.imports.csv_file import ImportFileError, file_report

ERROR_CODES: Final[tuple[str, ...]] = tuple(_OPENPYXL_ERROR_CODES)
DURATION: Final = "a cell holds a duration, which the import cannot read"
_ZEROS: Final = re.compile(r"0+")
_HUNDRED: Final = Decimal(100)


@dataclass(frozen=True, slots=True)
class CellError:
    """An error-typed cell (`t="e"`): its cached code, such as `#N/A`."""

    code: str


def _number(value: int | float, number_format: str, is_date: bool) -> str:
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        exact = Decimal(repr(value))
    else:
        exact = Decimal(value)
    if not is_date and "%" in number_format:
        exact *= _HUNDRED
    if exact == exact.to_integral_value():
        digits = str(int(exact))
        if not is_date and _ZEROS.fullmatch(number_format):
            return digits.zfill(len(number_format))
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
        return _number(value, number_format, is_date)
    raise TypeError(f"unexpected cell value type {type(value).__name__}")
