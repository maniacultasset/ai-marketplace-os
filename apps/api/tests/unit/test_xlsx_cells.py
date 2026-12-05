"""v2-2 T3 (AC9; D10, D11, B13): one XLSX cell value as the text a CSV cell would carry."""

from __future__ import annotations

import datetime as dt
import math

import pytest
from app.services.imports.csv_file import ImportFileError
from app.services.imports.xlsx_cells import ERROR_CODES, CellError, cell_text
from hypothesis import given
from hypothesis import strategies as st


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
