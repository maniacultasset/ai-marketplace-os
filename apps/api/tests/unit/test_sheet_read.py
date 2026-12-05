"""v2-2 T8 (AC12): the sheet read's own bounds. A workbook with more visible sheets than
`SheetRead` may list, or a chosen sheet with an empty name, is a 422 `IMPORT_FAILED` file report,
never a response the model refuses (a 500); a CSV body is refused the same way."""

from __future__ import annotations

import uuid

import pytest
from app.api.v1.schemas.imports import SheetRead
from app.services.imports import sheet_read
from app.services.imports.csv_file import ImportFileError
from tests.support.xlsx_books import Book, Sheet, rows_xml

TENANT = uuid.uuid4()
TABLE = [["a"], ["1"]]


def book(*names: str) -> bytes:
    return Book(sheets=[Sheet(name, rows_xml(TABLE)) for name in names]).build()


async def message(data: bytes, sheet: str | None = None) -> str:
    with pytest.raises(ImportFileError) as caught:
        await sheet_read.read_sheet(TENANT, data, sheet)
    return caught.value.report.errors[0].message


async def test_255_sheets_read_and_fit_the_answer() -> None:
    converted = await sheet_read.read_sheet(TENANT, book(*(f"S{n}" for n in range(255))), None)
    SheetRead(sheets=converted.sheets, sheet=converted.sheet, csv=converted.csv.decode())


async def test_256_sheets_are_refused() -> None:
    assert await message(book(*(f"S{n}" for n in range(256)))) == sheet_read.TOO_MANY_SHEETS


async def test_a_nameless_sheet_is_refused() -> None:
    assert await message(book("")) == sheet_read.NAMELESS_SHEET


async def test_a_csv_is_refused() -> None:
    assert await message(b"a,b\r\n1,2\r\n") == sheet_read.NOT_XLSX_UPLOAD
