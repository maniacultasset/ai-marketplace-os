"""v2-2 T4 (AC7, AC8; D9, D12, D13, B13; reader switch, VD answer 19): one XLSX worksheet as
CSV bytes, through our own streaming reader.

Part 1 (T4): the reader. Part 2 (T5): limits, CSV parity, performance and memory bounds; the
large fixtures assert peak RSS in a fresh process (`tests/support/rss.py`). Workbooks are built in
memory: with openpyxl's writer (a dev-only dependency, the shape Excel and Sheets exports have),
or by hand (`tests/support/xlsx_books.py`) where the writer cannot store cached formula values,
error cells or a lying `<dimension>`.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import random
import time
import zipfile
from collections.abc import Callable, Sequence
from typing import Any
from xml.sax.saxutils import escape

import openpyxl
import pytest
from app.services.imports import xlsx_reader
from app.services.imports.csv_file import (
    MAX_CELL_CHARS,
    MAX_HEADER_CHARS,
    CsvRow,
    ImportFileError,
    iter_rows,
    parse_upload,
)
from app.services.imports.xlsx_cells import ERROR_CODES, cell_text
from app.services.imports.xlsx_reader import NOT_XLSX, xlsx_to_csv
from hypothesis import given, settings
from hypothesis import strategies as st
from mkos_schemas.codes import ErrorCode
from tests.support.cpu import assert_within
from tests.support.rss import peak_rss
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
    assert refused(_sheets(), name) == ("request", xlsx_reader.UNKNOWN_SHEET)


def test_thirty_one_character_unicode_name() -> None:
    name = "उत्पाद सूची - दिसंबर 2026 ✓ अंतिम सूची"[:31]
    assert len(name) == 31
    data = Book(sheets=[Sheet("Other", rows_xml([["o"]])), Sheet(name, rows_xml([["u"]]))]).build()
    assert xlsx_to_csv(data, name).csv == b"u\r\n"
    assert refused(data, name[:-1])[0] == "request"


def test_long_sheet_name_refused() -> None:
    data = Book(sheets=[Sheet("x" * 32, rows_xml([["a"]]))]).build()
    assert refused(data) == ("file.row", xlsx_reader.LONG_SHEET_NAME)


def test_no_visible_worksheet_refused() -> None:
    data = Book(
        sheets=[Sheet("H", rows_xml([["a"]]), state="hidden"), Sheet("C", chart=True)]
    ).build()
    assert refused(data) == ("file.row", xlsx_reader.NO_VISIBLE_SHEET)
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


# ---- 9: `_xHHHH_` escapes; NUL and lone surrogates (B13) ----


def test_ooxml_escapes_are_decoded() -> None:
    # Excel writes `_x000D_` for a carriage return; `_x005F_` escapes a literal underscore
    sheet = (
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>a_x000D_b</t></is></c>'
        '<c r="B1" t="s"><v>0</v></c><c r="C1" t="str"><v>_x0041__x005F_x0041_</v></c>'
        '<c r="D1" t="inlineStr"><is><t>_x00e9_ _xZZZZ_ _x41_</t></is></c></row></sheetData>'
    )
    data = Book(sheets=[Sheet("S", sheet)], shared=["<si><t>tab_x0009_end</t></si>"]).build()
    assert xlsx_to_csv(data).csv == b'"a\rb",tab\tend,A_x0041_,\xc3\xa9 _xZZZZ_ _x41_\r\n'


@pytest.mark.parametrize(
    ("text", "message"),
    [("a_x0000_b", xlsx_reader.NUL_CELL), ("c_xD800_d", xlsx_reader.BAD_TEXT)],
)
@pytest.mark.parametrize("kind", ["inline", "shared"])
def test_nul_and_lone_surrogate_refused(text: str, message: str, kind: str) -> None:
    if kind == "inline":
        cell = f'<c r="A2" t="inlineStr"><is><t>{text}</t></is></c>'
        book = Book(
            sheets=[
                Sheet(
                    "S",
                    f'<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c></row><row r="2">{cell}</row></sheetData>',
                )
            ]
        )
    else:
        sheet = '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData>'
        book = Book(sheets=[Sheet("S", sheet)], shared=[f"<si><t>{text}</t></si>"])
    assert refused(book.build()) == ("file.row", message)


def test_escape_decoding_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_reader, "decode_escapes", lambda text: text)
    sheet = '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>a_x0000_b</t></is></c></row></sheetData>'
    assert xlsx_to_csv(Book(sheets=[Sheet("S", sheet)]).build()).csv == b"a_x0000_b\r\n"


# ---- 10: phonetic runs, sparse cells, typed cells ----


def test_phonetic_runs_are_left_out() -> None:
    sheet = (
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>kan</t><r><t>ji</t></r>'
        '<rPh sb="0" eb="1"><t>KANA</t></rPh></is></c><c r="B1" t="s"><v>0</v></c></row>'
        "</sheetData>"
    )
    shared = ['<si><r><t>sh</t></r><rPh sb="0" eb="1"><t>X</t></rPh><t>ared</t></si>']
    assert sheet_rows(Book(sheets=[Sheet("S", sheet)], shared=shared).build()) == [
        ["kanji", "shared"]
    ]


def test_sparse_cells_are_padded_to_the_last_cell() -> None:
    sheet = (
        '<sheetData><row r="1"><c r="B1"><v>2</v></c><c r="E1"><v>5</v></c></row>'
        '<row r="2"><c r="C2"/></row></sheetData>'
    )
    assert xlsx_to_csv(Book(sheets=[Sheet("S", sheet)]).build()).csv == b",2,,,5\r\n,,\r\n"


def test_iso_date_cell_and_time_only_serial() -> None:
    sheet = (
        '<sheetData><row r="1"><c r="A1" t="d"><v>2026-12-05T10:30:00</v></c>'
        '<c r="B1" s="5"><v>0.75</v></c><c r="C1" s="1"><v>60</v></c><c r="D1" s="1"><v>61</v></c>'
        '<c r="E1" s="1"><v>9999999</v></c></row></sheetData>'
    )
    assert sheet_rows(Book(sheets=[Sheet("S", sheet)]).build()) == [
        ["2026-12-05T10:30:00", "18:00:00", "1900-02-28", "1900-03-01", ""]
    ]


def test_cells_match_openpyxl_on_a_written_workbook() -> None:
    # the reader against openpyxl (a dev-only oracle) on one workbook of every common type
    rows: list[list[object]] = [
        ["text", "int", "float", "bool", "date", "datetime", "empty", "formula"],
        [
            "Kurta",
            1399,
            1099.5,
            True,
            dt.date(2026, 12, 5),
            dt.datetime(2026, 12, 5, 8, 15),
            None,
            "=1+1",
        ],
        [
            "  x  ",
            -7,
            0.1,
            False,
            dt.date(1999, 1, 1),
            dt.datetime(2000, 2, 29, 23, 59, 59),
            None,
            None,
        ],
    ]
    data = written(rows)
    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    sheet = book.worksheets[0]
    sheet.reset_dimensions()  # pad each row to its own last cell, as the reader does
    oracle = [
        [cell_text(c.value, c.number_format or "General", is_date=bool(c.is_date)) for c in row]
        for row in sheet.iter_rows()
    ]
    book.close()
    assert sheet_rows(data) == oracle


# ---- malformed workbooks ----


@pytest.mark.parametrize(
    "sheet",
    [
        '<sheetData><row r="1"><c r="A1" s="999"><v>1</v></c></row></sheetData>',
        '<sheetData><row r="1"><c r="A1" t="s"><v>7</v></c></row></sheetData>',
        '<sheetData><row r="1"><c r="A1"><v>' + "9" * 5_000 + "</v></c></row></sheetData>",
        '<sheetData><row r="1"><c r="!!"><v>1</v></c></row></sheetData>',
        '<sheetData><row r="1"><c r="A1"><v>1</v></row></sheetData>',
        '<sheetData><row r="1"><c r="A1"><v>abc</v></c></row></sheetData>',
        '<sheetData><row r="1"><c r="A1" s="-1"><v>1</v></c></row></sheetData>',
        '<sheetData><row r="1"><c r="A1" t="s"><v>-1</v></c></row></sheetData>',
        '<sheetData><row r="1"><c r="A1" t="b"><v>yes</v></c></row></sheetData>',
        '<sheetData><row r="1"><c r="A1" t="d"><v>not a date</v></c></row></sheetData>',
        '<sheetData><row r="1"><c r="A1" t="x"><v>1</v></c></row></sheetData>',
        '<sheetData><row r="x"><c r="A1"><v>1</v></c></row></sheetData>',
    ],
    ids=[
        "bad-style",
        "bad-shared-index",
        "long-number",
        "bad-ref",
        "broken-xml",
        "not-a-number",
        "negative-style",
        "negative-shared-index",
        "bad-boolean",
        "bad-iso-date",
        "unknown-type",
        "bad-row-number",
    ],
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


# ==== Part 2 (T5): limits, CSV parity, performance and memory (AC7, AC10; B15) ====

MiB = 1024 * 1024


def _rnd(seed: int) -> random.Random:
    return random.Random(seed)  # noqa: S311 - fixture data, not a secret


def grid(rows: Sequence[Sequence[str]]) -> bytes:
    """A workbook of inline-string rows with no cell references (compact for large sheets)."""
    body = "".join(
        "<row>"
        + "".join(
            f'<c t="inlineStr"><is><t>{escape(value)}</t></is></c>' if value else "<c/>"
            for value in row
        )
        + "</row>"
        for row in rows
    )
    return Book(sheets=[Sheet("S", f"<sheetData>{body}</sheetData>")]).build()


def digit_grid(row_count: int, columns: int, seed: int = 1) -> bytes:
    """`row_count` rows of `columns` one-digit numbers (random, so deflate stays under 100:1)."""
    rnd = _rnd(seed)
    digits = [f"<c><v>{d}</v></c>" for d in range(10)]
    body = "".join(
        "<row>" + "".join(rnd.choices(digits, k=columns)) + "</row>" for _ in range(row_count)
    )
    return Book(sheets=[Sheet("S", f"<sheetData>{body}</sheetData>")]).build()


RecordProperty = Callable[[str, object], None]


def _record(record_property: RecordProperty, seconds: float, peak: int) -> None:
    """The measured time and peak RSS growth, in the test report (`-rA` / junit), not on
    stdout."""
    record_property("seconds", round(seconds, 2))
    record_property("peak_mib", round(peak / MiB, 1))


def timed_peak(data: bytes, sheet: str | None = None) -> tuple[float, int, object]:
    """Seconds for one conversion in this process, then the peak RSS growth of a second one in a
    fresh process (B15: what one parse costs, measured as the operating system sees it)."""
    start = time.perf_counter()
    try:
        outcome: object = xlsx_to_csv(data, sheet)
    except ImportFileError as error:
        outcome = error
    seconds = time.perf_counter() - start
    rss = peak_rss(data, sheet)
    expected = "accepted" if isinstance(outcome, xlsx_reader.XlsxConverted) else None
    if expected is not None:
        assert rss.outcome == expected
    return seconds, rss.growth, outcome


# ---- 1: row limit is the CSV's own ----


def _rows(count: int) -> list[list[str]]:
    return [HEADER] + [[f"A-{i}", "Kurta", "kurtas"] for i in range(count)]


def test_ten_thousand_rows_pass_and_one_more_is_the_csv_refusal() -> None:
    ok = xlsx_to_csv(grid(_rows(10_000)))
    assert parse_upload(ok.csv).row_count == 10_000
    over = xlsx_to_csv(grid(_rows(10_001))).csv
    with pytest.raises(ImportFileError) as from_xlsx:
        parse_upload(over)
    with pytest.raises(ImportFileError) as from_csv:
        parse_upload(csv_bytes(_rows(10_001)))
    assert from_xlsx.value.report == from_csv.value.report


# ---- 2: column limits ----


def _header(width: int) -> list[str]:
    return ["seller_sku", "product_name", "category"] + [f"bullet_{i}" for i in range(1, width - 2)]


def test_header_of_256_columns_passes_257_is_the_csv_refusal() -> None:
    wide = [f"col_{i}" for i in range(256)]
    assert parse_upload(xlsx_to_csv(grid([wide, ["x"] * 256])).csv).columns == wide
    over = [f"col_{i}" for i in range(257)]
    converted = xlsx_to_csv(grid([over, ["x"] * 257])).csv
    with pytest.raises(ImportFileError) as from_xlsx:
        parse_upload(converted)
    with pytest.raises(ImportFileError) as from_csv:
        parse_upload(csv_bytes([over, ["x"] * 257]))
    assert from_xlsx.value.report == from_csv.value.report
    assert from_xlsx.value.report.errors[0].field == "file.header"


def test_row_wider_than_header_is_a_row_error() -> None:
    header = _header(64)
    rows = [header, ["A-1"] + ["v"] * 299, ["A-2", "Kurta", "kurtas"]]
    converted = xlsx_to_csv(grid(rows)).csv
    parse_upload(converted)
    parsed = list(iter_rows(converted))
    assert parsed == list(iter_rows(csv_bytes(rows)))
    assert parsed[0].row_number == 2
    assert parsed[0].error == (
        ErrorCode.VALUE_NOT_ALLOWED,
        "the row has more cells than the header",
    )
    assert parsed[1].error is None


def test_cell_past_column_1024_refused_before_any_parse() -> None:
    sheet = (
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c>'
        '<c r="AMK1" t="inlineStr"><is><t>far</t></is></c></row></sheetData>'
    )
    assert refused(Book(sheets=[Sheet("S", sheet)]).build()) == (
        "file.row",
        xlsx_reader.TOO_MANY_COLUMNS,
    )
    at_cap = sheet.replace('r="AMK1"', 'r="AMJ1"')  # column 1,024
    assert xlsx_to_csv(Book(sheets=[Sheet("S", at_cap)]).build()).csv.endswith(b",far\r\n")


# ---- 2b: bomb guards (B15) ----


def test_full_width_ten_thousand_rows_pass_the_cell_guard(record_property: RecordProperty) -> None:
    data = digit_grid(10_001, 256)  # a header row and 10,000 rows: 2,560,256 cells
    seconds, peak, outcome = timed_peak(data)
    assert isinstance(outcome, xlsx_reader.XlsxConverted), outcome
    assert outcome.row_count == 10_000
    assert len(outcome.csv) < xlsx_reader.MAX_CSV_BYTES
    _record(record_property, seconds, peak)
    assert_within(seconds, 150)  # machine-relative: CI runs four xdist workers on a small runner
    assert peak <= 200 * MiB


def _sparse(rows: int) -> bytes:
    body = "".join(f'<row r="{r}"><c r="AMJ{r}"><v>1</v></c></row>' for r in range(1, rows + 1))
    return Book(sheets=[Sheet("S", f"<sheetData>{body}</sheetData>")]).build()


def test_sparse_sheet_hits_the_cell_cap_fast(record_property: RecordProperty) -> None:
    # one cell in column 1,024 a row: 2,560 rows are exactly 2,621,440 cells, 2,561 one row over
    assert xlsx_to_csv(_sparse(2_560)).row_count == 2_559
    seconds, peak, outcome = timed_peak(_sparse(2_600))
    assert isinstance(outcome, ImportFileError)
    assert outcome.report.errors[0].message == xlsx_reader.TOO_MANY_CELLS
    _record(record_property, seconds, peak)
    assert seconds < 5
    assert peak <= 200 * MiB


def test_shared_strings_at_their_caps(record_property: RecordProperty) -> None:
    rnd = _rnd(5)
    alphabet = [chr(0x4E00 + i) for i in range(1_000)]
    count = xlsx_reader.MAX_SHARED_STRINGS
    # 1,000,000 entries of 3 CJK characters: 25,000,000 bytes, just under the 24 MiB cap
    shared = [f"<si><t>{''.join(rnd.choices(alphabet, k=3))}</t></si>" for _ in range(count)]
    pool = [f'<c t="s"><v>{rnd.randrange(count)}</v></c>' for _ in range(4_096)]
    body = "".join("<row>" + "".join(rnd.choices(pool, k=64)) + "</row>" for _ in range(1_000))
    data = Book(sheets=[Sheet("S", f"<sheetData>{body}</sheetData>")], shared=shared).build()
    sst = zipfile.ZipFile(io.BytesIO(data)).getinfo("xl/sharedStrings.xml").file_size
    assert 23 * MiB < sst <= xlsx_reader.MAX_SHARED_STRINGS_BYTES
    seconds, peak, outcome = timed_peak(data)
    assert isinstance(outcome, xlsx_reader.XlsxConverted), outcome
    _record(record_property, seconds, peak)
    assert_within(seconds, 150)  # machine-relative: CI runs four xdist workers on a small runner
    assert peak <= 200 * MiB


# ---- 3, 4: cell and header length are the CSV's rules ----


def test_long_cell_is_a_row_error_and_the_file_goes_on() -> None:
    rows = [HEADER, ["A-1", "x" * (MAX_CELL_CHARS + 1), "k"], ["A-2", "ok", "k"]]
    converted = xlsx_to_csv(grid(rows)).csv
    parse_upload(converted)
    parsed = list(iter_rows(converted))
    assert parsed[0].error is not None
    assert parsed[0].error[0] is ErrorCode.FIELD_TOO_LONG
    assert parsed[1].cells["seller_sku"] == "A-2"


def test_header_over_max_chars_is_the_header_refusal() -> None:
    rnd = _rnd(3)
    header = [f"h{i}" + "".join(rnd.choices("abcdefghij", k=4_000)) for i in range(10)]
    assert sum(len(h) + 1 for h in header) > MAX_HEADER_CHARS
    with pytest.raises(ImportFileError) as caught:
        parse_upload(xlsx_to_csv(grid([header, ["a"] * 10])).csv)
    assert caught.value.report.errors[0].field == "file.header"


# ---- 5, 6: row cap while streaming, CSV size ----


def test_cell_at_row_one_million_refused_fast() -> None:
    sheet = (
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c></row>'
        '<row r="1000000"><c r="A1000000"><v>1</v></c></row></sheetData>'
    )
    start = time.perf_counter()
    assert refused(Book(sheets=[Sheet("S", sheet)]).build()) == (
        "file.row",
        xlsx_reader.TOO_MANY_ROWS,
    )
    assert time.perf_counter() - start < 2


def test_row_20000_passes_the_row_cap() -> None:
    sheet = (
        '<sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>sku</t></is></c></row>'
        '<row r="20000"><c r="A20000"><v>1</v></c></row></sheetData>'
    )
    converted = xlsx_to_csv(Book(sheets=[Sheet("S", sheet)]).build())
    assert [row.row_number for row in iter_rows(converted.csv)] == [20_000]


def test_csv_over_ten_mib_refused() -> None:
    rnd = _rnd(9)
    letters = "abcdefghijklmnopqrstuvwxyz"
    rows = [HEADER] + [
        ["".join(rnd.choices(letters, k=1_800)) for _ in range(3)] for _ in range(2_000)
    ]
    assert refused(grid(rows)) == ("file.row", xlsx_reader.TOO_LARGE_CSV)


# ---- 7: CSV parity [property] ----

# openpyxl writes text that starts with `=` as a formula and an error code (`#VALUE!`) as an error
# cell, which our reader blanks (D10): neither is the text a seller typed, so neither is drawn.
_TEXT = st.text(
    alphabet=st.characters(
        blacklist_categories=("Cs", "Cc"),
        blacklist_characters="\r\ufffe\uffff",
        min_codepoint=32,
    ),
    max_size=20,
).filter(lambda s: not s.startswith("=") and s not in ERROR_CODES)
_CELL = st.one_of(
    _TEXT,
    st.integers(min_value=-(10**15), max_value=10**15),
    st.decimals(
        min_value=-(10**9), max_value=10**9, places=2, allow_nan=False, allow_infinity=False
    ).map(float),
    st.booleans(),
    st.dates(min_value=dt.date(1900, 3, 1), max_value=dt.date(9999, 12, 31)),
)
_TABLE = st.integers(min_value=1, max_value=10).flatmap(
    lambda width: st.lists(st.lists(_CELL, min_size=width, max_size=width), min_size=1, max_size=20)
)


def _expected_text(value: object) -> str:
    return cell_text(value, "General", is_date=isinstance(value, dt.date))


@settings(deadline=None, max_examples=60)
@given(_TABLE)
def test_xlsx_and_csv_give_the_same_rows(table: list[list[object]]) -> None:
    expected = csv_bytes([[_expected_text(v) for v in row] for row in table])
    converted = xlsx_to_csv(written(table)).csv
    assert list(iter_rows(converted)) == list(iter_rows(expected))


# ---- 8: performance and memory on 10,000 x 64 distinct strings (AC10; B15) ----


def test_ten_thousand_by_sixty_four_distinct_strings(record_property: RecordProperty) -> None:
    rnd = _rnd(11)
    letters = "abcdefghijklmnopqrstuvwxyz"
    count = 10_000 * 64
    shared = [f"<si><t>{i:07d}{''.join(rnd.choices(letters, k=8))}</t></si>" for i in range(count)]
    header = "<row>" + "".join(f'<c t="inlineStr"><is><t>c{i}</t></is></c>' for i in range(64))
    body = [header + "</row>"]
    for r in range(10_000):
        body.append(
            "<row>" + "".join(f'<c t="s"><v>{r * 64 + c}</v></c>' for c in range(64)) + "</row>"
        )
    data = Book(
        sheets=[Sheet("S", "<sheetData>" + "".join(body) + "</sheetData>")], shared=shared
    ).build()
    sst = zipfile.ZipFile(io.BytesIO(data)).getinfo("xl/sharedStrings.xml").file_size
    assert 18 * MiB < sst < xlsx_reader.MAX_SHARED_STRINGS_BYTES
    seconds, peak, outcome = timed_peak(data)
    assert isinstance(outcome, xlsx_reader.XlsxConverted), outcome
    assert outcome.row_count == 10_000
    assert parse_upload(outcome.csv).row_count == 10_000
    _record(record_property, seconds, peak)
    record_property("shared_strings_mib", round(sst / MiB, 1))
    assert peak >= len(outcome.csv)  # the probe sees the conversion: it holds the CSV at least
    assert_within(seconds, 150)  # machine-relative: CI runs four xdist workers on a small runner
    assert peak <= 200 * MiB
