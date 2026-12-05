"""v2-2 T2 (AC11; D12, B11, B15): the zip and XML container guard of an XLSX upload.

Every fixture is built in memory (`tests/support/xlsx_books.py`). Each refusal is one fixed
`IMPORT_FAILED` item at `file.row` that never echoes a part name.
"""

from __future__ import annotations

import builtins
import functools
import io
import random
import zipfile
from collections.abc import Callable, Iterator
from typing import Any

import openpyxl
import pytest
from app.services.imports import xlsx_guard
from app.services.imports.csv_file import ImportFileError
from app.services.imports.xlsx_guard import check_container, sniff
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource
from PIL import Image
from tests.support.xlsx_books import (
    MAIN_NS,
    MAIN_TYPE,
    SHEET_TYPE,
    SST_TYPE,
    STYLES,
    XLSM_TYPE,
    XML_DECL,
    Book,
    Sheet,
    content_types,
    lie_about_size,
    relationships,
    rows_xml,
    shared_strings,
    zip_parts,
)

MiB = 1024 * 1024
OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def refusal(data: bytes) -> str:
    with pytest.raises(ImportFileError) as caught:
        check_container(data)
    report = caught.value.report
    assert report.error_code is ErrorCode.IMPORT_FAILED
    assert report.retryable is False
    assert len(report.errors) == 1
    item = report.errors[0]
    assert item.field == "file.row"
    assert item.source is ErrorSource.SCHEMA
    assert item.error_code is ErrorCode.IMPORT_FAILED
    assert item.value_submitted is None
    return item.message


@functools.cache
def _block(size: int, every: int = 32, seed: int = 7) -> bytes:
    """ASCII filler with one random digit every `every` bytes: about 36:1 under deflate at 32."""
    rnd = random.Random(seed)  # noqa: S311 - fixture data, not a secret
    out = bytearray()
    run = b"a" * every
    while len(out) < size:
        out += run + str(rnd.randrange(10)).encode()
    return bytes(out[:size])


def filler(size: int) -> bytes:
    """`size` bytes of well-formed, UTF-8, DTD-free text with a low compression ratio."""
    block = _block(MiB)
    whole, rest = divmod(size, MiB)
    return block * whole + block[:rest]


def with_parts(**extra: bytes) -> bytes:
    return zip_parts({**Book().parts(), **extra})


def with_replaced(name: str, data: bytes) -> bytes:
    parts = Book(shared=["<si><t>x</t></si>"]).parts()
    parts[name] = data
    return zip_parts(parts)


def ratio_entry(limit_ok: bool) -> bytes:
    """A workbook with one extra entry right at 100:1 (`limit_ok`) or at least 101:1."""
    seed = _block(4_096, every=8)

    def zipped(run: int) -> tuple[bytes, zipfile.ZipInfo]:
        data = zip_parts({**Book().parts(), "xl/media/pad.png": PNG + seed + b"a" * run})
        info = zipfile.ZipFile(io.BytesIO(data)).getinfo("xl/media/pad.png")
        return data, info

    low, high = 0, 8 * MiB
    while low < high:  # the largest run with real <= 100 x compressed
        mid = (low + high + 1) // 2
        _, info = zipped(mid)
        if info.file_size <= 100 * info.compress_size:
            low = mid
        else:
            high = mid - 1
    if limit_ok:
        data, info = zipped(low)
        assert info.file_size <= 100 * info.compress_size
        return data
    step = low
    while True:
        step += 4_096
        data, info = zipped(step)
        if info.file_size >= 101 * info.compress_size + 1_024:
            return data


def openpyxl_book() -> bytes:
    """An Excel-shaped workbook from openpyxl's writer: an external hyperlink, an image and a
    cell comment (a `.vml` drawing)."""
    from openpyxl.comments import Comment
    from openpyxl.drawing.image import Image as SheetImage

    wb = openpyxl.Workbook()
    ws = wb.active
    assert ws is not None
    ws["A1"] = "seller_sku"
    ws["A2"] = "SKU-1"
    ws["B2"] = "site"
    ws["B2"].hyperlink = "https://example.com/item"
    ws["A2"].comment = Comment("checked", "seller")
    picture = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(picture, format="PNG")
    picture.seek(0)
    ws.add_image(SheetImage(picture), "D4")
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# ---- sniff ----


def test_sniff() -> None:
    assert sniff(Book().build()) == "xlsx"
    assert sniff(OLE + b"\x00" * 100) == "ole"
    assert sniff(b"seller_sku,product_name\n") == "other"
    assert sniff(b"") == "other"


# ---- 1: clean workbooks pass ----


def test_clean_minimal_workbook_passes() -> None:
    check_container(Book(shared=["<si><t>a</t></si>"]).build())


def test_clean_excel_shaped_workbook_passes() -> None:
    data = openpyxl_book()
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert any(n.startswith("xl/media/") for n in names)
    assert any(n.endswith(".vml") for n in names)
    check_container(data)


# ---- 2: total inflated bytes ----


@functools.cache
def _over_total() -> bytes:
    # three entries of 22 MiB each, every one well under 100:1 and under its own role cap
    return with_parts(**{f"xl/media/pad{i}.png": PNG + filler(22 * MiB) for i in range(3)})


def test_total_inflation_over_64_mib_refused() -> None:
    assert refusal(_over_total()) == xlsx_guard.TOO_LARGE


def test_total_inflation_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "MAX_INFLATED_BYTES", 1024 * MiB)
    monkeypatch.setattr(xlsx_guard, "MAX_WORKSHEET_BYTES", 1024 * MiB)
    check_container(_over_total())


def test_lying_declared_size_refused() -> None:
    # 65 MiB really inflated, declared as 1 KiB: the declared size is never trusted
    data = with_parts(**{"xl/media/pad.png": PNG + filler(65 * MiB)})
    assert refusal(lie_about_size(data, "xl/media/pad.png", 1_024)) in {
        xlsx_guard.TOO_LARGE,
        xlsx_guard.RATIO,
        xlsx_guard.NOT_XLSX,
    }


# ---- 3: ratio ----


def test_ratio_101_refused_100_passes() -> None:
    assert refusal(ratio_entry(limit_ok=False)) == xlsx_guard.RATIO
    check_container(ratio_entry(limit_ok=True))


def test_ratio_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "MAX_RATIO", 10_000)
    check_container(ratio_entry(limit_ok=False))


# ---- 4: entry count ----


def _entries(total: int) -> bytes:
    parts = Book().parts()
    pad = total - len(parts)
    parts.update({f"docProps/p{i}.xml": b"<p/>" for i in range(pad)})
    assert len(parts) == total
    return zip_parts(parts)


def test_entry_count() -> None:
    assert refusal(_entries(1_001)) == xlsx_guard.TOO_MANY_ENTRIES
    check_container(_entries(1_000))


# ---- 5, 7: macros, binary parts, wrong workbook types ----


@pytest.mark.parametrize(
    "name",
    ["xl/vbaProject.bin", "xl/workbook.bin", "xl/printerSettings/printerSettings1.bin"],
)
def test_binary_parts_refused(name: str) -> None:
    assert refusal(with_parts(**{name: b"\x00\x01"})) == xlsx_guard.MACRO


def test_encryption_info_refused() -> None:
    assert refusal(with_parts(EncryptionInfo=b"x")) == xlsx_guard.MACRO


@pytest.mark.parametrize(
    "main_type",
    [
        XLSM_TYPE,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.template.main+xml",
        "application/vnd.ms-excel.template.macroEnabled.main+xml",
    ],
)
def test_non_xlsx_main_type_refused(main_type: str) -> None:
    assert refusal(Book(main_type=main_type).build()) == xlsx_guard.WRONG_TYPE


def test_second_main_part_refused() -> None:
    parts = Book().parts()
    parts["[Content_Types].xml"] = content_types(
        [("/xl/workbook.xml", MAIN_TYPE), ("/xl/other.xml", XLSM_TYPE)]
    )
    assert refusal(zip_parts(parts)) == xlsx_guard.WRONG_TYPE


def test_missing_content_types_refused() -> None:
    parts = Book().parts()
    del parts["[Content_Types].xml"]
    assert refusal(zip_parts(parts)) == xlsx_guard.NOT_XLSX


def test_encrypted_entry_refused() -> None:
    data = bytearray(Book().build())
    central = data.find(b"PK\x01\x02")
    data[central + 8] |= 0x01  # the general-purpose "encrypted" bit
    local = data.find(b"PK\x03\x04")
    data[local + 6] |= 0x01
    assert refusal(bytes(data)) in {xlsx_guard.MACRO, xlsx_guard.NOT_XLSX}


# ---- 6: OLE (an .xls or an encrypted OOXML) ----


def test_ole_is_sniffed_and_not_a_zip() -> None:
    data = OLE + b"\x00" * 512
    assert sniff(data) == "ole"
    assert refusal(data) == xlsx_guard.NOT_XLSX


# ---- 8: DTD, entities, encodings ----


def _sheet_with(prefix: str) -> str:
    return XML_DECL + prefix + '<worksheet xmlns="x"><sheetData/></worksheet>'


def test_dtd_in_sheet_refused() -> None:
    data = with_replaced("xl/worksheets/sheet1.xml", _sheet_with("<!DOCTYPE w>").encode())
    assert refusal(data) == xlsx_guard.DTD


def test_entity_in_shared_strings_refused() -> None:
    body = shared_strings(['<si><t>a</t></si><!ENTITY e "x">'])
    assert refusal(with_replaced("xl/sharedStrings.xml", body)) == xlsx_guard.DTD


def test_dtd_split_across_chunks_refused() -> None:
    head = XML_DECL.encode() + b"<!--" + filler(xlsx_guard.CHUNK - 3 - len(XML_DECL) - 4)
    data = head + b"<!DOCTYPE w>--><w/>"
    assert data.find(b"<!DOCTYPE") < xlsx_guard.CHUNK < data.find(b"<!DOCTYPE") + 9
    assert refusal(with_parts(**{"docProps/x.xml": data})) == xlsx_guard.DTD


@pytest.mark.parametrize("codec", ["utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le"])
def test_non_utf8_sheet_with_dtd_refused(codec: str) -> None:
    text = _sheet_with("<!DOCTYPE w>").replace("UTF-8", codec.upper())
    data = with_replaced("xl/worksheets/sheet1.xml", text.encode(codec))
    assert refusal(data) == xlsx_guard.ENCODING


def test_declared_other_encoding_refused() -> None:
    text = '<?xml version="1.0" encoding="ISO-8859-1"?><worksheet xmlns="x"/>'
    assert refusal(with_replaced("xl/worksheets/sheet1.xml", text.encode())) == xlsx_guard.ENCODING


def test_invalid_utf8_refused() -> None:
    data = XML_DECL.encode() + b"<w>\xff\xfe</w>"
    assert refusal(with_parts(**{"docProps/x.xml": data})) == xlsx_guard.ENCODING


def test_nul_byte_refused() -> None:
    data = XML_DECL.encode() + b"<w>a\x00b</w>"
    assert refusal(with_parts(**{"docProps/x.xml": data})) == xlsx_guard.ENCODING


def test_utf8_bom_passes() -> None:
    check_container(with_parts(**{"docProps/x.xml": b"\xef\xbb\xbf" + XML_DECL.encode() + b"<w/>"}))


# ---- 9, 10: names and broken zips ----


@pytest.mark.parametrize("name", ["../x.xml", "/abs.xml", "a\\b.xml", "xl/../../x.xml"])
def test_unsafe_names_refused(name: str) -> None:
    assert refusal(with_parts(**{name: b"<x/>"})) == xlsx_guard.BAD_NAME


def test_duplicate_names_refused() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in Book().parts().items():
            archive.writestr(name, data)
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("xl/worksheets/sheet1.xml", b"<w/>")
    assert refusal(buffer.getvalue()) == xlsx_guard.BAD_NAME


def test_truncated_zip_refused() -> None:
    data = Book().build()
    assert refusal(data[: len(data) // 2]) == xlsx_guard.NOT_XLSX
    assert refusal(b"PK\x03\x04garbage") == xlsx_guard.NOT_XLSX


# ---- 10b: part names and the every-entry scan (B15) ----


def test_renamed_sheet_part_refused() -> None:
    sheet = Sheet("S", "<!DOCTYPE w><sheetData/>", part="xl/worksheets/s1.dat")
    assert refusal(Book(sheets=[sheet]).build()) == xlsx_guard.PART_NAME


def test_renamed_shared_strings_part_refused() -> None:
    data = Book(shared=["<si><t>a</t></si>"], sst_part="xl/strings.dat").build()
    assert refusal(data) == xlsx_guard.PART_NAME


def test_sheet_reached_through_an_unknown_rel_type_is_name_checked() -> None:
    # openpyxl opens `<sheet r:id>`'s target whatever the rel's Type says
    parts = Book().parts()
    parts["xl/_rels/workbook.xml.rels"] = relationships(
        [("http://example.com/not-a-worksheet", "worksheets/s1.dat")]
    )
    parts["xl/worksheets/s1.dat"] = parts.pop("xl/worksheets/sheet1.xml")
    assert refusal(zip_parts(parts)) == xlsx_guard.PART_NAME


def test_unreferenced_non_xml_entry_is_scanned() -> None:
    assert refusal(with_parts(**{"xl/s1.dat": b"<!DOCTYPE w><w/>"})) == xlsx_guard.DTD


def test_entry_scan_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    real = xlsx_guard._scanned

    def xml_only(name: str) -> bool:
        return name.endswith(".xml") and real(name)

    monkeypatch.setattr(xlsx_guard, "_scanned", xml_only)
    check_container(with_parts(**{"xl/s1.dat": b"<!DOCTYPE w><w/>"}))


def test_media_needs_image_magic() -> None:
    check_container(with_parts(**{"xl/media/image1.png": PNG}))
    check_container(with_parts(**{"docProps/thumbnail.jpeg": b"\xff\xd8\xff\xe0" + b"\x00" * 16}))
    assert refusal(with_parts(**{"xl/media/image1.png": b"<x/>"})) == xlsx_guard.MEDIA
    assert refusal(with_parts(**{"xl/media/image1.png": b""})) == xlsx_guard.MEDIA


# ---- 10c: per-part caps (B15) ----


def xml_filler(size: int) -> bytes:
    """`size` bytes of small `<p>` elements of filler text (whitespace pads the rest): no text
    node near the guard's `MAX_TEXT_BYTES`."""
    unit = 4_096
    text = filler(size)
    whole, rest = divmod(size, unit)
    body = b"".join(b"<p>" + text[i * unit : i * unit + unit - 7] + b"</p>" for i in range(whole))
    return body + b" " * rest


def _sst_of_size(size: int) -> bytes:
    head = XML_DECL.encode() + b'<sst xmlns="x">'
    tail = b"</sst>"
    return head + xml_filler(size - len(head) - len(tail)) + tail


@functools.cache
def _sst_count(count: int) -> bytes:
    rnd = random.Random(count)  # noqa: S311 - fixture data, not a secret
    alphabet = [chr(0x4E00 + i) for i in range(1_000)]
    bodies = [f"<si><t>{''.join(rnd.choices(alphabet, k=2))}</t></si>" for _ in range(count)]
    return shared_strings(bodies)


def test_shared_strings_bytes_cap() -> None:
    cap = xlsx_guard.MAX_SHARED_STRINGS_BYTES
    assert refusal(with_replaced("xl/sharedStrings.xml", _sst_of_size(cap + 1))) == (
        xlsx_guard.SST_BYTES
    )
    check_container(with_replaced("xl/sharedStrings.xml", _sst_of_size(cap)))


def test_shared_strings_count_cap() -> None:
    cap = xlsx_guard.MAX_SHARED_STRINGS
    assert refusal(with_replaced("xl/sharedStrings.xml", _sst_count(cap + 1))) == (
        xlsx_guard.SST_COUNT
    )
    check_container(with_replaced("xl/sharedStrings.xml", _sst_count(cap)))


def test_shared_strings_count_sees_prefixed_and_split_tags(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # a namespace prefix, and a tag split across the 64 KiB chunk boundary, both count
    head = XML_DECL.encode() + f'<x:sst xmlns:x="{MAIN_NS}"><!--'.encode()
    pad = filler(xlsx_guard.CHUNK - 2 - len(head) - 3)
    body = head + pad + b"--><x:si><x:t>a</x:t></x:si></x:sst>"
    assert body.find(b"<x:si>") < xlsx_guard.CHUNK < body.find(b"<x:si>") + 6
    check_container(with_replaced("xl/sharedStrings.xml", body))
    monkeypatch.setattr(xlsx_guard, "MAX_SHARED_STRINGS", 0)
    assert refusal(with_replaced("xl/sharedStrings.xml", body)) == xlsx_guard.SST_COUNT


def test_styles_bytes_cap() -> None:
    cap = xlsx_guard.MAX_STYLES_BYTES
    head = STYLES.encode()[: -len("</styleSheet>")]
    body = head + xml_filler(cap + 1 - len(head) - len(b"</styleSheet>")) + b"</styleSheet>"
    assert refusal(with_replaced("xl/styles.xml", body)) == xlsx_guard.STYLES_BYTES
    check_container(with_replaced("xl/styles.xml", body[:-14] + b"</styleSheet>"))


@pytest.mark.parametrize(
    ("constant", "value", "builder"),
    [
        ("MAX_SHARED_STRINGS_BYTES", 64 * MiB, lambda: _sst_of_size(24 * MiB + 1)),
        ("MAX_SHARED_STRINGS", 10_000_000, lambda: _sst_count(1_000_001)),
    ],
)
def test_shared_strings_caps_guard_must_fail(
    monkeypatch: pytest.MonkeyPatch, constant: str, value: int, builder: Callable[[], bytes]
) -> None:
    monkeypatch.setattr(xlsx_guard, constant, value)
    check_container(with_replaced("xl/sharedStrings.xml", builder()))


def test_styles_cap_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "MAX_STYLES_BYTES", 64 * MiB)
    head = STYLES.encode()[: -len("</styleSheet>")]
    body = head + xml_filler(4 * MiB + 1 - len(head) - 13) + b"</styleSheet>"
    check_container(with_replaced("xl/styles.xml", body))


def test_shared_strings_found_by_role_not_name() -> None:
    # an override under another .xml name still gets the shared-strings caps
    big = _sst_of_size(xlsx_guard.MAX_SHARED_STRINGS_BYTES + 1)
    data = Book(shared=["<si><t>a</t></si>"], sst_part="xl/strs.xml").parts()
    data["xl/strs.xml"] = big
    assert refusal(zip_parts(data)) == xlsx_guard.SST_BYTES


def test_worksheet_part_types_are_checked() -> None:
    parts = Book().parts()
    parts["[Content_Types].xml"] = content_types(
        [("/xl/workbook.xml", MAIN_TYPE), ("/xl/worksheets/sheet1.xml", SHEET_TYPE)],
        defaults=f'<Default Extension="dat" ContentType="{SST_TYPE}"/>',
    )
    assert refusal(zip_parts(parts)) == xlsx_guard.PART_NAME


def test_missing_workbook_rels_refused() -> None:
    parts = Book().parts()
    del parts["xl/_rels/workbook.xml.rels"]
    assert refusal(zip_parts(parts)) == xlsx_guard.NOT_XLSX


def test_external_rel_targets_are_not_name_checked() -> None:
    parts = Book().parts()
    rels = relationships(
        [
            (
                "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet",
                "worksheets/sheet1.xml",
            ),
            ("http://example.com/hyperlink", "https://example.com/a.dat"),
        ]
    )
    parts["xl/_rels/workbook.xml.rels"] = rels.replace(
        b'Target="https://example.com/a.dat"',
        b'Target="https://example.com/a.dat" TargetMode="External"',
    )
    check_container(zip_parts(parts))
    # the same target without TargetMode="External" is a part openpyxl could open
    parts["xl/_rels/workbook.xml.rels"] = rels
    assert refusal(zip_parts(parts)) == xlsx_guard.PART_NAME


# ---- 11: one fixed message, never a part name ----

REFUSED: dict[str, Callable[[], bytes]] = {
    "ratio": lambda: ratio_entry(limit_ok=False),
    "entries": lambda: _entries(1_001),
    "vba": lambda: with_parts(**{"xl/vbaProject.bin": b"\x00"}),
    "xlsm": lambda: Book(main_type=XLSM_TYPE).build(),
    "xlsb": lambda: with_parts(**{"xl/workbook.bin": b"\x00"}),
    "dtd": lambda: with_replaced("xl/worksheets/sheet1.xml", _sheet_with("<!DOCTYPE w>").encode()),
    "utf16": lambda: with_replaced(
        "xl/worksheets/sheet1.xml", _sheet_with("<!DOCTYPE w>").encode("utf-16")
    ),
    "name": lambda: with_parts(**{"../secret_part.xml": b"<x/>"}),
    "truncated": lambda: Book().build()[:200],
    "renamed": lambda: Book(sheets=[Sheet("S", part="xl/worksheets/secret_s1.dat")]).build(),
    "media": lambda: with_parts(**{"xl/media/secret_image.png": b"<x/>"}),
    "styles": lambda: with_replaced("xl/styles.xml", _sst_of_size(5 * MiB)),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_refusal_messages_are_fixed(case: str) -> None:
    data = REFUSED[case]()
    message = refusal(data)
    assert message in xlsx_guard.MESSAGES
    names = zipfile.ZipFile(io.BytesIO(data)).namelist() if case != "truncated" else []
    for name in names:
        assert name not in message
        assert name.rsplit("/", 1)[-1] not in message
    for word in ("secret", "s1.dat", "vbaProject"):
        assert word not in message


# ---- 13: no socket, no file write ----


@pytest.fixture
def no_writes(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    real_open = builtins.open

    def guarded(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(flag in mode for flag in "wax+"):
            raise AssertionError("the XLSX guard must not write files")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded)
    yield


@pytest.mark.usefixtures("no_writes")
@pytest.mark.parametrize("case", ["dtd", "ratio", "vba"])
def test_guard_writes_nothing(case: str) -> None:
    data = REFUSED[case]()
    refusal(data)
    check_container(Book(shared=["<si><t>a</t></si>"]).build())


# ---- 12: openpyxl is never reached on a refused file (B11) ----

REFUSED_ALL: dict[str, Callable[[], bytes]] = {
    **REFUSED,
    "total": _over_total,
    "lying": lambda: lie_about_size(
        with_parts(**{"xl/media/pad.png": PNG + filler(65 * MiB)}), "xl/media/pad.png", 1_024
    ),
    "sst-bytes": lambda: with_replaced(
        "xl/sharedStrings.xml", _sst_of_size(xlsx_guard.MAX_SHARED_STRINGS_BYTES + 1)
    ),
    "sst-count": lambda: with_replaced(
        "xl/sharedStrings.xml", _sst_count(xlsx_guard.MAX_SHARED_STRINGS + 1)
    ),
    "ole": lambda: OLE + b"\x00" * 512,
    "entity": lambda: with_replaced(
        "xl/sharedStrings.xml", shared_strings(['<si><t>a</t></si><!ENTITY e "x">'])
    ),
}


@pytest.mark.parametrize("case", sorted(REFUSED_ALL))
def test_openpyxl_never_reached_on_refusal(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    from app.services.imports.xlsx_file import xlsx_to_csv

    def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("openpyxl reached on a refused file")

    monkeypatch.setattr(openpyxl, "load_workbook", unreachable)
    with pytest.raises(ImportFileError) as caught:
        xlsx_to_csv(REFUSED_ALL[case]())
    assert caught.value.report.errors[0].message in xlsx_guard.MESSAGES


@pytest.mark.usefixtures("no_writes")
def test_reader_writes_nothing() -> None:
    from app.services.imports.xlsx_file import xlsx_to_csv

    assert xlsx_to_csv(Book(sheets=[Sheet("S", rows_xml([["a"], ["b"]]))]).build()).csv == (
        b"a\r\nb\r\n"
    )
    with pytest.raises(ImportFileError):
        xlsx_to_csv(REFUSED["dtd"]())
