"""Independent attacks on the XLSX reader (v2-2 T2-T4; AC7, AC9, AC11, B13).

Cases the implementer's files do not cover: other zip compression methods (refused), row and cell
references that disagree or are missing, a duration and an overflowing number read through the
whole reader, and refusal messages that must never echo the cell. Fixtures are built in memory.
"""

from __future__ import annotations

import io
import zipfile

import pytest
from app.services.imports.csv_file import ImportFileError, iter_rows
from app.services.imports.xlsx_cells import DURATION
from app.services.imports.xlsx_reader import DTD, NOT_XLSX, RATIO, xlsx_to_csv
from tests.support.xlsx_books import MAIN_NS, STYLES, XML_DECL, Book, Sheet, cell_xml, zip_parts

COMPRESSIONS = [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA]
MiB = 1024 * 1024


def _message(error: pytest.ExceptionInfo[ImportFileError]) -> tuple[str, str]:
    item = error.value.report.errors[0]
    return item.field, item.message


@pytest.mark.parametrize("compression", COMPRESSIONS)
def test_other_compression_methods_are_refused(compression: int) -> None:
    # zipfile inflates bzip2 and LZMA with no output limit, so the caps could not run in time
    with pytest.raises(ImportFileError) as error:
        xlsx_to_csv(zip_parts(Book().parts(), compression))
    assert _message(error) == ("file.row", NOT_XLSX)


@pytest.mark.parametrize("compression", COMPRESSIONS)
def test_one_member_in_another_method_is_refused(compression: int) -> None:
    parts = Book().parts()
    archive = zipfile.ZipFile(io.BytesIO(zip_parts(parts)))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as out:
        for name in archive.namelist():
            method = compression if name == "xl/worksheets/sheet1.xml" else zipfile.ZIP_DEFLATED
            out.writestr(name, archive.read(name), compress_type=method)
    with pytest.raises(ImportFileError) as error:
        xlsx_to_csv(buffer.getvalue())
    assert _message(error) == ("file.row", NOT_XLSX)


def test_stored_members_still_read() -> None:
    assert xlsx_to_csv(zip_parts(Book().parts(), zipfile.ZIP_STORED)).csv == b"a\r\n"


def test_dtd_scan_and_ratio_cap_still_apply_to_deflate() -> None:
    parts = Book().parts()
    parts["xl/worksheets/sheet1.xml"] = (
        XML_DECL + f'<!DOCTYPE x [<!ENTITY a "b">]><worksheet xmlns="{MAIN_NS}"><sheetData/>'
        "</worksheet>"
    ).encode()
    with pytest.raises(ImportFileError) as error:
        xlsx_to_csv(zip_parts(parts))
    assert _message(error) == ("file.row", DTD)
    head = f'<worksheet xmlns="{MAIN_NS}"><sheetData/>'.encode()
    parts["xl/worksheets/sheet1.xml"] = XML_DECL.encode() + head + b"<x/>" * MiB + b"</worksheet>"
    with pytest.raises(ImportFileError) as error:
        xlsx_to_csv(zip_parts(parts, level=9))
    assert _message(error) == ("file.row", RATIO)


def test_row_reference_wins_over_a_disagreeing_cell_reference() -> None:
    # row r=2 holding a cell that claims A7: the record lands on sheet row 2
    data = (
        f'<sheetData><row r="1">{cell_xml(1, 1, "sku")}</row>'
        f'<row r="2">{cell_xml(7, 1, "S-1")}</row></sheetData>'
    )
    converted = xlsx_to_csv(Book(sheets=[Sheet("S", data)]).build())
    assert converted.csv == b"sku\r\nS-1\r\n"
    rows = list(iter_rows(converted.csv))
    assert [(row.row_number, row.cells) for row in rows] == [(2, {"sku": "S-1"})]


def test_rows_and_cells_without_references_are_sequential() -> None:
    inline = '<c t="inlineStr"><is><t>{}</t></is></c>'
    data = (
        "<sheetData>"
        f"<row>{inline.format('sku')}{inline.format('title')}</row>"
        f"<row>{inline.format('S-1')}{inline.format('Kurta')}</row>"
        "</sheetData>"
    )
    converted = xlsx_to_csv(Book(sheets=[Sheet("S", data)]).build())
    assert converted.csv == b"sku,title\r\nS-1,Kurta\r\n"


def test_overflowing_number_reads_as_infinity_not_a_blank() -> None:
    data = '<sheetData><row r="1"><c r="A1"><v>1E+400</v></c><c r="B1"><v>-1E+400</v></c></row></sheetData>'
    assert xlsx_to_csv(Book(sheets=[Sheet("S", data)]).build()).csv == b"Infinity,-Infinity\r\n"


def test_duration_cell_refuses_without_echoing_the_value() -> None:
    styles = STYLES.replace('formatCode="yyyy-mm-dd hh:mm:ss"', 'formatCode="[h]:mm:ss"')
    parts = Book(
        sheets=[
            Sheet("S", '<sheetData><row r="1"><c r="A1" s="5"><v>1.75</v></c></row></sheetData>')
        ]
    ).parts()
    parts["xl/styles.xml"] = styles.encode()
    with pytest.raises(ImportFileError) as error:
        xlsx_to_csv(zip_parts(parts))
    field, message = _message(error)
    assert (field, message) == ("file.row", DURATION)
    assert "1.75" not in message and "42:00" not in message


def test_unknown_sheet_refusal_never_echoes_the_requested_name() -> None:
    with pytest.raises(ImportFileError) as error:
        xlsx_to_csv(Book().build(), sheet="<script>secret</script>")
    field, message = _message(error)
    assert field == "request"
    assert "secret" not in message and "script" not in message
