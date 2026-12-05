"""Zip-level refusals of the stdlib XLSX reader (v2-2 T2+T4 reader switch; AC11).

An opened member with the zip encryption flag, and a member in a compression method the
standard library cannot read (Deflate64), are both refused with a fixed message and no echo.
"""

from __future__ import annotations

import io
import zipfile

import pytest
from app.services.imports import xlsx_reader
from app.services.imports.csv_file import ImportFileError
from app.services.imports.xlsx_reader import xlsx_to_csv
from tests.support.xlsx_books import Book, zip_parts

SHEET = "xl/worksheets/sheet1.xml"


def _patch_member(
    data: bytes, name: str, *, flag: int | None = None, method: int | None = None
) -> bytes:
    """Rewrite one member's general-purpose flag or method in both its local and central header."""
    blob = bytearray(data)
    info = zipfile.ZipFile(io.BytesIO(data)).getinfo(name)
    local = info.header_offset
    raw = name.encode()
    central = 0
    while True:
        central = blob.index(b"PK\x01\x02", central)
        length = int.from_bytes(blob[central + 28 : central + 30], "little")
        if bytes(blob[central + 46 : central + 46 + length]) == raw:
            break
        central += 4
    if flag is not None:
        blob[local + 6 : local + 8] = flag.to_bytes(2, "little")
        blob[central + 8 : central + 10] = flag.to_bytes(2, "little")
    if method is not None:
        blob[local + 8 : local + 10] = method.to_bytes(2, "little")
        blob[central + 10 : central + 12] = method.to_bytes(2, "little")
    return bytes(blob)


def _refusal(data: bytes) -> tuple[str, str]:
    with pytest.raises(ImportFileError) as error:
        xlsx_to_csv(data)
    item = error.value.report.errors[0]
    return item.field, item.message


@pytest.mark.parametrize("name", [SHEET, "xl/workbook.xml", "xl/_rels/workbook.xml.rels"])
def test_opened_member_with_the_encryption_flag_is_refused(name: str) -> None:
    data = _patch_member(zip_parts(Book().parts()), name, flag=0x1)
    assert _refusal(data) == ("file.row", xlsx_reader.MACRO)


def test_member_in_deflate64_is_refused_as_unreadable() -> None:
    data = _patch_member(zip_parts(Book().parts()), SHEET, method=9)
    assert _refusal(data) == ("file.row", xlsx_reader.NOT_XLSX)


def test_clean_book_still_reads_after_a_no_op_patch() -> None:
    data = _patch_member(zip_parts(Book().parts()), SHEET, flag=0)
    assert xlsx_to_csv(data).csv == b"a\r\n"
