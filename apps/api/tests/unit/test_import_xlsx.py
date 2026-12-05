"""v2-2 T4 (AC7, AC8; D9, D12, D13, B11, B13): one XLSX worksheet as CSV bytes.

Part 1 (T4): the reader. Part 2 (T5): limits, CSV parity, performance and memory bounds.
Workbooks are built in memory: with openpyxl's writer, or by hand (`tests/support/xlsx_books.py`)
where the writer cannot store cached formula values, error cells or a lying `<dimension>`.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
from collections.abc import Sequence
from typing import Any

import openpyxl
import pytest
from app.services.imports import xlsx_file
from app.services.imports.csv_file import CsvRow, ImportFileError, iter_rows, parse_upload
from app.services.imports.xlsx_file import xlsx_to_csv
from app.services.imports.xlsx_guard import NOT_XLSX
from mkos_schemas.codes import ErrorCode
from tests.support.xlsx_books import Book, Sheet, rows_xml, zip_parts

HEADER = ["seller_sku", "product_name", "category"]


def refused(data: bytes, sheet: str | None = None) -> tuple[str, str]:
    with pytest.raises(ImportFileError) as caught:
        xlsx_to_csv(data, sheet)
    report = caught.value.report
    assert report.error_code is ErrorCode.IMPORT_FAILED
    assert len(report.errors) == 1
    return report.errors[0].field, report.errors[0].message


def written(rows: Sequence[Sequence[object]], **sheet_options: Any) -> bytes:
    """A workbook from openpyxl's writer (the shape Excel and Sheets exports have)."""
    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = sheet_options.get("title", "Sheet1")
    for row in rows:
        ws.append(list(row))
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def csv_bytes(rows: Sequence[Sequence[str]]) -> bytes:
    out = io.StringIO()
    csv.writer(out, lineterminator="\r\n").writerows(rows)
    return out.getvalue().encode()


def sheet_rows(data: bytes) -> list[list[str]]:
    return list(csv.reader(io.StringIO(xlsx_to_csv(data).csv.decode())))


# ---- 1: three rows give the same CsvRow stream as the CSV ----


def test_three_rows_match_csv() -> None:
    rows = [HEADER, ["A-1", "Kurta", "kurtas"], ["A-2", 'Saree, "silk"', "sarees"]]
    converted = xlsx_to_csv(written(rows))
    expected = csv_bytes(rows)
    assert converted.csv == expected
    assert not converted.csv.startswith(b"\xef\xbb\xbf")
    assert converted.row_count == 2
    assert converted.sheets == ["Sheet1"]
    assert converted.sheet == "Sheet1"
    assert parse_upload(converted.csv) == parse_upload(expected)
    assert list(iter_rows(converted.csv)) == list(iter_rows(expected))


# ---- 2: row numbers are sheet rows ----


def test_gap_rows_keep_sheet_row_numbers() -> None:
    data = rows_xml([HEADER, ["A-1", "x", "y"], [], ["A-4", "z", "w"]])
    converted = xlsx_to_csv(Book(sheets=[Sheet("S", data)]).build())
    numbers = [row.row_number for row in iter_rows(converted.csv)]
    assert numbers == [2, 4]
    assert converted.row_count == 2


def test_missing_row_elements_become_blank_records() -> None:
    sheet = (
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>seller_sku</t></is></c></row>'
        '<row r="5"><c r="A5" t="inlineStr"><is><t>A-5</t></is></c></row></sheetData>'
    )
    converted = xlsx_to_csv(Book(sheets=[Sheet("S", sheet)]).build())
    assert converted.csv == b"seller_sku\r\n\r\n\r\n\r\nA-5\r\n"
    assert [row.row_number for row in iter_rows(converted.csv)] == [5]


# ---- 3, 4: which sheet ----


def _sheets() -> bytes:
    return Book(
        sheets=[
            Sheet("Hidden", rows_xml([["hidden"]]), state="hidden"),
            Sheet("Chart", chart=True),
            Sheet("Main", rows_xml([["main"]])),
            Sheet("Second", rows_xml([["second"]])),
        ]
    ).build()


def test_first_visible_worksheet_by_default() -> None:
    converted = xlsx_to_csv(_sheets())
    assert converted.sheet == "Main"
    assert converted.csv == b"main\r\n"
    assert converted.sheets == ["Main", "Second"]


def test_named_sheet_even_hidden() -> None:
    assert xlsx_to_csv(_sheets(), "Second").csv == b"second\r\n"
    hidden = xlsx_to_csv(_sheets(), "Hidden")
    assert hidden.csv == b"hidden\r\n"
    assert hidden.sheet == "Hidden"
    assert hidden.sheets == ["Main", "Second"]


@pytest.mark.parametrize("name", ["Missing", "main", "MAIN", "Chart", " Main"])
def test_unknown_or_case_different_name_refused(name: str) -> None:
    assert refused(_sheets(), name) == ("request", xlsx_file.UNKNOWN_SHEET)


def test_thirty_one_character_unicode_name() -> None:
    name = "उत्पाद सूची - दिसंबर 2026 ✓ अंतिम सूची"[:31]
    assert len(name) == 31
    data = Book(sheets=[Sheet("Other", rows_xml([["o"]])), Sheet(name, rows_xml([["u"]]))]).build()
    assert xlsx_to_csv(data, name).csv == b"u\r\n"
    assert refused(data, name[:-1])[0] == "request"


def test_long_sheet_name_refused() -> None:
    data = Book(sheets=[Sheet("x" * 32, rows_xml([["a"]]))]).build()
    assert refused(data) == ("file.row", xlsx_file.LONG_SHEET_NAME)


def test_no_visible_worksheet_refused() -> None:
    data = Book(
        sheets=[Sheet("H", rows_xml([["a"]]), state="hidden"), Sheet("C", chart=True)]
    ).build()
    assert refused(data) == ("file.row", xlsx_file.NO_VISIBLE_SHEET)
    assert xlsx_to_csv(data, "H").csv == b"a\r\n"


# ---- 5: formulas and errors ----


def test_cached_formula_values_and_errors() -> None:
    sheet = (
        '<sheetData><row r="1">'
        '<c r="A1"><f>1+1</f><v>2</v></c>'
        '<c r="B1"><f>NOW()</f></c>'
        '<c r="C1" t="e"><f>NA()</f><v>#N/A</v></c>'
        '<c r="D1" t="e"><v>#REF!</v></c>'
        '<c r="E1" t="str"><f t="shared" ref="E1:E2" si="0">"a"&amp;"b"</f><v>ab</v></c>'
        '<c r="F1"><f t="array" ref="F1">SUM(A1:A1)</f><v>2</v></c>'
        '<c r="G1" t="inlineStr"><is><t>#N/A</t></is></c>'
        '</row><row r="2"><c r="E2" t="str"><f t="shared" si="0"/><v>cd</v></c></row>'
        "</sheetData>"
    )
    assert sheet_rows(Book(sheets=[Sheet("S", sheet)]).build()) == [
        ["2", "", "", "", "ab", "2", "#N/A"],
        ["", "", "", "", "cd"],
    ]


# ---- 6: dates, including the 1904 system; number formats ----


@pytest.mark.parametrize(("date1904", "serial"), [(False, 46361), (True, 44899)])
def test_dates_in_both_epochs(date1904: bool, serial: int) -> None:
    sheet = (
        f'<sheetData><row r="1"><c r="A1" s="1"><v>{serial}</v></c>'
        f'<c r="B1" s="5"><v>{serial}.5</v></c></row></sheetData>'
    )
    data = Book(sheets=[Sheet("S", sheet)], date1904=date1904).build()
    assert sheet_rows(data) == [["2026-12-05", "2026-12-05T12:00:00"]]


def test_number_formats_from_styles() -> None:
    sheet = (
        '<sheetData><row r="1"><c r="A1" s="2"><v>42</v></c><c r="B1" s="3"><v>0.07</v></c>'
        '<c r="C1" s="4"><v>0.1234</v></c><c r="D1"><v>8901234567890</v></c>'
        '<c r="E1"><v>1399.0</v></c><c r="F1"><v>1E400</v></c><c r="G1" t="b"><v>1</v></c>'
        "</row></sheetData>"
    )
    assert sheet_rows(Book(sheets=[Sheet("S", sheet)]).build()) == [
        ["00042", "7", "12.34", "8901234567890", "1399", "Infinity", "TRUE"]
    ]


# ---- 7: string kinds ----


def test_inline_rich_and_shared_strings() -> None:
    sheet = (
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>inline</t></is></c>'
        '<c r="B1" t="inlineStr"><is><r><t>ri</t></r><r><rPr><b/></rPr><t>ch</t></r></is></c>'
        '<c r="C1" t="s"><v>0</v></c><c r="D1" t="s"><v>1</v></c></row></sheetData>'
    )
    shared = ["<si><t>shared</t></si>", "<si><r><t>sh</t></r><r><t>run</t></r></si>"]
    data = Book(sheets=[Sheet("S", sheet)], shared=shared).build()
    assert sheet_rows(data) == [["inline", "rich", "shared", "shrun"]]


# ---- 8: a lying dimension ----


def test_lying_dimension_is_ignored() -> None:
    sheet = rows_xml([HEADER, ["A-1", "b", "c"], ["A-2", "d", "e"]], dimension="A1:ZZZ1000000")
    converted = xlsx_to_csv(Book(sheets=[Sheet("S", sheet)]).build())
    assert converted.csv == csv_bytes([HEADER, ["A-1", "b", "c"], ["A-2", "d", "e"]])


# ---- 9: NUL and lone surrogates (B13) ----


def test_ooxml_escapes_stay_literal() -> None:
    # openpyxl 3.1.5 never decodes `_xHHHH_` on read, so `_x0000_` and `_xD800_` arrive as text
    sheet = rows_xml([["a_x0000_b", "c_xD800_d"]])
    assert sheet_rows(Book(sheets=[Sheet("S", sheet)]).build()) == [["a_x0000_b", "c_xD800_d"]]


class _FakeCell:
    def __init__(self, value: object) -> None:
        self.value = value
        self.data_type = "s"
        self.number_format = "General"
        self.is_date = False


class _FakeSheet:
    title = "S"
    sheet_state = "visible"

    def __init__(self, rows: list[list[object]]) -> None:
        self._rows = rows
        self.reset = False

    def reset_dimensions(self) -> None:
        self.reset = True

    def iter_rows(self) -> Any:
        return iter([tuple(_FakeCell(v) for v in row) for row in self._rows])


class _FakeBook:
    def __init__(self, sheet: _FakeSheet) -> None:
        self.worksheets = [sheet]
        self.closed = False

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize(
    ("value", "message"),
    [("a\x00b", xlsx_file.NUL_CELL), ("c\ud800d", xlsx_file.BAD_TEXT)],
)
def test_nul_and_lone_surrogate_refused(
    monkeypatch: pytest.MonkeyPatch, value: str, message: str
) -> None:
    book = _FakeBook(_FakeSheet([["seller_sku"], [value]]))
    monkeypatch.setattr(openpyxl, "load_workbook", lambda *a, **k: book)
    assert refused(Book().build()) == ("file.row", message)
    assert book.closed


# ---- 10: B11 pins ----


def test_reader_options_pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    sheets: list[_FakeSheet] = []
    real = openpyxl.load_workbook

    def spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        assert real(*args, **kwargs) is not None
        sheet = _FakeSheet([["seller_sku"], ["A-1"]])
        sheets.append(sheet)
        return _FakeBook(sheet)

    monkeypatch.setattr(openpyxl, "load_workbook", spy)
    assert xlsx_to_csv(Book().build()).csv == b"seller_sku\r\nA-1\r\n"
    assert calls == [{"read_only": True, "data_only": True, "keep_links": False}]
    assert sheets[0].reset


def test_workbook_closed_after_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    book = _FakeBook(_FakeSheet([["a"]] * (xlsx_file.MAX_SHEET_ROWS + 1)))
    monkeypatch.setattr(openpyxl, "load_workbook", lambda *a, **k: book)
    assert refused(Book().build()) == ("file.row", xlsx_file.TOO_MANY_ROWS)
    assert book.closed


# ---- malformed workbooks that pass the guard ----


@pytest.mark.parametrize(
    "sheet",
    [
        '<sheetData><row r="1"><c r="A1" s="999"><v>1</v></c></row></sheetData>',
        '<sheetData><row r="1"><c r="A1" t="s"><v>7</v></c></row></sheetData>',
        '<sheetData><row r="1"><c r="A1"><v>' + "9" * 5_000 + "</v></c></row></sheetData>",
        '<sheetData><row r="1"><c r="!!"><v>1</v></c></row></sheetData>',
        '<sheetData><row r="1"><c r="A1"><v>1</v></row></sheetData>',
        '<sheetData><row r="1"><c r="A1"><v>abc</v></c></row></sheetData>',
    ],
    ids=["bad-style", "bad-shared-index", "long-number", "bad-ref", "broken-xml", "not-a-number"],
)
def test_malformed_sheet_refused_as_not_readable(sheet: str) -> None:
    data = Book(sheets=[Sheet("S", sheet)], shared=["<si><t>a</t></si>"]).build()
    assert refused(data) == ("file.row", NOT_XLSX)


def test_broken_styles_refused_as_not_readable() -> None:
    parts = Book().parts()
    parts["xl/styles.xml"] = b'<styleSheet xmlns="x"><fills count="1"><fill/></fills></styleSheet>'
    assert refused(zip_parts(parts)) == ("file.row", NOT_XLSX)


def test_dates_render_as_iso_through_the_writer() -> None:
    rows: list[list[object]] = [
        ["d", "t"],
        [dt.date(2026, 12, 5), dt.datetime(2026, 12, 5, 8, 15, 0)],
    ]
    assert sheet_rows(written(rows)) == [["d", "t"], ["2026-12-05", "2026-12-05T08:15:00"]]


def test_csv_rows_have_no_error_for_simple_book() -> None:
    converted = xlsx_to_csv(written([HEADER, ["A-1", "b", "c"]]))
    assert list(iter_rows(converted.csv)) == [
        CsvRow(2, {"seller_sku": "A-1", "product_name": "b", "category": "c"})
    ]
