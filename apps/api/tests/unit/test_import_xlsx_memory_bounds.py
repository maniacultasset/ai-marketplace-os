"""Peak-memory regressions for the stdlib XLSX reader (v2-2 T5; B15; reader switch fix round 1).

Each case is a small upload that once grew peak RSS past the 200 MiB bound before a cap fired.
Peak RSS is measured in a fresh interpreter (`tests.support.rss.peak_rss`), as the operating
system sees it, not with tracemalloc. macOS `ru_maxrss` can under-report many small objects, so
the Linux CI run is the strict one.
"""

from __future__ import annotations

import bz2
import io
import random
import struct
import time
import zipfile
import zlib

import pytest
from app.services.imports import xlsx_cells, xlsx_reader
from app.services.imports.csv_file import ImportFileError
from app.services.imports.xlsx_reader import xlsx_to_csv
from tests.support.cpu import assert_within
from tests.support.rss import peak_rss
from tests.support.xlsx_books import MAIN_NS, XML_DECL, Book, Sheet, zip_parts

MiB = 1024 * 1024
BOUND = 200 * MiB
SHEET = "xl/worksheets/sheet1.xml"


# ---- F23: bzip2 and LZMA members (moved from repro r1 tester) ----


def _zip(parts: dict[str, bytes], method: int, payload: bytes, crc: int) -> bytes:
    """A zip whose worksheet member is `payload` in `method`, declaring a small size (a lie)."""
    body, directory, count = io.BytesIO(), io.BytesIO(), 0

    def add(name: str, kind: int, data: bytes, crc32: int, size: int) -> None:
        nonlocal count
        offset, raw = body.tell(), name.encode()
        body.write(
            struct.pack(
                "<4sHHHHHIIIHH",
                b"PK\x03\x04",
                63,
                0,
                kind,
                0,
                0,
                crc32,
                len(data),
                size,
                len(raw),
                0,
            )
            + raw
            + data
        )
        directory.write(
            struct.pack(
                "<4sHHHHHHIIIHHHHHII",
                b"PK\x01\x02",
                63,
                63,
                0,
                kind,
                0,
                0,
                crc32,
                len(data),
                size,
                len(raw),
                0,
                0,
                0,
                0,
                0,
                offset,
            )
            + raw
        )
        count += 1

    for name, data in parts.items():
        if name != SHEET:
            packer = zlib.compressobj(9, zlib.DEFLATED, -15)
            add(
                name,
                zipfile.ZIP_DEFLATED,
                packer.compress(data) + packer.flush(),
                zlib.crc32(data),
                len(data),
            )
    add(SHEET, method, payload, crc, 4_000)
    cd, at = directory.getvalue(), body.tell()
    end = struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, count, count, len(cd), at, 0)
    return body.getvalue() + cd + end


def _compression_bomb(method: int, mib: int) -> bytes:
    head = (XML_DECL + f'<worksheet xmlns="{MAIN_NS}"><sheetData/>').encode()
    tail = b"</worksheet>"
    # zipfile's own LZMA member framing (a private class, absent from the type stubs)
    lzma_packer = zipfile.LZMACompressor()  # type: ignore[attr-defined]
    packer = bz2.BZ2Compressor(9) if method == zipfile.ZIP_BZIP2 else lzma_packer
    block = b" " * MiB
    out, crc = [packer.compress(head)], zlib.crc32(head)
    for _ in range(mib):
        out.append(packer.compress(block))
        crc = zlib.crc32(block, crc)
    out += [packer.compress(tail), packer.flush()]
    return _zip(Book().parts(), method, b"".join(out), zlib.crc32(tail, crc))


@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA], ids=["bzip2", "lzma"])
def test_compression_bomb_stays_under_the_memory_bound(method: int) -> None:
    rss = peak_rss(_compression_bomb(method, 1_024), timeout=300)
    assert rss.growth <= BOUND, f"growth {rss.growth / MiB:.0f} MiB, outcome {rss.outcome}"
    assert rss.outcome == "the file is not a readable XLSX workbook"


# ---- F27/F30 (CPU) and F28/F29 (memory): long number-format codes ----


def _styles(*codes: str) -> bytes:
    formats = "".join(
        f'<numFmt numFmtId="{164 + i}" formatCode="{code}"/>' for i, code in enumerate(codes)
    )
    xfs = '<xf numFmtId="0"/>' + "".join(f'<xf numFmtId="{164 + i}"/>' for i in range(len(codes)))
    return (
        XML_DECL + f'<styleSheet xmlns="{MAIN_NS}"><numFmts>{formats}</numFmts>'
        f"<cellXfs>{xfs}</cellXfs></styleSheet>"
    ).encode()


def _styled_book(styles: bytes, sheet_data: str) -> bytes:
    """A stored (uncompressed) book: no ratio cap can stop it before the styles are read."""
    parts = Book(sheets=[Sheet("S", sheet_data)]).parts()
    parts["xl/styles.xml"] = styles
    return zip_parts(parts, zipfile.ZIP_STORED)


def _refusal(data: bytes) -> str:
    with pytest.raises(ImportFileError) as error:
        xlsx_to_csv(data)
    return error.value.report.errors[0].message


def test_format_code_at_excels_limit_reads() -> None:
    code = "0" * xlsx_reader.MAX_FORMAT_CODE
    data = _styled_book(
        _styles(code), '<sheetData><row r="1"><c r="A1" s="1"><v>7</v></c></row></sheetData>'
    )
    assert xlsx_to_csv(data).csv == ("0" * (len(code) - 1) + "7\r\n").encode()


def test_format_code_past_excels_limit_is_refused() -> None:
    code = "0" * (xlsx_reader.MAX_FORMAT_CODE + 1)
    data = _styled_book(_styles(code), "<sheetData/>")
    assert _refusal(data) == xlsx_reader.FORMAT_CODE
    assert xlsx_reader.FORMAT_CODE in xlsx_reader.MESSAGES


def test_unclosed_bracket_format_codes_are_refused_fast() -> None:
    # the date-format regex is quadratic on unclosed `[`: 23 s per such code before the cap
    data = _styled_book(_styles(*["d" + "[" * 250_000] * 2), "<sheetData/>")
    start = time.perf_counter()
    assert _refusal(data) == xlsx_reader.FORMAT_CODE
    assert time.perf_counter() - start < 2


def test_zero_padding_format_bomb_stays_under_the_memory_bound() -> None:
    cells = "".join(f'<c s="1"><v>{1 + i % 9}</v></c>' for i in range(1_024))
    data = _styled_book(_styles("0" * 260_000), f"<sheetData><row>{cells}</row></sheetData>")
    rss = peak_rss(data)
    assert rss.growth <= BOUND, f"growth {rss.growth / MiB:.0f} MiB, outcome {rss.outcome}"
    assert rss.outcome == xlsx_reader.FORMAT_CODE


def test_cell_output_is_charged_before_the_row_is_built(monkeypatch: pytest.MonkeyPatch) -> None:
    # a one-digit `<v>` padded to 200 characters: the row budget must count the output text
    monkeypatch.setattr(xlsx_reader, "MAX_CSV_BYTES", 1_000)

    def built(self: object) -> None:
        raise AssertionError("the over-budget row was built and written")

    monkeypatch.setattr(xlsx_reader._Sheet, "_end_row", built)
    cells = "".join('<c s="1"><v>1</v></c>' for _ in range(10))
    data = _styled_book(_styles("0" * 200), f"<sheetData><row>{cells}</row></sheetData>")
    assert _refusal(data) == xlsx_reader.TOO_LARGE_CSV


def test_duration_check_runs_once_per_cell_format(monkeypatch: pytest.MonkeyPatch) -> None:
    # F25: the elapsed-time check ran once per numeric cell, not once per cell format
    calls: list[str] = []
    original = xlsx_cells.is_duration_format

    def counted(fmt: str) -> bool:
        calls.append(fmt)
        return original(fmt)

    monkeypatch.setattr(xlsx_cells, "is_duration_format", counted)
    monkeypatch.setattr(xlsx_reader, "is_duration_format", counted, raising=False)
    rows = "".join(f'<row><c s="1"><v>{45000 + i}</v></c></row>' for i in range(200))
    converted = xlsx_to_csv(_styled_book(_styles("yyyy-mm-dd"), f"<sheetData>{rows}</sheetData>"))
    assert converted.csv.startswith(b"2023-03-15\r\n")
    assert len(calls) <= 2  # one per cell format (General, then the date format)


# ---- F24: the row budget counts UTF-8 bytes; F26: and the cost of each kept piece ----

EMOJI = [chr(0x1F600 + i) for i in range(64)]


def _inline_book(inner: str) -> bytes:
    cell = f'<c r="A1" t="inlineStr"><is>{inner}</is></c>'
    book = Book(sheets=[Sheet("S", f'<sheetData><row r="1">{cell}</row></sheetData>')])
    return zip_parts(book.parts(), level=9)


def _row_never_built(monkeypatch: pytest.MonkeyPatch, cap: int) -> None:
    monkeypatch.setattr(xlsx_reader, "MAX_CSV_BYTES", cap)

    def built(self: object) -> None:
        raise AssertionError("the over-budget row was built and written")

    monkeypatch.setattr(xlsx_reader._Sheet, "_end_row", built)


def test_astral_text_is_charged_in_utf8_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    # 300 characters of 4 bytes each: 1,200 bytes against a 1,000-byte budget
    _row_never_built(monkeypatch, 1_000)
    assert _refusal(_inline_book(f"<t>{EMOJI[0] * 300}</t>")) == xlsx_reader.TOO_LARGE_CSV


def test_many_short_inline_pieces_are_charged_their_overhead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1,000 bytes of text in 500 kept pieces: each piece is a Python object, not 2 bytes
    _row_never_built(monkeypatch, 10_000)
    assert _refusal(_inline_book("<t>ab</t>" * 500)) == xlsx_reader.TOO_LARGE_CSV


def test_ascii_inline_text_under_the_budget_still_reads() -> None:
    converted = xlsx_to_csv(_inline_book("<r><t>ab</t></r>" * 500))
    assert converted.csv == b"ab" * 500 + b"\r\n"


def test_astral_inline_text_stays_under_the_memory_bound() -> None:
    rnd = random.Random(24)  # noqa: S311 - a fixed fixture seed, not security
    runs = "".join(
        f"<r><t>_x0041_{''.join(rnd.choices(EMOJI, k=60_000))}</t></r>" for _ in range(166)
    )
    data = _inline_book(runs)
    assert len(data) < 10 * MiB
    rss = peak_rss(data, timeout=300)
    assert rss.growth <= BOUND, f"growth {rss.growth / MiB:.0f} MiB, outcome {rss.outcome}"
    assert rss.outcome == xlsx_reader.TOO_LARGE_CSV


def test_millions_of_inline_pieces_stay_under_the_memory_bound() -> None:
    rnd = random.Random(26)  # noqa: S311 - a fixed fixture seed, not security
    letters = "abcd"  # random enough to keep the ratio under the cap, small enough to upload
    chars = rnd.choices(letters, k=13_000_000)
    pieces = "".join(f"<t>{a}{b}</t>" for a, b in zip(chars[::2], chars[1::2], strict=True))
    data = _inline_book(pieces)
    assert len(data) < 10 * MiB
    rss = peak_rss(data, timeout=300)
    assert rss.growth <= BOUND, f"growth {rss.growth / MiB:.0f} MiB, outcome {rss.outcome}"
    assert rss.outcome == xlsx_reader.TOO_LARGE_CSV


def test_styles_full_of_max_length_bracket_codes_parse_fast() -> None:
    # F27/F30 re-check: at the 255-character cap, a 4 MiB styles part of distinct unclosed-bracket
    # codes, each referenced by a cell format, costs well under a second of date checks
    count = 13_000
    data = _styled_book(_styles(*["[" * 254 + "d"] * count), "<sheetData/>")
    start = time.perf_counter()
    assert xlsx_to_csv(data).sheet == "S"
    assert time.perf_counter() - start < 5


# ---- F31: shared-string text goes straight into the buffer (moved from repro r2 tester) ----


def _sst_book(text: str) -> bytes:
    sheet = Sheet("S", '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData>')
    return zip_parts(Book(sheets=[sheet], shared=[f"<si><t>{text}</t></si>"]).parts(), level=9)


def test_shared_string_pieces_are_never_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    # child elements split one `<t>` into many pieces; none may wait in a list until `</t>`
    kept: list[int] = []
    original = xlsx_reader._SharedStrings.end

    def end(self: xlsx_reader._SharedStrings, name: str) -> None:
        kept.append(len(self.pieces))
        original(self, name)

    monkeypatch.setattr(xlsx_reader._SharedStrings, "end", end)
    converted = xlsx_to_csv(_sst_book("<b/>".join("ab" * 1_000)))
    assert converted.csv == b"ab" * 1_000 + b"\r\n"
    assert max(kept) == 0


def test_shared_string_runs_still_join_in_order() -> None:
    sst = "<si><t>x</t></si><si><r><t>a<b/>b</t></r><rPh><t>skip</t></rPh><r><t>c</t></r></si>"
    sheet = Sheet("S", '<sheetData><row r="1"><c r="A1" t="s"><v>1</v></c></row></sheetData>')
    book = Book(sheets=[sheet], shared=[sst])
    assert xlsx_to_csv(zip_parts(book.parts())).csv == b"abc\r\n"


def test_millions_of_cjk_shared_string_pieces_stay_under_the_memory_bound() -> None:
    rnd = random.Random(7)  # noqa: S311 - a fixed fixture seed, not security
    # one 3-byte CJK character (never an interned str) then `<b/>`: about 3.5M pieces
    letters = rnd.choices([chr(0x4E00 + i) for i in range(16)], k=3_500_000)
    data = _sst_book("<b/>".join(letters))
    assert len(data) < 10 * MiB
    rss = peak_rss(data, timeout=300)
    assert rss.growth <= BOUND, f"growth {rss.growth / MiB:.0f} MiB, outcome {rss.outcome}"


def test_millions_of_ascii_shared_string_pieces_stay_under_the_memory_bound() -> None:
    rnd = random.Random(31)  # noqa: S311 - a fixed fixture seed, not security
    chars = rnd.choices("abcd", k=8_000_000)
    pieces = "<b/>".join(f"{a}{b}" for a, b in zip(chars[::2], chars[1::2], strict=True))
    data = _sst_book(pieces)
    assert len(data) < 10 * MiB
    rss = peak_rss(data, timeout=300)
    assert rss.growth <= BOUND, f"growth {rss.growth / MiB:.0f} MiB, outcome {rss.outcome}"


# ---- F31 re-check: any splitter, at the part cap, with the big string never referenced ----


def _split_sst_book(splitter: str, pieces: int) -> bytes:
    # cell A1 reads the small string 0; string 1 is one `<t>` cut into `pieces` two-letter pieces
    # (a one-letter str is a shared singleton, so it would cost the old reader nothing),
    # never referenced, so no row budget can refuse the upload before the whole part is read
    rnd = random.Random(pieces)  # noqa: S311 - a fixed fixture seed, not security
    pairs = [a + b for a in "abcd" for b in "abcd"]
    big = splitter.join(rnd.choices(pairs, k=pieces))  # random: a repeat would trip the ratio cap
    shared = [f"<si><t>ok</t></si><si><t>{big}</t></si>"]
    sheet = Sheet("S", '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData>')
    return zip_parts(Book(sheets=[sheet], shared=shared).parts(), level=9)


def test_shared_string_split_by_elements_to_the_part_cap_stays_under_the_memory_bound() -> None:
    data = _split_sst_book("<b/>", 4_000_000)  # 24.0 MB of XML, just under the 24 MiB cap
    assert len(data) < 4 * MiB
    start = time.perf_counter()
    rss = peak_rss(data, timeout=300)
    assert_within(time.perf_counter() - start, 120)  # includes the RSS child process
    assert rss.outcome == "accepted", rss.outcome
    assert rss.growth <= BOUND, f"growth {rss.growth / MiB:.0f} MiB"


@pytest.mark.parametrize("splitter", ["<!---->", "<?p?>"], ids=["comment", "pi"])
def test_shared_string_split_by_comments_or_pis_is_refused_as_long_text(splitter: str) -> None:
    # comments and processing instructions are not tags: the text-length check spans them
    rss = peak_rss(_split_sst_book(splitter, 1_000_000), timeout=300)
    assert rss.outcome == xlsx_reader.LONG_TEXT
    assert rss.growth <= BOUND, f"growth {rss.growth / MiB:.0f} MiB"


def test_shared_string_split_by_cdata_reads_whole() -> None:
    converted = xlsx_to_csv(_split_sst_book("<![CDATA[]]>", 2_000))
    assert converted.csv == b"ok\r\n"
    sst = "<si><t>a<![CDATA[<b>]]>c<!--x--><?p?>d<e>f</e></t></si>"
    sheet = Sheet("S", '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData>')
    book = Book(sheets=[sheet], shared=[sst])
    assert xlsx_to_csv(zip_parts(book.parts())).csv == b"a<b>cdf\r\n"
