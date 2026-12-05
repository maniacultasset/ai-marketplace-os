"""One XLSX worksheet as CSV bytes (v2-2 T4; AC7, AC8, D9, D12, D13, B11, B13, B15).

`xlsx_to_csv(data, sheet=None)` turns an upload into the same bytes a seller's CSV export would
be, so the CSV parser (`csv_file.parse_upload`, `iter_rows`) applies every row and cell rule
unchanged:
1. `check_container` (`xlsx_guard.py`) refuses an unsafe file before openpyxl sees it.
2. openpyxl reads the workbook in read-only mode with cached values (`data_only`: formulas are
   never evaluated) and no external links.
3. The sheet: with no `sheet`, the first visible worksheet in workbook order (hidden sheets and
   chart sheets are skipped); with `sheet`, the worksheet of exactly that name, hidden or not. An
   unknown name is refused at `request`.
4. The `<dimension>` the file declares is dropped (`reset_dimensions`), so a lying one cannot pad
   rows or columns. A missing row is written as a blank record, so a CSV `row_number` is the
   sheet row.
5. Bomb guards while streaming (D12, B15): data past row `MAX_SHEET_ROWS`, past column
   `MAX_SHEET_COLUMNS`, more than `MAX_SHEET_CELLS` cells, or more than `MAX_CSV_BYTES` of CSV
   refuse. The column and cell caps are shared with the guard, which counts `<c>` elements per
   row and per sheet before openpyxl builds a row; the reader counts the padded width. The column cap is above the CSV's 256 on purpose: a wider header or row reaches the CSV
   parser and gets its answer. The row and cell caps are bomb guards, not CSV limits.
6. Each cell becomes text through `cell_text` (`xlsx_cells.py`). A NUL, or text that is not valid
   Unicode, refuses the file at `file.row` (B13).
A file openpyxl cannot read after the guard passed it (a broken part, a bad style or string
index) is refused with the guard's fixed "not readable" message. Every refusal is
`ImportFileError` with a fixed message, never a cell or a part name.
"""

from __future__ import annotations

import csv
import io
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Final, NoReturn
from xml.etree.ElementTree import ParseError

import openpyxl
from defusedxml import DefusedXmlException

from app.services.imports.csv_file import ImportFileError, file_report
from app.services.imports.xlsx_cells import CellError, cell_text
from app.services.imports.xlsx_guard import (
    MAX_SHEET_CELLS,
    MAX_SHEET_COLUMNS,
    NOT_XLSX,
    SHEET_CELLS,
    check_container,
)

MAX_SHEET_ROWS: Final = 20_000
MAX_CSV_BYTES: Final = 10 * 1024 * 1024
MAX_SHEET_NAME: Final = 31  # Excel's own limit
REQUEST_FIELD: Final = "request"

UNKNOWN_SHEET: Final = "the named sheet is not in the workbook"
NO_VISIBLE_SHEET: Final = "the workbook has no visible worksheet"
LONG_SHEET_NAME: Final = f"a sheet name is longer than {MAX_SHEET_NAME} characters"
TOO_MANY_ROWS: Final = f"the sheet has data past row {MAX_SHEET_ROWS:,}"
TOO_MANY_COLUMNS: Final = f"the sheet has data past column {MAX_SHEET_COLUMNS:,}"
TOO_MANY_CELLS: Final = SHEET_CELLS
TOO_LARGE: Final = "the sheet converts to more than 10 MiB of CSV"
NUL_CELL: Final = "a cell contains a NUL character"
BAD_TEXT: Final = "a cell contains text that is not valid Unicode"

# What openpyxl raises on a malformed workbook the guard let through (probed on 3.1.5): broken
# XML, a bad style or shared-string index, a number too long to convert, a missing part.
_READ_ERRORS: Final = (
    ParseError,
    DefusedXmlException,
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    KeyError,
    IndexError,
    ValueError,
    TypeError,
    AttributeError,
    OverflowError,
    OSError,
)


@dataclass(frozen=True)
class XlsxConverted:
    csv: bytes
    sheets: list[str]  # the visible worksheet names, in workbook order
    sheet: str  # the name of the sheet read
    row_count: int  # non-blank records after the header record


def _refuse(message: str, field_path: str | None = None) -> NoReturn:
    if field_path is None:
        raise ImportFileError(file_report(message))
    raise ImportFileError(file_report(message, field_path))


class _Sink:
    """`csv.writer`'s target: UTF-8 bytes with no BOM, refusing past `MAX_CSV_BYTES` and on text
    that cannot be encoded (a lone surrogate)."""

    def __init__(self) -> None:
        self.parts: list[bytes] = []
        self.size = 0

    def write(self, text: str) -> int:
        try:
            encoded = text.encode("utf-8")
        except UnicodeEncodeError:
            _refuse(BAD_TEXT)
        self.size += len(encoded)
        if self.size > MAX_CSV_BYTES:
            _refuse(TOO_LARGE)
        self.parts.append(encoded)
        return len(text)


def _load(data: bytes) -> Any:
    try:
        return openpyxl.load_workbook(
            io.BytesIO(data), read_only=True, data_only=True, keep_links=False
        )
    except _READ_ERRORS:
        _refuse(NOT_XLSX)


def _cell(cell: Any) -> tuple[object, str, bool]:
    """A cell's value, number format and date flag; an error cell's value as `CellError`."""
    value = cell.value
    if value is None:
        return None, "General", False
    if cell.data_type == "e":
        return CellError(str(value)), "General", False
    return value, cell.number_format or "General", bool(cell.is_date)


def _rows(worksheet: Any) -> Iterator[list[tuple[object, str, bool]]]:
    """The sheet's rows from row 1, as (value, format, is_date) per cell, openpyxl's own errors
    refused as not readable."""
    rows = worksheet.iter_rows()
    while True:
        try:
            row = next(rows)
            values = [_cell(cell) for cell in row]
        except StopIteration:
            return
        except _READ_ERRORS:
            _refuse(NOT_XLSX)
        yield values


def _pick(workbook: Any, sheet: str | None) -> tuple[Any, list[str]]:
    worksheets = list(workbook.worksheets)  # chart sheets are not worksheets
    titles = [str(ws.title) for ws in worksheets]
    if any(len(title) > MAX_SHEET_NAME for title in titles):
        _refuse(LONG_SHEET_NAME)
    visible = [ws for ws in worksheets if ws.sheet_state == "visible"]
    names = [str(ws.title) for ws in visible]
    if sheet is None:
        if not visible:
            _refuse(NO_VISIBLE_SHEET)
        return visible[0], names
    for ws in worksheets:
        if ws.title == sheet:
            return ws, names
    _refuse(UNKNOWN_SHEET, REQUEST_FIELD)


def _convert(worksheet: Any) -> tuple[bytes, int]:
    worksheet.reset_dimensions()
    sink = _Sink()
    writer = csv.writer(sink, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    cells = 0
    data_rows = 0
    for index, row in enumerate(_rows(worksheet), start=1):
        if index > MAX_SHEET_ROWS:
            _refuse(TOO_MANY_ROWS)
        if len(row) > MAX_SHEET_COLUMNS:
            _refuse(TOO_MANY_COLUMNS)
        cells += len(row)
        if cells > MAX_SHEET_CELLS:
            _refuse(TOO_MANY_CELLS)
        texts = [cell_text(value, fmt, is_date=is_date) for value, fmt, is_date in row]
        if any("\x00" in text for text in texts):
            _refuse(NUL_CELL)
        writer.writerow(texts)
        if index > 1 and any(text.strip() for text in texts):
            data_rows += 1
    return b"".join(sink.parts), data_rows


def xlsx_to_csv(data: bytes, sheet: str | None = None) -> XlsxConverted:
    """The chosen worksheet of an XLSX upload as CSV bytes (module docstring)."""
    check_container(data)
    workbook = _load(data)
    try:
        worksheet, names = _pick(workbook, sheet)
        converted, data_rows = _convert(worksheet)
        return XlsxConverted(
            csv=converted, sheets=names, sheet=str(worksheet.title), row_count=data_rows
        )
    finally:
        workbook.close()
