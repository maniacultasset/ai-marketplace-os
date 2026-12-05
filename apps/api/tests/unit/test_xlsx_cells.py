"""v2-2 T3 (AC9; D10, D11, B13; reader switch, VD answer 19): one XLSX cell value, and the text
a CSV cell would carry. The value rules (date epochs, date and duration formats, built-in formats,
`_xHHHH_` escapes, typed cells) were openpyxl's before the reader switch; openpyxl stays a
dev-only oracle here."""

from __future__ import annotations

import datetime as dt
import math

import pytest
from app.services.imports.csv_file import ImportFileError
from app.services.imports.xlsx_cells import (
    BUILTIN_FORMATS,
    ERROR_CODES,
    CellError,
    cell_text,
    cell_value,
    decode_escapes,
    from_serial,
    is_date_format,
    is_duration_format,
    number_format,
)
from hypothesis import given
from hypothesis import strategies as st
from openpyxl.cell.cell import ERROR_CODES as OPENPYXL_ERROR_CODES
from openpyxl.styles import numbers as openpyxl_numbers
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, from_excel


@pytest.mark.parametrize(
    ("value", "number_format", "expected"),
    [
        (None, "General", ""),
        ("Kurta, cotton", "General", "Kurta, cotton"),
        ("  ", "General", "  "),
        (True, "General", "TRUE"),
        (False, "General", "FALSE"),
        (dt.datetime(2026, 12, 5), "yyyy-mm-dd", "2026-12-05"),
        (dt.datetime(2026, 12, 5, 9, 30, 15), "yyyy-mm-dd hh:mm:ss", "2026-12-05T09:30:15"),
        (dt.datetime(2026, 12, 5, 9, 30, 15, 999_000), "General", "2026-12-05T09:30:15"),
        (dt.date(2026, 1, 31), "yyyy-mm-dd", "2026-01-31"),
        (dt.time(7, 5, 3), "hh:mm:ss", "07:05:03"),
        (1399, "General", "1399"),
        (1399.0, "General", "1399"),
        (8901234567890.0, "General", "8901234567890"),
        (1099.5, "General", "1099.5"),
        (0.1, "General", "0.1"),
        (1.5e-7, "General", "0.00000015"),
        (42, "00000", "00042"),
        (42.0, "00000", "00042"),
        (-42, "00000", "-0042"),
        (42.5, "00000", "42.5"),
        (0.12, "0%", "12"),
        (0.07, "0%", "7"),
        (0.1234, "0.00%", "12.34"),
        (math.nan, "General", "NaN"),
        (math.inf, "General", "Infinity"),
        (-math.inf, "General", "-Infinity"),
        (CellError("#N/A"), "General", ""),
        (CellError("#REF!"), "General", ""),
        (CellError("#DIV/0!"), "General", ""),
    ],
)
def test_rules(value: object, number_format: str, expected: str) -> None:
    is_date = isinstance(value, dt.date | dt.time)
    assert cell_text(value, number_format, is_date=is_date) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0"),
        (-0.0, "0"),
        (0.0, "0"),
        (1e15, "1" + "0" * 15),
        (2**53 + 1, "9007199254740993"),
        (-(2**70), str(-(2**70))),
        (1e22, "1" + "0" * 22),
    ],
)
def test_number_boundaries(value: float, expected: str) -> None:
    text = cell_text(value, "General", is_date=False)
    assert text == expected
    assert "e" not in text.lower()


@pytest.mark.parametrize("text", ["été", "مرحبا abc", "‏שלום", "\t \n"])
def test_strings_verbatim(text: str) -> None:
    assert cell_text(text, "General", is_date=False) == text


def test_error_text_typed_by_the_seller_stays() -> None:
    # a string cell holding "#N/A" is the seller's text; only an error-typed cell is blanked
    assert cell_text("#N/A", "General", is_date=False) == "#N/A"
    assert set(ERROR_CODES) >= {"#N/A", "#REF!", "#DIV/0!", "#VALUE!", "#NAME?", "#NUM!", "#NULL!"}


def test_date_cells_ignore_number_rules() -> None:
    assert cell_text(45000, "0%", is_date=True) == "45000"
    assert cell_text(42, "00000", is_date=True) == "42"


def test_duration_is_refused() -> None:
    with pytest.raises(ImportFileError) as caught:
        cell_text(dt.timedelta(hours=26), "[h]:mm:ss", is_date=True)
    item = caught.value.report.errors[0]
    assert item.field == "file.row"
    assert "26" not in item.message


def test_unknown_type_is_a_bug() -> None:
    with pytest.raises(TypeError):
        cell_text(object(), "General", is_date=False)


@given(st.floats(allow_nan=False, allow_infinity=False))
def test_float_round_trips_without_exponent(value: float) -> None:
    text = cell_text(value, "General", is_date=False)
    assert float(text) == value
    assert "e" not in text and "E" not in text


@given(st.text())
def test_any_string_is_verbatim(value: str) -> None:
    assert cell_text(value, "General", is_date=False) == value
    assert cell_text(value, "0%", is_date=False) == value


# ---- value rules taken over from openpyxl (reader switch) ----


def test_error_codes_and_builtin_formats_match_openpyxl() -> None:
    assert tuple(OPENPYXL_ERROR_CODES) == ERROR_CODES
    assert openpyxl_numbers.BUILTIN_FORMATS == BUILTIN_FORMATS


def test_number_format_prefers_the_workbook_then_builtins_then_general() -> None:
    assert number_format(14, {}) == "mm-dd-yy"
    assert number_format(14, {14: "0.0"}) == "0.0"
    assert number_format(164, {164: "00000"}) == "00000"
    assert number_format(30, {}) == "General"  # a locale-dependent id openpyxl also lacks
    assert number_format(999, {}) == "General"


FORMATS = [
    "General",
    "0",
    "0.00%",
    "00000",
    "yyyy-mm-dd",
    "mm-dd-yy",
    "d-mmm",
    "h:mm AM/PM",
    "[h]:mm:ss",
    "[mm]:ss",
    "[ss].0",
    "mm:ss",
    '"Date: "0',
    "[Red]0.00",
    "[$-409]yyyy-mm-dd",
    r"0\d",
    "0_d",
    "#,##0;[Red]-#,##0;yyyy",
    "@",
    "dd/mm/yyyy;@",
]


@pytest.mark.parametrize("fmt", FORMATS)
def test_date_and_duration_formats_match_openpyxl(fmt: str) -> None:
    assert is_date_format(fmt) == openpyxl_numbers.is_date_format(fmt)
    assert is_duration_format(fmt) == openpyxl_numbers.is_timedelta_format(fmt)


@pytest.mark.parametrize("fmt_id", sorted(BUILTIN_FORMATS))
def test_builtin_date_formats_match_openpyxl(fmt_id: int) -> None:
    fmt = BUILTIN_FORMATS[fmt_id]
    assert is_date_format(fmt) == openpyxl_numbers.is_date_format(fmt)


@pytest.mark.parametrize(
    "serial", [0, 0.5, 0.999999, 1, 59, 59.5, 60, 61, 1000.25, 46361, 46361.123456, 2958465.9]
)
@pytest.mark.parametrize("date1904", [False, True])
def test_serials_match_openpyxl(serial: float, date1904: bool) -> None:
    assert from_serial(serial, date1904=date1904, duration=False) == _oracle(serial, date1904)


def _oracle(serial: float, date1904: bool) -> object:
    """openpyxl's value; its reader turns an out-of-range serial into a `#VALUE!` error cell."""
    try:
        return from_excel(serial, MAC_EPOCH if date1904 else WINDOWS_EPOCH)
    except (OverflowError, ValueError):
        return CellError("#VALUE!")


@given(st.floats(min_value=-693_000, max_value=2_958_465, allow_nan=False), st.booleans())
def test_any_serial_matches_openpyxl(serial: float, date1904: bool) -> None:
    assert from_serial(serial, date1904=date1904, duration=False) == _oracle(serial, date1904)


def test_serial_outside_the_calendar_is_an_error_cell() -> None:
    assert from_serial(1e12, date1904=False, duration=False) == CellError("#VALUE!")
    assert from_serial(-1e12, date1904=True, duration=False) == CellError("#VALUE!")
    assert cell_text(CellError("#VALUE!"), "yyyy-mm-dd", is_date=True) == ""


def test_duration_serial_is_a_timedelta() -> None:
    assert from_serial(1.75, date1904=False, duration=True) == dt.timedelta(hours=42)
    assert from_excel(1.75, WINDOWS_EPOCH, timedelta=True) == dt.timedelta(hours=42)


@pytest.mark.parametrize(
    ("kind", "raw", "fmt", "is_date", "expected"),
    [
        ("n", "1399", "General", False, (1399, False)),
        ("n", "1399.0", "General", False, (1399.0, False)),
        ("n", "1E+400", "General", False, (math.inf, False)),
        ("n", "46361", "yyyy-mm-dd", True, (dt.datetime(2026, 12, 5), True)),
        ("n", "0.5", "h:mm", True, (dt.time(12, 0), True)),
        ("n", "1.75", "[h]:mm", True, (dt.timedelta(hours=42), True)),
        ("n", "1e12", "yyyy-mm-dd", True, (CellError("#VALUE!"), False)),
        ("b", "1", "General", False, (True, False)),
        ("b", "0", "General", False, (False, False)),
        ("e", "#N/A", "General", False, (CellError("#N/A"), False)),
        ("d", "2026-12-05T10:30:00", "General", False, (dt.datetime(2026, 12, 5, 10, 30), True)),
        ("n", None, "General", False, (None, False)),
        ("x", None, "General", False, (None, False)),
    ],
)
def test_cell_values(
    kind: str, raw: str | None, fmt: str, is_date: bool, expected: tuple[object, bool]
) -> None:
    assert cell_value(kind, raw, fmt, is_date=is_date, date1904=False) == expected


@pytest.mark.parametrize(
    ("kind", "raw"),
    [("n", "abc"), ("n", "9" * 5_000), ("b", "yes"), ("d", "soon"), ("x", "1")],
)
def test_malformed_cell_values_raise(kind: str, raw: str) -> None:
    with pytest.raises(ValueError):
        cell_value(kind, raw, "General", is_date=False, date1904=False)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("plain", "plain"),
        ("a_x000D_b", "a\rb"),
        ("_x0041_", "A"),
        ("_x005F_x0041_", "_x0041_"),
        ("_x00e9__x00E9_", "éé"),
        ("_x41_ _xZZZZ_ _x0041", "_x41_ _xZZZZ_ _x0041"),
        ("_x0000_", "\x00"),
        ("_xD800_", "\ud800"),
    ],
)
def test_escapes_are_decoded(text: str, expected: str) -> None:
    assert decode_escapes(text) == expected


def test_escape_free_text_is_returned_as_is() -> None:
    text = "no escapes here"
    assert decode_escapes(text) is text
