"""v2-2 T2 (AC11; D12, B15; reader switch, VD answer 19): the zip container and the members the
XLSX reader opens.

The reader opens at most five members (the workbook, its rels, the styles, the shared strings and
the chosen sheet) and nothing else. These tests pin that set, refuse unsafe containers and
hostile opened members, and show that members it never opens cannot hurt it. Every fixture is
built in memory (`tests/support/xlsx_books.py`). Each refusal is one fixed `IMPORT_FAILED` item
that never echoes a part name.
"""

from __future__ import annotations

import builtins
import functools
import io
import random
import re
import struct
import zipfile
from collections.abc import Callable, Iterator
from typing import Any

import openpyxl
import pytest
from app.services.imports import xlsx_reader
from app.services.imports.csv_file import ImportFileError
from app.services.imports.xlsx_reader import sniff, xlsx_to_csv
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import ErrorSource
from PIL import Image
from tests.support.xlsx_books import (
    MAIN_NS,
    REL_TYPE,
    XLSM_TYPE,
    XML_DECL,
    Book,
    Sheet,
    lie_about_size,
    relationships,
    rows_xml,
    shared_strings,
    zip_parts,
)

MiB = 1024 * 1024
OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SHEET = "xl/worksheets/sheet1.xml"
SST = "xl/sharedStrings.xml"


def refusal(data: bytes) -> str:
    with pytest.raises(ImportFileError) as caught:
        xlsx_to_csv(data)
    report = caught.value.report
    assert report.error_code is ErrorCode.IMPORT_FAILED
    assert report.retryable is False
    assert len(report.errors) == 1
    item = report.errors[0]
    assert item.field == "file.row"
    assert item.source is ErrorSource.SCHEMA
    assert item.error_code is ErrorCode.IMPORT_FAILED
    assert item.value_submitted is None
    assert item.message in xlsx_reader.MESSAGES
    return item.message


def reads(data: bytes) -> bytes:
    return xlsx_to_csv(data).csv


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


def xml_filler(size: int) -> bytes:
    """`size` bytes of small `<p>` elements of filler text (whitespace pads the rest): no text
    node near `MAX_TEXT_BYTES`, and elements the reader ignores in every part."""
    unit = 4_096
    text = filler(size)
    whole, rest = divmod(size, unit)
    body = b"".join(b"<p>" + text[i * unit : i * unit + unit - 7] + b"</p>" for i in range(whole))
    return body + b" " * rest


def padded(root: str, size: int, inner: str = "") -> bytes:
    """A main-namespace `root` part of exactly `size` bytes: `inner`, then `<p>` filler."""
    head = (XML_DECL + f'<{root} xmlns="{MAIN_NS}">{inner}').encode()
    tail = f"</{root}>".encode()
    return head + xml_filler(size - len(head) - len(tail)) + tail


def with_parts(**extra: bytes) -> bytes:
    return zip_parts({**Book().parts(), **extra})


def with_replaced(name: str, data: bytes) -> bytes:
    parts = Book(shared=["<si><t>x</t></si>"]).parts()
    parts[name] = data
    return zip_parts(parts)


# ---- sniff ----


def test_sniff() -> None:
    assert sniff(Book().build()) == "xlsx"
    assert sniff(OLE + b"\x00" * 100) == "ole"
    assert sniff(b"seller_sku,product_name\n") == "other"
    assert sniff(b"") == "other"


# ---- 1: clean workbooks read ----


def test_clean_minimal_workbook_reads() -> None:
    assert reads(Book(shared=["<si><t>a</t></si>"]).build()) == b"a\r\n"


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


def test_clean_excel_shaped_workbook_reads() -> None:
    data = openpyxl_book()
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert any(n.startswith("xl/media/") for n in names)
    assert any(n.endswith(".vml") for n in names)
    assert reads(data) == b"seller_sku\r\nSKU-1,site\r\n"


# ---- the exact members opened ----


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    names: list[str] = []
    real = zipfile.ZipFile.open

    def spy(self: zipfile.ZipFile, name: Any, *args: Any, **kwargs: Any) -> Any:
        if (args[0] if args else kwargs.get("mode", "r")) == "r":  # not the fixture writer
            names.append(name.filename if isinstance(name, zipfile.ZipInfo) else name)
        return real(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", spy)
    return names


POISON = (XML_DECL + '<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>').encode()


def _busy_book() -> bytes:
    """Every kind of part a real workbook carries besides the five the reader needs, each one
    poisoned (a DTD, a non-image media part, a non-UTF-8 part, a bomb-sized drawing), plus a
    chart sheet linked to a drawing."""
    book = Book(
        sheets=[Sheet("C", chart=True), Sheet("S", rows_xml([["a"]])), Sheet("T", rows_xml([]))],
        shared=["<si><t>x</t></si>"],
    )
    parts = book.parts()
    parts["[Content_Types].xml"] = POISON
    parts["_rels/.rels"] = POISON
    parts["docProps/core.xml"] = POISON
    parts["docProps/app.xml"] = "<x/>".encode("utf-16")
    parts["xl/theme/theme1.xml"] = POISON
    parts["xl/worksheets/_rels/sheet2.xml.rels"] = POISON
    parts["xl/chartsheets/_rels/sheet1.xml.rels"] = relationships(
        [(f"{REL_TYPE}/drawing", "../drawings/drawing1.xml")]
    )
    parts["xl/drawings/drawing1.xml"] = XML_DECL.encode() + b"<x>" + b"<y/>" * 2_000_000 + b"</x>"
    parts["xl/media/image1.png"] = b"<not an image/>"
    parts["xl/calcChain.xml"] = POISON
    parts["xl/s1.dat"] = POISON
    return zip_parts(parts)


def test_only_the_five_members_are_opened(opened: list[str]) -> None:
    converted = xlsx_to_csv(_busy_book())
    assert converted.csv == b"a\r\n"
    assert converted.sheets == ["S", "T"]
    assert opened == [
        "xl/_rels/workbook.xml.rels",
        "xl/workbook.xml",
        "xl/styles.xml",
        "xl/sharedStrings.xml",
        "xl/worksheets/sheet2.xml",
    ]


def test_a_named_sheet_opens_only_that_sheet(opened: list[str]) -> None:
    assert xlsx_to_csv(_busy_book(), "T").csv == b""
    assert opened[-1] == "xl/worksheets/sheet3.xml"
    assert len(opened) == 5
    assert "xl/worksheets/sheet2.xml" not in opened


def test_a_book_without_styles_or_strings_opens_three(opened: list[str]) -> None:
    assert reads(Book(styles=False).build()) == b"a\r\n"
    assert opened == ["xl/_rels/workbook.xml.rels", "xl/workbook.xml", SHEET]


def test_members_opened_guard_must_fail(monkeypatch: pytest.MonkeyPatch, opened: list[str]) -> None:
    # the reader made to open one more member of the same archive: the spy sees it, so the
    # exact-list test above would go red
    real = xlsx_reader._Workbook.read

    def also_core(self: Any, archive: zipfile.ZipFile, info: Any, budget: Any) -> None:
        archive.open("docProps/core.xml").close()
        real(self, archive, info, budget)

    monkeypatch.setattr(xlsx_reader._Workbook, "read", also_core)
    xlsx_to_csv(_busy_book())
    assert "docProps/core.xml" in opened
    assert len(opened) == 6


# ---- 2: total inflated bytes over the opened members ----


@functools.cache
def _over_total() -> bytes:
    # a 41 MiB sheet, 22 MiB of shared strings and a 3 MiB styles part: 66 MiB, each under its
    # own cap and under 100:1
    parts = Book(sheets=[Sheet("S")], shared=[]).parts()
    parts[SHEET] = padded("worksheet", 41 * MiB, "<sheetData/>")
    parts[SST] = padded("sst", 22 * MiB)
    parts["xl/styles.xml"] = padded("styleSheet", 3 * MiB)
    return zip_parts(parts)


def test_total_inflation_over_64_mib_refused() -> None:
    assert refusal(_over_total()) == xlsx_reader.TOO_LARGE


def test_total_inflation_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_reader, "MAX_INFLATED_BYTES", 1024 * MiB)
    assert reads(_over_total()) == b""


def test_lying_declared_size_refused() -> None:
    # 65 MiB really inflated, declared as 1 KiB: the declared size is never trusted
    data = with_parts(**{SHEET: padded("worksheet", 65 * MiB, "<sheetData/>")})
    assert refusal(lie_about_size(data, SHEET, 1_024)) in {
        xlsx_reader.TOO_LARGE,
        xlsx_reader.SHEET_BYTES,
        xlsx_reader.RATIO,
        xlsx_reader.NOT_XLSX,
    }


def test_unopened_members_never_count_toward_the_total() -> None:
    pads = {f"xl/media/pad{i}.png": PNG + filler(22 * MiB) for i in range(3)}
    assert reads(with_parts(**pads)) == b"a\r\n"


# ---- 3: ratio ----


def ratio_entry(limit_ok: bool) -> bytes:
    """A workbook whose sheet is right at 100:1 (`limit_ok`) or at least 101:1: a random
    comment, then a run of `<x/>` the reader ignores."""
    seed = _block(4_096, every=8).decode()

    def zipped(run: int) -> tuple[bytes, zipfile.ZipInfo]:
        body = f"<!--{seed}--><sheetData/>" + "<x/>" * run
        data = Book(sheets=[Sheet("S", body)]).build()
        return data, zipfile.ZipFile(io.BytesIO(data)).getinfo(SHEET)

    low, high = 0, 2 * MiB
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
        step += 1_024
        data, info = zipped(step)
        if info.file_size >= 101 * info.compress_size + 1_024:
            return data


def test_ratio_101_refused_100_passes() -> None:
    assert refusal(ratio_entry(limit_ok=False)) == xlsx_reader.RATIO
    assert reads(ratio_entry(limit_ok=True)) == b""


def test_ratio_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_reader, "MAX_RATIO", 10_000)
    assert reads(ratio_entry(limit_ok=False)) == b""


# ---- 4: entry count and the central directory ----


def _entries(total: int) -> bytes:
    parts = Book().parts()
    pad = total - len(parts)
    parts.update({f"docProps/p{i}.xml": b"<p/>" for i in range(pad)})
    assert len(parts) == total
    return zip_parts(parts)


def test_entry_count() -> None:
    assert refusal(_entries(1_001)) == xlsx_reader.TOO_MANY_ENTRIES
    assert reads(_entries(1_000)) == b"a\r\n"


def _eocd(data: bytes) -> int:
    return data.rfind(b"PK\x05\x06")


def test_entry_count_is_read_before_zipfile_parses_the_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _entries(1_001)

    def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("zipfile parsed a directory the end record already refused")

    monkeypatch.setattr(zipfile, "ZipFile", unreachable)
    assert refusal(data) == xlsx_reader.TOO_MANY_ENTRIES


def test_directory_size_over_cap_refused() -> None:
    # 1,000 entries whose names make the central directory larger than 1 MiB
    parts = Book().parts()
    parts.update({f"docProps/{'n' * 1_100}{i:04d}.xml": b"<p/>" for i in range(1_000 - 5)})
    data = zip_parts(parts)
    size = struct.unpack_from("<I", data, _eocd(data) + 12)[0]
    assert size > xlsx_reader.MAX_DIRECTORY_BYTES
    assert refusal(data) == xlsx_reader.TOO_MANY_ENTRIES


def test_directory_count_that_lies_is_still_bounded_by_size() -> None:
    # the end record claims 5 entries but the directory holds 1,001: zipfile walks the directory
    # by size, so the reader's own count after parsing still refuses
    data = bytearray(_entries(1_001))
    end = _eocd(bytes(data))
    struct.pack_into("<HH", data, end + 8, 5, 5)
    assert refusal(bytes(data)) == xlsx_reader.TOO_MANY_ENTRIES


def test_zip64_end_record_refused() -> None:
    data = Book().build()
    end = _eocd(data)
    locator = b"PK\x06\x07" + b"\x00" * 16
    assert refusal(data[:end] + locator + data[end:]) == xlsx_reader.NOT_XLSX
    marked = bytearray(data)
    struct.pack_into("<H", marked, end + 10, 0xFFFF)
    assert refusal(bytes(marked)) == xlsx_reader.NOT_XLSX


# ---- 5, 7: macros, binary parts, encryption ----


@pytest.mark.parametrize(
    "name",
    ["xl/vbaProject.bin", "xl/workbook.bin", "xl/printerSettings/printerSettings1.bin"],
)
def test_binary_parts_refused(name: str) -> None:
    assert refusal(with_parts(**{name: b"\x00\x01"})) == xlsx_reader.MACRO


def test_encryption_info_refused() -> None:
    assert refusal(with_parts(EncryptionInfo=b"x")) == xlsx_reader.MACRO


def test_macro_enabled_type_without_a_macro_part_reads() -> None:
    # the content types are never opened: an .xlsm label with no macro part carries no macro
    assert reads(Book(main_type=XLSM_TYPE).build()) == b"a\r\n"


def _encrypt_flag(data: bytes, name: str) -> bytes:
    blob = bytearray(data)
    encoded = name.encode()
    for signature, flag_at, name_len_at, name_at in (
        (b"PK\x01\x02", 8, 28, 46),
        (b"PK\x03\x04", 6, 26, 30),
    ):
        at = blob.find(signature)
        while at != -1:
            length = struct.unpack_from("<H", blob, at + name_len_at)[0]
            if blob[at + name_at : at + name_at + length] == encoded:
                blob[at + flag_at] |= 0x01
            at = blob.find(signature, at + 4)
    return bytes(blob)


def test_encrypted_opened_member_refused() -> None:
    assert refusal(_encrypt_flag(Book().build(), SHEET)) in {
        xlsx_reader.MACRO,
        xlsx_reader.NOT_XLSX,
    }


def test_encrypted_unopened_member_is_never_read() -> None:
    assert reads(_encrypt_flag(with_parts(**{"docProps/x.xml": b"<x/>"}), "docProps/x.xml")) == (
        b"a\r\n"
    )


# ---- 6: OLE (an .xls or an encrypted OOXML) ----


def test_ole_is_sniffed_and_not_a_zip() -> None:
    data = OLE + b"\x00" * 512
    assert sniff(data) == "ole"
    assert refusal(data) == xlsx_reader.NOT_XLSX


# ---- 8: DTD, entities, encodings in every opened member ----

OPENED = {
    "rels": ("xl/_rels/workbook.xml.rels", "Relationships"),
    "workbook": ("xl/workbook.xml", "workbook"),
    "styles": ("xl/styles.xml", "styleSheet"),
    "shared": (SST, "sst"),
    "sheet": (SHEET, "worksheet"),
}


@pytest.mark.parametrize("part", sorted(OPENED))
@pytest.mark.parametrize("prefix", ["<!DOCTYPE w>", '<!DOCTYPE w [<!ENTITY e "x">]>'])
def test_dtd_in_any_opened_member_refused(part: str, prefix: str) -> None:
    name, root = OPENED[part]
    body = XML_DECL + prefix + f'<{root} xmlns="{MAIN_NS}"/>'
    assert refusal(with_replaced(name, body.encode())) == xlsx_reader.DTD


def test_entity_in_shared_strings_refused() -> None:
    body = shared_strings(['<si><t>a</t></si><!ENTITY e "x">'])
    assert refusal(with_replaced(SST, body)) == xlsx_reader.DTD


def test_dtd_split_across_chunks_refused() -> None:
    head = (XML_DECL + "<!--").encode()
    pad = filler(xlsx_reader.CHUNK - 6 - len(head))  # "<!DOCTYPE" starts 3 bytes before
    data = head + pad + f'--><!DOCTYPE w><worksheet xmlns="{MAIN_NS}"/>'.encode()
    assert data.find(b"<!DOCTYPE") < xlsx_reader.CHUNK < data.find(b"<!DOCTYPE") + 9
    assert refusal(with_replaced(SHEET, data)) == xlsx_reader.DTD


def test_expat_refuses_a_dtd_the_byte_scan_missed(monkeypatch: pytest.MonkeyPatch) -> None:
    # the second layer: with the byte scan switched off, expat's own handlers refuse the DTD
    monkeypatch.setattr(xlsx_reader, "_DTD_RE", re.compile(b"(?!x)x"))
    body = XML_DECL + f'<!DOCTYPE w><worksheet xmlns="{MAIN_NS}"/>'
    assert refusal(with_replaced(SHEET, body.encode())) == xlsx_reader.DTD


def test_undeclared_entity_reference_refused() -> None:
    body = XML_DECL + f'<worksheet xmlns="{MAIN_NS}"><sheetData>&e;</sheetData></worksheet>'
    assert refusal(with_replaced(SHEET, body.encode())) == xlsx_reader.NOT_XLSX


@pytest.mark.parametrize("codec", ["utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le"])
def test_non_utf8_sheet_refused(codec: str) -> None:
    text = XML_DECL.replace("UTF-8", codec.upper()) + f'<!DOCTYPE w><worksheet xmlns="{MAIN_NS}"/>'
    assert refusal(with_replaced(SHEET, text.encode(codec))) == xlsx_reader.ENCODING


def test_declared_other_encoding_refused() -> None:
    text = f'<?xml version="1.0" encoding="ISO-8859-1"?><worksheet xmlns="{MAIN_NS}"/>'
    assert refusal(with_replaced(SHEET, text.encode())) == xlsx_reader.ENCODING


@pytest.mark.parametrize("body", [b"\xff\xfe", b"a\x00b"], ids=["invalid", "nul"])
def test_bad_bytes_in_an_opened_member_refused(body: bytes) -> None:
    data = (XML_DECL + f'<sst xmlns="{MAIN_NS}"><si><t>').encode() + body + b"</t></si></sst>"
    assert refusal(with_replaced(SST, data)) == xlsx_reader.ENCODING


def test_utf8_bom_passes() -> None:
    parts = Book().parts()
    parts[SHEET] = b"\xef\xbb\xbf" + parts[SHEET]
    assert reads(zip_parts(parts)) == b"a\r\n"


# ---- 9, 10: names and broken zips ----


@pytest.mark.parametrize(
    "name",
    ["../x.xml", "/abs.xml", "a\\b.xml", "xl/../../x.xml", "C:/x.xml", "xl/./a.xml", "xl//a.xml"],
)
def test_unsafe_names_refused(name: str) -> None:
    assert refusal(with_parts(**{name: b"<x/>"})) == xlsx_reader.BAD_NAME


def test_directory_entries_pass() -> None:
    assert reads(with_parts(**{"xl/": b""})) == b"a\r\n"


def test_duplicate_names_refused() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in Book().parts().items():
            archive.writestr(name, data)
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr(SHEET, b"<w/>")
    assert refusal(buffer.getvalue()) == xlsx_reader.BAD_NAME


def test_truncated_zip_refused() -> None:
    data = Book().build()
    assert refusal(data[: len(data) // 2]) == xlsx_reader.NOT_XLSX
    assert refusal(b"PK\x03\x04garbage") == xlsx_reader.NOT_XLSX


@pytest.mark.parametrize("name", ["xl/workbook.xml", "xl/_rels/workbook.xml.rels", SHEET])
def test_missing_needed_member_refused(name: str) -> None:
    parts = Book().parts()
    del parts[name]
    assert refusal(zip_parts(parts)) == xlsx_reader.NOT_XLSX


def test_missing_content_types_reads() -> None:
    parts = Book().parts()
    del parts["[Content_Types].xml"]
    assert reads(zip_parts(parts)) == b"a\r\n"


# ---- workbook rels: targets, External links (round 4 F21) ----


def _rels(*rels: tuple[str, str, str | None]) -> bytes:
    body = "".join(
        f'<Relationship Id="{rid}" Type="{kind}" Target="{target}"'
        + (' TargetMode="External"' if rid.startswith("x") else "")
        + "/>"
        for rid, kind, target in rels
        if target is not None
    )
    return (
        XML_DECL
        + '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + body
        + "</Relationships>"
    ).encode()


def test_external_workbook_rel_refused() -> None:
    parts = Book().parts()
    parts["xl/_rels/workbook.xml.rels"] = _rels(
        ("rId1", f"{REL_TYPE}/worksheet", "worksheets/sheet1.xml"),
        ("xId2", f"{REL_TYPE}/externalLinkPath", "file:///C:/secret.xlsx"),
    )
    assert refusal(zip_parts(parts)) == xlsx_reader.EXTERNAL


def test_external_rel_named_by_a_sheet_refused() -> None:
    parts = Book().parts()
    parts["xl/_rels/workbook.xml.rels"] = _rels(
        ("xId1", f"{REL_TYPE}/worksheet", "https://example.com/sheet1.xml"),
    )
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(b'r:id="rId1"', b'r:id="xId1"')
    assert refusal(zip_parts(parts)) == xlsx_reader.EXTERNAL


def test_external_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    parts = Book().parts()
    parts["xl/_rels/workbook.xml.rels"] = _rels(
        ("rId1", f"{REL_TYPE}/worksheet", "worksheets/sheet1.xml"),
        ("xId2", f"{REL_TYPE}/externalLinkPath", "file:///C:/secret.xlsx"),
    )
    monkeypatch.setattr(xlsx_reader, "_attr", _attr_without_target_mode)
    assert reads(zip_parts(parts)) == b"a\r\n"


def _attr_without_target_mode(attrs: list[str], key: str) -> str | None:
    if key == "TargetMode":
        return None
    for index in range(0, len(attrs), 2):
        if attrs[index] == key:
            return attrs[index + 1]
    return None


@pytest.mark.parametrize("target", ["../../x.xml", "/../x.xml"])
def test_sheet_target_outside_the_package_refused(target: str) -> None:
    parts = Book().parts()
    parts["xl/_rels/workbook.xml.rels"] = _rels(("rId1", f"{REL_TYPE}/worksheet", target))
    assert refusal(zip_parts(parts)) == xlsx_reader.NOT_XLSX


def test_absolute_and_renamed_sheet_targets_read() -> None:
    # the reader finds the sheet through the rels, so any member name works
    parts = Book(sheets=[Sheet("S", rows_xml([["z"]]), part="xl/data/s1.dat")]).parts()
    assert reads(zip_parts(parts)) == b"z\r\n"
    parts["xl/_rels/workbook.xml.rels"] = _rels(
        ("rId1", f"{REL_TYPE}/worksheet", "/xl/data/s1.dat"), ("rId2", f"{REL_TYPE}/styles", None)
    )
    assert reads(zip_parts(parts)) == b"z\r\n"


def test_sheet_with_an_unknown_rel_id_refused() -> None:
    parts = Book().parts()
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(b'r:id="rId1"', b'r:id="rId9"')
    assert refusal(zip_parts(parts)) == xlsx_reader.NOT_XLSX


def test_two_shared_strings_rels_refused() -> None:
    parts = Book(shared=["<si><t>a</t></si>"]).parts()
    parts["xl/_rels/workbook.xml.rels"] = _rels(
        ("rId1", f"{REL_TYPE}/worksheet", "worksheets/sheet1.xml"),
        ("rId2", f"{REL_TYPE}/sharedStrings", "sharedStrings.xml"),
        ("rId3", f"{REL_TYPE}/sharedStrings", "sharedStrings.xml"),
    )
    assert refusal(zip_parts(parts)) == xlsx_reader.NOT_XLSX


@pytest.mark.parametrize("name", ["xl/workbook.xml", "xl/_rels/workbook.xml.rels"])
def test_workbook_parts_with_the_wrong_root_refused(name: str) -> None:
    assert refusal(with_replaced(name, (XML_DECL + "<other/>").encode())) == xlsx_reader.NOT_XLSX


# ---- 10c: per-member caps by role (B15) ----


@functools.cache
def _sst_count(count: int) -> bytes:
    rnd = random.Random(count)  # noqa: S311 - fixture data, not a secret
    alphabet = [chr(0x4E00 + i) for i in range(1_000)]
    bodies = [f"<si><t>{''.join(rnd.choices(alphabet, k=2))}</t></si>" for _ in range(count)]
    return shared_strings(bodies)


@pytest.mark.parametrize(
    ("name", "root", "cap", "message"),
    [
        (SST, "sst", xlsx_reader.MAX_SHARED_STRINGS_BYTES, xlsx_reader.SST_BYTES),
        ("xl/styles.xml", "styleSheet", xlsx_reader.MAX_STYLES_BYTES, xlsx_reader.STYLES_BYTES),
        ("xl/workbook.xml", "workbook", xlsx_reader.MAX_PART_BYTES, xlsx_reader.PART_BYTES),
    ],
    ids=["shared", "styles", "workbook"],
)
def test_member_cap_at_cap_passes_and_one_over_refused(
    name: str, root: str, cap: int, message: str
) -> None:
    inner = (
        '<sheets><sheet name="S" sheetId="1" r:id="rId1"/></sheets>' if root == "workbook" else ""
    )
    ns = f' xmlns:r="{REL_TYPE}"' if root == "workbook" else ""

    def part(size: int) -> bytes:
        head = (XML_DECL + f'<{root} xmlns="{MAIN_NS}"{ns}>{inner}').encode()
        tail = f"</{root}>".encode()
        return head + xml_filler(size - len(head) - len(tail)) + tail

    assert refusal(with_replaced(name, part(cap + 1))) == message
    assert reads(with_replaced(name, part(cap))) == b"a\r\n"


def test_rels_cap_at_cap_passes_and_one_over_refused() -> None:
    def rels(size: int) -> bytes:
        base = Book().parts()["xl/_rels/workbook.xml.rels"]
        cut = base.index(b"</Relationships>")
        pad = size - len(base)
        return base[:cut] + xml_filler(pad) + base[cut:]

    assert refusal(with_parts(**{"xl/_rels/workbook.xml.rels": rels(MiB + 1)})) == (
        xlsx_reader.PART_BYTES
    )
    assert reads(with_parts(**{"xl/_rels/workbook.xml.rels": rels(MiB)})) == b"a\r\n"


def test_worksheet_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    # the 64 MiB worksheet cap equals the total cap; shown with both lowered
    monkeypatch.setattr(xlsx_reader, "MAX_WORKSHEET_BYTES", 2 * MiB)
    monkeypatch.setattr(xlsx_reader, "MAX_INFLATED_BYTES", 8 * MiB)
    over = with_parts(**{SHEET: padded("worksheet", 2 * MiB + 1, "<sheetData/>")})
    with pytest.raises(ImportFileError) as caught:
        xlsx_to_csv(over)
    assert caught.value.report.errors[0].message == xlsx_reader.SHEET_BYTES
    assert reads(with_parts(**{SHEET: padded("worksheet", 2 * MiB, "<sheetData/>")})) == b""


def test_shared_strings_count_cap() -> None:
    cap = xlsx_reader.MAX_SHARED_STRINGS
    assert refusal(with_replaced(SST, _sst_count(cap + 1))) == xlsx_reader.SST_COUNT
    assert reads(with_replaced(SST, _sst_count(cap))) == b"a\r\n"


@pytest.mark.parametrize(
    ("constant", "value", "builder"),
    [
        (
            "MAX_SHARED_STRINGS_BYTES",
            64 * MiB,
            lambda: padded("sst", 24 * MiB + 1),  # a literal: the builder runs after the patch
        ),
        ("MAX_SHARED_STRINGS", 10_000_000, lambda: _sst_count(1_000_001)),
        ("MAX_STYLES_BYTES", 64 * MiB, lambda: padded("styleSheet", 4 * MiB + 1)),
    ],
    ids=["shared-bytes", "shared-count", "styles-bytes"],
)
def test_member_caps_guard_must_fail(
    monkeypatch: pytest.MonkeyPatch, constant: str, value: int, builder: Callable[[], bytes]
) -> None:
    monkeypatch.setattr(xlsx_reader, constant, value)
    name = "xl/styles.xml" if constant == "MAX_STYLES_BYTES" else SST
    assert reads(with_replaced(name, builder())) == b"a\r\n"


def test_shared_strings_found_by_rel_not_name() -> None:
    # a shared-strings part under another name still gets its caps
    big = padded("sst", xlsx_reader.MAX_SHARED_STRINGS_BYTES + 1)
    parts = Book(shared=["<si><t>a</t></si>"], sst_part="xl/strs.dat").parts()
    parts["xl/strs.dat"] = big
    assert refusal(zip_parts(parts)) == xlsx_reader.SST_BYTES


# ---- 11: one fixed message, never a part name ----

REFUSED: dict[str, Callable[[], bytes]] = {
    "ratio": lambda: ratio_entry(limit_ok=False),
    "entries": lambda: _entries(1_001),
    "vba": lambda: with_parts(**{"xl/vbaProject.bin": b"\x00"}),
    "xlsb": lambda: with_parts(**{"xl/workbook.bin": b"\x00"}),
    "dtd": lambda: with_replaced(
        SHEET, (XML_DECL + f'<!DOCTYPE w><worksheet xmlns="{MAIN_NS}"/>').encode()
    ),
    "utf16": lambda: with_replaced(SHEET, f'<worksheet xmlns="{MAIN_NS}"/>'.encode("utf-16")),
    "name": lambda: with_parts(**{"../secret_part.xml": b"<x/>"}),
    "truncated": lambda: Book().build()[:200],
    "styles": lambda: with_replaced("xl/styles.xml", padded("styleSheet", 5 * MiB)),
    "external": lambda: zip_parts(
        {
            **Book().parts(),
            "xl/_rels/workbook.xml.rels": _rels(
                ("rId1", f"{REL_TYPE}/worksheet", "worksheets/sheet1.xml"),
                ("xId2", f"{REL_TYPE}/externalLinkPath", "file:///C:/secret.xlsx"),
            ),
        }
    ),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_refusal_messages_are_fixed(case: str) -> None:
    data = REFUSED[case]()
    message = refusal(data)
    names = zipfile.ZipFile(io.BytesIO(data)).namelist() if case != "truncated" else []
    for name in names:
        assert name not in message
        assert name.rsplit("/", 1)[-1] not in message
    for word in ("secret", "vbaProject", "C:/"):
        assert word not in message


# ---- 13: no socket, no file write ----


@pytest.fixture
def no_writes(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    real_open = builtins.open

    def guarded(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(flag in mode for flag in "wax+"):
            raise AssertionError("the XLSX reader must not write files")
        return real_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded)
    yield


@pytest.mark.usefixtures("no_writes")
@pytest.mark.parametrize("case", ["dtd", "ratio", "vba"])
def test_reader_writes_nothing(case: str) -> None:
    refusal(REFUSED[case]())
    assert reads(Book(sheets=[Sheet("S", rows_xml([["a"], ["b"]]))]).build()) == b"a\r\nb\r\n"
