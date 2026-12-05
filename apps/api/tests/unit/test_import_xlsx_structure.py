"""v2-2 T2/T4/T5 (B13, B15; reader switch, VD answer 19): the XLSX reader's streaming checks.

The reader never builds a tree: it reads the sheet and the shared strings tag by tag with expat
and checks every cap on the start tag, before a row is padded or a gap filled. These tests hold
the caps at their edges and replay every hostile fixture from the four review rounds of the
earlier openpyxl reader (their repros moved here), each now refused or read within the 200 MiB
bound (B15). In-process peaks are `tracemalloc` (it sees expat's buffers too); the large
legitimate fixtures measure peak RSS in a fresh process (`test_import_xlsx.py` part 2).
"""

from __future__ import annotations

import io
import itertools
import os
import string
import time
import tracemalloc
import zipfile
from collections.abc import Callable

import pytest
from app.services.imports import xlsx_reader
from app.services.imports.csv_file import ImportFileError
from app.services.imports.xlsx_reader import xlsx_to_csv
from tests.support.xlsx_books import (
    MAIN_NS,
    REL_TYPE,
    XML_DECL,
    Book,
    Sheet,
    cell_xml,
    relationships,
    rows_xml,
    zip_parts,
)

MiB = 1024 * 1024
PEAK = 200 * MiB  # B15
CELL = '<c r="A1" t="inlineStr"><is><t>a</t></is></c>'


def outcome(data: bytes, sheet_name: str | None = None) -> bytes | str:
    """The CSV bytes, or the refusal message."""
    try:
        return xlsx_to_csv(data, sheet_name).csv
    except ImportFileError as error:
        message = error.report.errors[0].message
        assert message in xlsx_reader.MESSAGES
        return message


def sheet(data: str) -> bytes:
    return Book(sheets=[Sheet("S", data)]).build()


def row(cells: str) -> bytes:
    return sheet(f'<sheetData><row r="1">{cells}</row></sheetData>')


def noisy(unit: str, count: int, every: int = 40) -> str:
    """`count` copies of `unit` with a random comment every `every`: stays under 100:1."""
    whole, rest = divmod(count, every)
    noise = "".join(unit * every + f"<!--{os.urandom(8).hex()}-->" for _ in range(whole))
    return noise + unit * rest


def peak_of(data: bytes) -> tuple[int, bytes | str]:
    tracemalloc.start()
    try:
        result = outcome(data)
        return tracemalloc.get_traced_memory()[1], result
    finally:
        tracemalloc.stop()


# ---- columns and cells, on the start tag ----

COLUMNS = xlsx_reader.MAX_SHEET_COLUMNS


def test_cells_per_row_at_cap_pass_and_one_over_refused() -> None:
    assert outcome(row("<c/>" * COLUMNS)) == b"," * (COLUMNS - 1) + b"\r\n"
    assert outcome(row("<c/>" * (COLUMNS + 1))) == xlsx_reader.TOO_MANY_COLUMNS


def test_column_cap_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_reader, "MAX_SHEET_COLUMNS", 10 * COLUMNS)
    assert outcome(row("<c/>" * (COLUMNS + 1))) == b"," * COLUMNS + b"\r\n"


def test_prefixed_main_namespace_is_read() -> None:
    data = (
        XML_DECL + f'<x:worksheet xmlns:x="{MAIN_NS}"><x:sheetData><x:row r="1">'
        '<x:c r="A1" t="inlineStr"><x:is><x:t>p</x:t></x:is></x:c></x:row></x:sheetData>'
        "</x:worksheet>"
    ).encode()
    parts = Book().parts()
    parts["xl/worksheets/sheet1.xml"] = data
    assert outcome(zip_parts(parts)) == b"p\r\n"


def test_foreign_namespace_rows_and_cells_are_not_read() -> None:
    foreign = '<f:row xmlns:f="urn:x" r="2"><f:c r="A2"><f:v>1</f:v></f:c></f:row>'
    data = f'<sheetData><row r="1">{CELL}<f:c xmlns:f="urn:x"/></row>{foreign}</sheetData>'
    assert outcome(sheet(data)) == b"a\r\n"


def test_row_children_that_are_not_cells_are_never_read_as_cells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # moved from repro r9 (round 2): openpyxl read every row child as a cell, the guard counted
    # only `<c>`; the reader reads only `<c>`, so there is nothing left to disagree about
    monkeypatch.setattr(xlsx_reader, "MAX_SHEET_COLUMNS", 2)
    cells = '<x r="A1"><v>1</v></x><x r="B1"><v>2</v></x><x r="C1"><v>3</v></x>'
    assert outcome(row(cells)) == b"\r\n"
    real = '<c r="A1"><v>1</v></c><c r="B1"><v>2</v></c><c r="C1"><v>3</v></c>'
    assert outcome(row(real)) == xlsx_reader.TOO_MANY_COLUMNS


def test_sheet_cell_cap_at_cap_and_one_over(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_reader, "MAX_SHEET_CELLS", 10)
    rows = "".join(f'<row r="{r}"><c r="E{r}"/></row>' for r in (1, 2))
    assert outcome(sheet(f"<sheetData>{rows}</sheetData>")) == b",,,,\r\n,,,,\r\n"
    over = rows + '<row r="3"><c r="A3"/></row>'
    assert outcome(sheet(f"<sheetData>{over}</sheetData>")) == xlsx_reader.TOO_MANY_CELLS


def test_cell_cap_counts_padding_before_it_is_built(monkeypatch: pytest.MonkeyPatch) -> None:
    # one far cell is refused on its start tag, before the row is padded out to it
    monkeypatch.setattr(xlsx_reader, "MAX_SHEET_CELLS", 100)
    assert outcome(row('<c r="CW1"/>')) == xlsx_reader.TOO_MANY_CELLS  # column 101


# ---- rows and cells out of order (moved from repros r4 and r5, round 1) ----


def test_r4_rows_out_of_order_are_refused() -> None:
    data = (
        f'<sheetData><row r="1">{cell_xml(1, 1, "h")}</row>'
        f'<row r="5">{cell_xml(5, 1, "five")}</row>'
        f'<row r="3">{cell_xml(3, 1, "three")}</row></sheetData>'
    )
    assert outcome(sheet(data)) == xlsx_reader.ORDER


def test_r5_cells_out_of_order_are_refused() -> None:
    data = f'<sheetData><row r="1">{cell_xml(1, 3, "C")}{cell_xml(1, 1, "A")}</row></sheetData>'
    assert outcome(sheet(data)) == xlsx_reader.ORDER


@pytest.mark.parametrize(
    "data",
    [
        '<sheetData><row r="1"/><row r="1"/></sheetData>',
        '<sheetData><row r="1"><c r="A1"/><c r="A1"/></row></sheetData>',
        '<sheetData><row r="2"/><row r="1"/></sheetData>',
        '<sheetData><row r="1"><c r="B1"/><c/><c r="B1"/></row></sheetData>',
    ],
    ids=["row-repeated", "cell-repeated", "row-backwards", "cell-backwards-after-unreferenced"],
)
def test_repeated_or_backwards_rows_and_cells_are_refused(data: str) -> None:
    assert outcome(sheet(data)) == xlsx_reader.ORDER


def test_order_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    # without the order check a backwards row would be written in the wrong place
    data = f'<sheetData><row r="2">{cell_xml(2, 1, "b")}</row><row r="1">{cell_xml(1, 1, "a")}</row></sheetData>'
    real = xlsx_reader._Sheet._row

    def no_order(self: xlsx_reader._Sheet, attrs: list[str]) -> None:
        self.row_number = 0
        real(self, attrs)

    monkeypatch.setattr(xlsx_reader._Sheet, "_row", no_order)
    assert outcome(sheet(data)) != xlsx_reader.ORDER


def test_row_cap_is_checked_on_the_start_tag() -> None:
    cap = xlsx_reader.MAX_SHEET_ROWS
    assert outcome(sheet(f'<sheetData><row r="{cap + 1}"/></sheetData>')) == (
        xlsx_reader.TOO_MANY_ROWS
    )
    unnumbered = "<sheetData>" + noisy("<row/>", cap + 1) + "</sheetData>"
    assert outcome(sheet(unnumbered)) == xlsx_reader.TOO_MANY_ROWS
    at_cap = "<sheetData>" + noisy("<row/>", cap) + "</sheetData>"
    assert outcome(sheet(at_cap)) == b"\r\n" * cap


# ---- text nodes and tags ----

TEXT = xlsx_reader.MAX_TEXT_BYTES


def _text(size: int) -> str:
    return os.urandom(size // 2 + 1).hex()[:size]


def _inline_text(body: str) -> bytes:
    return row(f'<c r="A1" t="inlineStr"><is><t>{body}</t></is></c>')


def _shared_text(body: str) -> bytes:
    data = '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData>'
    return Book(sheets=[Sheet("S", data)], shared=[f"<si><t>{body}</t></si>"]).build()


@pytest.mark.parametrize("build", [_inline_text, _shared_text], ids=["inline", "shared"])
def test_text_node_at_cap_passes_and_one_over_refused(build: Callable[[str], bytes]) -> None:
    # the cap is on the bytes from one tag's start to the next: `<t>` and its text
    text = _text(TEXT - len("<t>"))
    assert outcome(build(text)) == text.encode() + b"\r\n"
    assert outcome(build(_text(TEXT - len("<t>") + 1))) == xlsx_reader.LONG_TEXT


@pytest.mark.parametrize(
    "split",
    [
        lambda a, b: f"{a}<!--x-->{b}",
        lambda a, b: f"{a}<![CDATA[{b}]]>",
    ],
    ids=["comment", "cdata"],
)
def test_split_text_is_still_one_text_node(split: Callable[[str, str], str]) -> None:
    half = _text(TEXT // 2 + 1)
    assert outcome(_inline_text(split(half, half))) == xlsx_reader.LONG_TEXT


def test_long_attribute_is_refused() -> None:
    assert outcome(row(f'<c r="A1" x="{_text(TEXT + 1)}"/>')) == xlsx_reader.LONG_TEXT


def test_unfinished_tag_is_refused_while_expat_buffers_it() -> None:
    # a tag that never closes: refused once more than two caps are pending, not at the end
    data = f'<sheetData><row r="1"><c r="A1" x="{_text(3 * TEXT)}'
    parts = Book().parts()
    parts["xl/worksheets/sheet1.xml"] = (XML_DECL + f'<worksheet xmlns="{MAIN_NS}">{data}').encode()
    assert outcome(zip_parts(parts)) == xlsx_reader.LONG_TEXT


def test_unfinished_tag_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    real = xlsx_reader._Part._feed

    def no_pending_check(self: xlsx_reader._Part, chunk: bytes, fed: int, *, final: bool) -> None:
        real(self, chunk, 0, final=final)

    monkeypatch.setattr(xlsx_reader._Part, "_feed", no_pending_check)
    data = f'<sheetData><row r="1"><c r="A1" x="{_text(3 * TEXT)}'
    parts = Book().parts()
    parts["xl/worksheets/sheet1.xml"] = (XML_DECL + f'<worksheet xmlns="{MAIN_NS}">{data}').encode()
    assert outcome(zip_parts(parts)) == xlsx_reader.NOT_XLSX


def test_text_cap_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_reader, "MAX_TEXT_BYTES", 4 * TEXT)
    text = _text(TEXT + 1)
    assert outcome(_inline_text(text)) == text.encode() + b"\r\n"


def test_one_huge_cell_stays_under_the_memory_bound() -> None:
    # code-review probe (round 1): a 40 MB inline-string cell peaked at 350 MiB under openpyxl
    peak, result = peak_of(_inline_text(_text(40_000_000)))
    assert result == xlsx_reader.LONG_TEXT
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


def test_row_text_over_the_csv_cap_is_refused_while_streaming() -> None:
    # 48 cells of 250 KiB: each text node is legal, the row is not
    cells = "".join(f'<c t="inlineStr"><is><t>{_text(250_000)}</t></is></c>' for _ in range(48))
    assert outcome(row(cells)) == xlsx_reader.TOO_LARGE_CSV


def test_shared_string_reuse_is_counted_before_it_is_decoded() -> None:
    # one 200 KiB shared string named by 1,000 cells: refused on the row's text, not built
    text = _text(200_000)
    cells = '<c t="s"><v>0</v></c>' * 1_000
    data = f'<sheetData><row r="1">{cells}</row></sheetData>'
    book = Book(sheets=[Sheet("S", data)], shared=[f"<si><t>{text}</t></si>"]).build()
    peak, result = peak_of(book)
    assert result == xlsx_reader.TOO_LARGE_CSV
    assert peak <= PEAK


# ---- attributes and depth ----


def _attributes(count: int) -> str:
    names = (f"a{i}" for i in range(count))
    return "".join(f' {name}=""' for name in names)


def test_attributes_at_cap_pass_and_one_over_refused() -> None:
    cap = xlsx_reader.MAX_ATTRIBUTES
    assert outcome(row(f'<c r="A1"{_attributes(cap - 1)}/>')) == b'""\r\n'  # r is one of them
    assert outcome(row(f'<c r="A1"{_attributes(cap)}/>')) == xlsx_reader.ATTRIBUTES


def test_attribute_cap_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_reader, "MAX_ATTRIBUTES", 10_000)
    assert outcome(row(f'<c r="A1"{_attributes(256)}/>')) == b'""\r\n'


def _attribute_bomb(where: str, attributes: int = 2_731, elements: int = 4_000) -> bytes:
    letters = string.ascii_letters
    names = [a for n in (1, 2) for a in map("".join, itertools.product(letters, repeat=n))]
    head = "<x" + "".join(f' {a}=""' for a in names[:attributes])
    body = "".join(f'{head} zzz="{os.urandom(100).hex()}"/>' for _ in range(elements))
    if where == "loose":
        data = f'<sheetData><row r="1">{CELL}</row></sheetData>{body}'
    else:
        data = f'<sheetData><row r="1">{CELL}{body}</row></sheetData>'
    return sheet(data)


@pytest.mark.parametrize("where", ["loose", "row"])
def test_attribute_heavy_elements_stay_under_the_memory_bound(where: str) -> None:
    # moved from the round 4 repro (F20): a 0.94 MiB upload peaked near 400 MiB under openpyxl
    book = _attribute_bomb(where)
    assert len(book) < MiB
    peak, result = peak_of(book)
    assert result == xlsx_reader.ATTRIBUTES
    assert peak < PEAK, f"{where}: peak {peak / MiB:.1f} MiB"


def test_depth_at_cap_passes_and_one_over_refused() -> None:
    cap = xlsx_reader.MAX_DEPTH

    def nested(depth: int) -> bytes:  # the worksheet root is depth 1
        inner = "<x>" * (depth - 1) + "</x>" * (depth - 1)
        return sheet(f"<sheetData/>{inner}")

    assert outcome(nested(cap)) == b""
    assert outcome(nested(cap + 1)) == xlsx_reader.DEPTH


def test_deep_nesting_stays_under_the_memory_bound() -> None:
    # 5M unclosed elements would make expat keep a 5M-entry tag stack
    peak, result = peak_of(sheet(noisy("<x>", 5_000_000)))
    assert result == xlsx_reader.DEPTH
    assert peak <= PEAK


# ---- the openpyxl-round fixtures, each now refused or read within the bound ----


def test_one_row_of_duplicate_cells_stays_under_the_memory_bound() -> None:
    # round 1 r1 (F0/F3/F6): 1.2M `<c r="A1"/>` in one row peaked at 646 MiB under openpyxl
    peak, result = peak_of(row(noisy('<c r="A1"/>', 1_200_000)))
    assert result == xlsx_reader.ORDER
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


def test_one_wide_row_of_bare_cells_stays_under_the_memory_bound() -> None:
    # round 1 F3: one row of bare `<c/>`
    peak, result = peak_of(row(noisy("<c/>", 1_200_000)))
    assert result == xlsx_reader.TOO_MANY_COLUMNS
    assert peak <= PEAK


def test_one_row_of_many_elements_stays_under_the_memory_bound() -> None:
    # round 1 D-19: one row of 1M `<x/>` peaked at 306 MiB under openpyxl
    peak, result = peak_of(row(noisy("<x/>", 1_000_000)))
    assert result == b"\r\n"
    assert peak <= PEAK


def test_one_shared_string_of_many_runs_stays_under_the_memory_bound() -> None:
    # round 1 F7: 1.5M runs in one <si> peaked at 681 MiB RSS under openpyxl
    run = "<r><t>a</t></r>"
    data = '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData>'
    book = Book(sheets=[Sheet("S", data)], shared=[f"<si>{noisy(run, 300_000)}</si>"]).build()
    peak, result = peak_of(book)
    assert result == b"a" * 300_000 + b"\r\n"
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


@pytest.mark.parametrize("name", ["docProps/core.xml", "xl/workbook.xml"])
def test_padded_package_part_stays_under_the_memory_bound(name: str) -> None:
    # round 1 r2 (F1/F5): 3M small elements in core.xml peaked at 245 MiB under openpyxl
    parts = Book().parts()
    head = parts.get(name, (XML_DECL + "<x></x>").encode())
    cut = head.index(b">", head.index(b"?>") + 2) + 1
    parts[name] = head[:cut] + noisy("<x/>", 3_000_000).encode() + head[cut:]
    peak, result = peak_of(zip_parts(parts))
    # core.xml is never opened; the workbook keeps its 1 MiB cap
    assert result == (b"a\r\n" if name.startswith("docProps") else xlsx_reader.PART_BYTES)
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


def test_repeated_row_numbers_stay_under_the_memory_bound() -> None:
    # round 3 r10 (F16-F18): 3M `<row r="1"/>` peaked at 239 MiB under openpyxl
    header = '<row r="1"><c t="inlineStr"><is><t>sku</t></is></c></row>'
    repeated = noisy('<row r="1"/>', 3_000_000)
    peak, result = peak_of(sheet(f"<sheetData>{header}{repeated}</sheetData>"))
    assert result == xlsx_reader.ORDER
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


def test_loose_shared_string_elements_stay_under_the_memory_bound() -> None:
    # round 2 r7 (F10/F12/F15): 5M loose `<x/>` peaked at 382 MiB under openpyxl
    parts = Book(
        sheets=[Sheet("S", '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData>')],
        shared=["<si><t>a</t></si>"],
    ).parts()
    body = "<si><t>a</t></si>" + noisy("<x/>", 5_000_000)
    parts["xl/sharedStrings.xml"] = (XML_DECL + f'<sst xmlns="{MAIN_NS}">{body}</sst>').encode()
    peak, result = peak_of(zip_parts(parts))
    assert result == b"a\r\n"
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


@pytest.mark.parametrize("unit", ["<x/>", "<c/>"], ids=["element", "cell"])
def test_loose_worksheet_elements_stay_under_the_memory_bound(unit: str) -> None:
    # round 2 r8 (F11/F13; D-20): 3M `<x/>` in `<sheetViews>` peaked at 230 MiB under openpyxl
    peak, result = peak_of(sheet(f"<sheetViews>{noisy(unit, 3_000_000)}</sheetViews>"))
    assert result == b""
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


def test_padded_chart_sheet_is_never_opened() -> None:
    # round 2 r6 (F9): 5M `<x/>` in a chart sheet peaked at 406 MiB under openpyxl
    chart = "xl/chartsheets/sheet2.xml"
    parts = Book(sheets=[Sheet("S", rows_xml([["a"]])), Sheet("C", chart=True)]).parts()
    parts[chart] = (
        XML_DECL + f'<chartsheet xmlns="{MAIN_NS}"><sheetPr/>'
        f"{noisy('<x/>', 5_000_000)}</chartsheet>"
    ).encode()
    peak, result = peak_of(zip_parts(parts))
    assert result == b"a\r\n"
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


def test_one_inline_string_of_many_runs_is_read_in_linear_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 150,000 runs in one inline string, near the most the row budget allows now that each
    # kept piece is charged its cost (fix round 1, F26). Joining the string once per run is
    # quadratic, but at this size still fast, so the proof is structural: the runs' pieces are
    # kept and joined exactly once, at `</is>`
    runs = 150_000
    joins: list[int] = []
    take = xlsx_reader._Part.take

    def counted(self: xlsx_reader._Part) -> str:
        joins.append(len(self.pieces))
        return take(self)

    monkeypatch.setattr(xlsx_reader._Part, "take", counted)
    run = "<r><t>a</t></r>"
    cell = f'<c r="A1" t="inlineStr"><is>{noisy(run, runs)}</is></c>'
    data = row(cell)
    start = time.perf_counter()
    result = outcome(data)
    seconds = time.perf_counter() - start
    assert result == b"a" * runs + b"\r\n"
    assert joins == [runs]  # one join, at `</is>`, over every run's piece
    assert seconds < 5, f"{seconds:.1f} s"


@pytest.mark.parametrize(
    ("name", "size"), [("docProps/core.xml", 20 * MiB), ("xl/workbook.xml", 40 * MiB)]
)
def test_relabelled_package_part_stays_under_the_memory_bound(name: str, size: int) -> None:
    # round 2 F14: core.xml declared as shared strings peaked at 283 MiB, the workbook declared
    # as a worksheet at 555 MiB, under openpyxl; the reader never reads the content types
    parts = Book().parts()
    base = parts.get(name, (XML_DECL + "<x></x>").encode())
    cut = base.index(b">", base.index(b"?>") + 2) + 1
    parts[name] = base[:cut] + noisy("<xAbc/>", size // 7).encode() + base[cut:]
    override = f'<Override PartName="/{name}" ContentType="x"/></Types>'.encode()
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(b"</Types>", override)
    peak, result = peak_of(zip_parts(parts))
    assert result == (b"a\r\n" if name.startswith("docProps") else xlsx_reader.PART_BYTES)
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


# ---- chart sheets (B13; round 3 F19, round 4 F22, D-23, D-24): skipped, never opened ----

_XDR = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_DML = "http://schemas.openxmlformats.org/drawingml/2006/main"
_CHART_RELS = "xl/chartsheets/_rels/sheet3.xml.rels"  # the tab "C"


def _png(size: int) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(out, format="PNG")
    return out.getvalue() + os.urandom(size)


def _real_chart_book() -> bytes:
    """A chart tab as Excel saves one: its rels link a drawing, the drawing links a chart, and
    the drawing repeats one 1 MiB picture in 300 anchors (round 3 F19's probe, 306 MiB under
    openpyxl)."""
    anchor = (
        "<xdr:oneCellAnchor><xdr:from><xdr:col>0</xdr:col><xdr:colOff>0</xdr:colOff>"
        "<xdr:row>0</xdr:row><xdr:rowOff>0</xdr:rowOff></xdr:from>"
        '<xdr:ext cx="1" cy="1"/><xdr:pic><xdr:nvPicPr><xdr:cNvPr id="1" name="p"/>'
        "<xdr:cNvPicPr/></xdr:nvPicPr><xdr:blipFill>"
        f'<a:blip xmlns:a="{_DML}" r:embed="rId1"/></xdr:blipFill><xdr:spPr/></xdr:pic>'
        "<xdr:clientData/></xdr:oneCellAnchor>"
    )
    drawing = (
        XML_DECL
        + f'<xdr:wsDr xmlns:xdr="{_XDR}" xmlns:r="{REL_TYPE}">{noisy(anchor, 300, every=1)}</xdr:wsDr>'
    ).encode()
    book = Book(
        sheets=[Sheet("C1", chart=True), Sheet("S", rows_xml([["a"]])), Sheet("C", chart=True)]
    ).parts()
    book[_CHART_RELS] = relationships(
        [
            (f"{REL_TYPE}/drawing", "../drawings/drawing1.xml"),
            (f"{REL_TYPE}/chart", "../charts/chart1.xml"),
        ]
    )
    book["xl/drawings/drawing1.xml"] = drawing
    book["xl/drawings/_rels/drawing1.xml.rels"] = relationships(
        [(f"{REL_TYPE}/image", "../media/image1.png")]
    )
    book["xl/charts/chart1.xml"] = (XML_DECL + "<c:chartSpace xmlns:c='urn:c'/>").encode()
    book["xl/media/image1.png"] = _png(MiB)
    return zip_parts(book)


def test_real_chart_tabs_are_skipped_not_refused() -> None:
    data = _real_chart_book()
    converted = xlsx_to_csv(data)
    assert converted.csv == b"a\r\n"
    assert converted.sheet == "S"
    assert converted.sheets == ["S"]


@pytest.mark.parametrize("name", ["C", "C1"])
def test_a_named_chart_tab_is_unknown(name: str) -> None:
    with pytest.raises(ImportFileError) as caught:
        xlsx_to_csv(_real_chart_book(), name)
    assert caught.value.report.errors[0].field == "request"
    assert caught.value.report.errors[0].message == xlsx_reader.UNKNOWN_SHEET


def test_repeated_chart_sheet_pictures_stay_under_the_memory_bound() -> None:
    peak, result = peak_of(_real_chart_book())
    assert result == b"a\r\n"
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


# ---- the zip directory ----


def test_entry_flood_is_refused_before_zipfile_builds_its_directory() -> None:
    # 60,000 empty entries (about 3 MiB of directory, no Zip64): refused from the end record
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for name, data in Book().parts().items():
            archive.writestr(name, data)
        for index in range(60_000):
            archive.writestr(f"d/{index}", b"")
    peak, result = peak_of(buffer.getvalue())
    assert result == xlsx_reader.TOO_MANY_ENTRIES
    assert peak <= 32 * MiB, f"peak {peak / MiB:.0f} MiB"
