"""v2-2 round 1 fixes (B15): the guard's streaming counts of what openpyxl builds whole.

openpyxl's read-only reader builds a whole `<row>` (and a whole `<si>`) before the reader's own
caps see it, and parses some package parts whole. These tests check the guard counts and bounds
them before openpyxl runs. Each refusal is asserted on the guard's own message.
"""

from __future__ import annotations

import io
import os
import tracemalloc
from collections.abc import Callable

import pytest
from app.services.imports import xlsx_guard
from app.services.imports.csv_file import ImportFileError
from app.services.imports.xlsx_file import xlsx_to_csv
from app.services.imports.xlsx_guard import check_container
from tests.support.xlsx_books import (
    CHART_SHEET_TYPE,
    MAIN_NS,
    REL_TYPE,
    SHEET_TYPE,
    SST_TYPE,
    STYLES_TYPE,
    XML_DECL,
    Book,
    Sheet,
    relationships,
    rows_xml,
    zip_parts,
)

MiB = 1024 * 1024
PEAK = 200 * MiB  # B15


def guard_message(data: bytes) -> str | None:
    """The guard's refusal message, or None when it passes the file."""
    try:
        check_container(data)
    except ImportFileError as error:
        message = error.report.errors[0].message
        assert message in xlsx_guard.MESSAGES
        return message
    return None


def sheet(data: str) -> bytes:
    return Book(sheets=[Sheet("S", data)]).build()


def row(cells: str) -> bytes:
    return sheet(f'<sheetData><row r="1">{cells}</row></sheetData>')


def noisy(unit: str, count: int, every: int = 40) -> str:
    """`count` copies of `unit` with a random comment every `every`: stays under 100:1."""
    whole, rest = divmod(count, every)
    noise = "".join(unit * every + f"<!--{os.urandom(8).hex()}-->" for _ in range(whole))
    return noise + unit * rest


def peak_of(data: bytes) -> tuple[int, str]:
    tracemalloc.start()
    try:
        try:
            xlsx_to_csv(data)
            outcome = "accepted"
        except ImportFileError as error:
            outcome = error.report.errors[0].message
        return tracemalloc.get_traced_memory()[1], outcome
    finally:
        tracemalloc.stop()


# ---- F0, F3, F6: cells per row and per sheet, counted before openpyxl builds a row ----

CAP = xlsx_guard.MAX_SHEET_COLUMNS


@pytest.mark.parametrize(
    "cell", ["<c/>", '<c r="A1"/>', '<c r="A1" t="inlineStr"><is><t>a</t></is></c>']
)
def test_cells_per_row_at_cap_pass_and_one_over_refused(cell: str) -> None:
    assert guard_message(row(noisy(cell, CAP))) is None
    assert guard_message(row(noisy(cell, CAP + 1))) == xlsx_guard.ROW_CELLS


def test_prefixed_namespace_row_is_counted() -> None:
    def prefixed(count: int) -> bytes:
        body = f'<x:sheetData xmlns:x="{MAIN_NS}"><x:row>{"<x:c/>" * count}</x:row></x:sheetData>'
        return sheet(body)

    assert guard_message(prefixed(CAP)) is None
    assert guard_message(prefixed(CAP + 1)) == xlsx_guard.ROW_CELLS


@pytest.mark.parametrize(
    "splitter",
    [
        "<!--</row><row>-->",  # a row tag inside a comment
        "<![CDATA[</row><row>]]>",  # inside CDATA
        "<row/>",  # a row nested in the row
        '<f:row xmlns:f="urn:other"/>',  # a row in another namespace
        "<?row x?>",  # a processing instruction
    ],
)
def test_row_count_is_not_reset_by_a_fake_row(splitter: str) -> None:
    half = "<c/>" * (CAP // 2 + 1)
    assert guard_message(row(half + splitter + half)) == xlsx_guard.ROW_CELLS


def test_cells_outside_rows_do_not_count_as_a_row() -> None:
    # rows separated properly each get their own count
    body = "".join(f"<row>{'<c/>' * CAP}</row>" for _ in range(3))
    assert guard_message(sheet(f"<sheetData>{body}</sheetData>")) is None


def test_sheet_cell_cap_at_cap_and_one_over(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "MAX_SHEET_CELLS", 10)
    assert (
        guard_message(
            sheet(f"<sheetData><row>{'<c/>' * 5}</row><row>{'<c/>' * 5}</row></sheetData>")
        )
        is None
    )
    assert (
        guard_message(
            sheet(f"<sheetData><row>{'<c/>' * 5}</row><row>{'<c/>' * 6}</row></sheetData>")
        )
        == xlsx_guard.SHEET_CELLS
    )


def test_row_cell_cap_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "MAX_SHEET_COLUMNS", 10**9)
    assert guard_message(row('<c r="A1"/>' * (CAP + 1))) is None


def test_elements_per_row_at_cap_pass_and_one_over_refused() -> None:
    cap = xlsx_guard.MAX_ROW_ELEMENTS
    assert guard_message(row(noisy("<x/>", cap))) is None
    assert guard_message(row(noisy("<x/>", cap + 1))) == xlsx_guard.ROW_ELEMENTS


@pytest.mark.parametrize(
    "rel_type",
    [
        "http://example.com/not-a-worksheet",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings",
    ],
    ids=["unknown", "styles", "sharedStrings"],
)
def test_sheet_linked_through_another_rel_type_is_counted(rel_type: str) -> None:
    # openpyxl opens `<sheet r:id>`'s target whatever the rel's Type says (D-16)
    def linked(count: int) -> bytes:
        parts = Book(
            sheets=[Sheet("S", noisy_row(count))],
            styles=False,
        ).parts()
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
            b'<Override PartName="/xl/worksheets/sheet1.xml"', b'<Override PartName="/xl/w.xml"'
        )
        parts["xl/_rels/workbook.xml.rels"] = relationships([(rel_type, "worksheets/sheet1.xml")])
        return zip_parts(parts)

    assert guard_message(linked(CAP)) is None
    assert xlsx_to_csv(linked(CAP)).sheet == "S"  # openpyxl really reads the part as a sheet
    assert guard_message(linked(CAP + 1)) == xlsx_guard.ROW_CELLS


def noisy_row(count: int) -> str:
    return f'<sheetData><row r="1">{noisy("<c/>", count)}</row></sheetData>'


def test_one_row_of_duplicate_cells_stays_under_the_memory_bound() -> None:
    # moved from repro test_r1: 1.2M `<c r="A1"/>` in one row was accepted at a 646 MiB peak
    peak, outcome = peak_of(row(noisy('<c r="A1"/>', 1_200_000)))
    assert outcome == xlsx_guard.ROW_CELLS
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


# ---- F2: the shared-strings count sees every namespace prefix ----


def _sst(prefix: str, count: int) -> bytes:
    p = prefix
    sst = (
        XML_DECL
        + f'<{p}:sst xmlns:{p}="{MAIN_NS}">'
        + f"<{p}:si><{p}:t>v</{p}:t></{p}:si>" * count
        + f"</{p}:sst>"
    ).encode()
    parts = Book(
        sheets=[Sheet("S", '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData>')],
        shared=["<si><t>a</t></si>"],
    ).parts()
    parts["xl/sharedStrings.xml"] = sst
    return zip_parts(parts)


@pytest.mark.parametrize("prefix", ["é", "p" * 70, "x"])
def test_shared_string_count_cap_sees_any_prefix(
    monkeypatch: pytest.MonkeyPatch, prefix: str
) -> None:
    # moved from repro test_r3: `é:si` and a 70-character prefix were not counted
    monkeypatch.setattr(xlsx_guard, "MAX_SHARED_STRINGS", 3)
    assert guard_message(_sst(prefix, 3)) is None
    assert guard_message(_sst(prefix, 4)) == xlsx_guard.SST_COUNT


# ---- F7: rich-text runs per string, elements per shared string ----

RUNS = xlsx_guard.MAX_RUNS
RUN = "<r><t>a</t></r>"


def _shared(body: str) -> bytes:
    return Book(
        sheets=[Sheet("S", '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData>')],
        shared=[f"<si>{body}</si>"],
    ).build()


def _inline(body: str) -> bytes:
    return row(f'<c r="A1" t="inlineStr"><is>{body}</is></c>')


@pytest.mark.parametrize("build", [_shared, _inline], ids=["shared", "inline"])
def test_runs_per_string_at_cap_pass_and_one_over_refused(build: Callable[[str], bytes]) -> None:
    assert guard_message(build(noisy(RUN, RUNS))) is None
    assert guard_message(build(noisy(RUN, RUNS + 1))) == xlsx_guard.RUNS


@pytest.mark.parametrize("splitter", ["<!--</si><si>-->", "<si/>", '<f:si xmlns:f="urn:x"/>'])
def test_run_count_is_not_reset_by_a_fake_string(splitter: str) -> None:
    half = RUN * (RUNS // 2 + 1)
    assert guard_message(_shared(half + splitter + half)) == xlsx_guard.RUNS


def test_runs_in_separate_strings_count_separately() -> None:
    data = Book(
        sheets=[Sheet("S", '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData>')],
        shared=[f"<si>{noisy(RUN, RUNS)}</si>"] * 3,
    ).build()
    assert guard_message(data) is None


def test_elements_per_shared_string_at_cap_pass_and_one_over_refused() -> None:
    cap = xlsx_guard.MAX_STRING_ELEMENTS
    assert guard_message(_shared(noisy("<x/>", cap))) is None
    assert guard_message(_shared(noisy("<x/>", cap + 1))) == xlsx_guard.STRING_ELEMENTS


def test_run_cap_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "MAX_RUNS", 10**9)
    assert guard_message(_shared(noisy(RUN, RUNS + 1))) is None


def test_one_shared_string_of_many_runs_stays_under_the_memory_bound() -> None:
    # security-review probe: 1.5M runs in one <si> were accepted at a 681 MiB peak RSS
    peak, outcome = peak_of(_shared(noisy(RUN, 300_000)))
    assert outcome == xlsx_guard.RUNS
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


# ---- F4: one text node or tag is bounded before openpyxl builds it ----

TEXT = xlsx_guard.MAX_TEXT_BYTES


def _text(size: int) -> str:
    return os.urandom(size // 2 + 1).hex()[:size]


def _inline_text(body: str) -> bytes:
    return row(f'<c r="A1" t="inlineStr"><is><t>{body}</t></is></c>')


def _shared_text(body: str) -> bytes:
    return _shared(f"<t>{body}</t>")


@pytest.mark.parametrize("build", [_inline_text, _shared_text], ids=["inline", "shared"])
def test_text_node_at_cap_passes_and_one_over_refused(build: Callable[[str], bytes]) -> None:
    # the gap runs from the `<t>` tag (3 bytes) to `</t>`
    assert guard_message(build(_text(TEXT - 3))) is None
    assert guard_message(build(_text(TEXT - 2))) == xlsx_guard.LONG_TEXT


@pytest.mark.parametrize(
    "split",
    [
        lambda a, b: f"{a}<!---->{b}",  # a comment splits the text; openpyxl joins it back
        lambda a, b: f"{a}<![CDATA[<<<]]>{b}",  # CDATA may hold `<`
    ],
    ids=["comment", "cdata"],
)
def test_split_text_is_still_one_text_node(split: Callable[[str, str], str]) -> None:
    half = _text(TEXT // 2 + 1)
    assert guard_message(_inline_text(split(half, half))) == xlsx_guard.LONG_TEXT


def test_long_attribute_is_refused() -> None:
    assert guard_message(row(f'<c r="A1" x="{_text(TEXT)}"/><c/>')) == xlsx_guard.LONG_TEXT


def test_text_cap_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "MAX_TEXT_BYTES", 10**9)
    assert guard_message(_inline_text(_text(TEXT))) is None


def test_one_huge_cell_stays_under_the_memory_bound() -> None:
    # code-review probe: a 40 MB inline-string cell peaked at 350 MiB RSS before the CSV cap
    peak, outcome = peak_of(_inline_text(_text(40_000_000)))
    assert outcome == xlsx_guard.LONG_TEXT
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


# ---- F1, F5: every part openpyxl may parse whole is capped at 1 MiB (D-15) ----

PART = xlsx_guard.MAX_PART_BYTES
SMALL_PARTS = [
    "[Content_Types].xml",
    "_rels/.rels",
    "xl/_rels/workbook.xml.rels",
    "xl/workbook.xml",
    "docProps/core.xml",
    "docProps/app.xml",
    "docProps/custom.xml",
    "xl/theme/theme1.xml",
]


def _padded(name: str, size: int) -> bytes:
    """A workbook whose part `name` is exactly `size` bytes, padded with a random comment after
    its root's start tag (so it stays well-formed and under 100:1)."""
    parts = Book().parts()
    base = parts.get(name, (XML_DECL + "<x></x>").encode())
    cut = base.index(b">", base.index(b"?>") + 2) + 1
    pad = size - len(base) - len(b"<!---->")
    comment = b"<!--" + os.urandom(pad // 2 + 1).hex()[:pad].encode() + b"-->"
    parts[name] = base[:cut] + comment + base[cut:]
    assert len(parts[name]) == size
    return zip_parts(parts)


@pytest.mark.parametrize("name", SMALL_PARTS)
def test_package_part_at_cap_passes_and_one_over_refused(name: str) -> None:
    assert guard_message(_padded(name, PART)) is None
    assert guard_message(_padded(name, PART + 1)) == xlsx_guard.PART_BYTES


def test_part_cap_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "MAX_PART_BYTES", 64 * MiB)
    assert guard_message(_padded("docProps/core.xml", PART + 1)) is None


@pytest.mark.parametrize("name", ["docProps/core.xml", "xl/workbook.xml"])
def test_padded_package_part_stays_under_the_memory_bound(name: str) -> None:
    # moved from repro test_r2: 3M small elements in core.xml peaked at 245 MiB, accepted
    parts = Book().parts()
    head = parts.get(name, (XML_DECL + "<x></x>").encode())
    cut = head.index(b">", head.index(b"?>") + 2) + 1
    parts[name] = head[:cut] + noisy("<x/>", 3_000_000).encode() + head[cut:]
    peak, outcome = peak_of(zip_parts(parts))
    assert outcome == xlsx_guard.PART_BYTES
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


# ---- round 2 F10-F13, F15 (D-20): elements outside a row or a string are counted ----
# openpyxl clears only the rows of a worksheet and the main-namespace `<si>` of the shared
# strings; every other element stays in its tree until the part is done.

LOOSE = xlsx_guard.MAX_LOOSE_ELEMENTS


def _loose_sheet(unit: str, count: int) -> bytes:
    # `<sheetViews>` is one loose element itself
    return sheet(f"<sheetViews>{noisy(unit, count - 1)}</sheetViews>")


def _loose_sst(body: str) -> bytes:
    parts = Book(
        sheets=[Sheet("S", '<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c></row></sheetData>')],
        shared=["<t>a</t>"],
    ).parts()
    parts["xl/sharedStrings.xml"] = (XML_DECL + f'<sst xmlns="{MAIN_NS}">{body}</sst>').encode()
    return zip_parts(parts)


@pytest.mark.parametrize("unit", ["<x/>", "<c/>"], ids=["element", "cell"])
def test_loose_worksheet_elements_at_cap_pass_and_one_over_refused(unit: str) -> None:
    # D-20(a) any element, D-20(b) a `<c>` outside every row
    assert guard_message(_loose_sheet(unit, LOOSE)) is None
    assert guard_message(_loose_sheet(unit, LOOSE + 1)) == xlsx_guard.LOOSE_ELEMENTS


def test_row_children_are_not_loose() -> None:
    # each row shell counts once (round 3, F16-F18), `<sheetData>` once; the cells and values
    # inside a row never do
    rows = noisy('<row><c r="A1"><v>1</v></c></row>', LOOSE - 1)
    assert guard_message(sheet(f"<sheetData>{rows}</sheetData>")) is None


# ---- round 3 F16-F18: openpyxl keeps every cleared `<row>` shell attached to `<sheetData>` ----
# and the read-only reader skips a row whose `r` is not above the last one, so the reader's own
# row cap never sees them: every outermost row counts toward the loose budget.

_REPEAT_ROW = '<row r="1"/>'


def _rows(count: int, extra: str = "") -> bytes:
    return sheet(f"<sheetData>{noisy(_REPEAT_ROW, count)}</sheetData>{extra}")


def test_empty_rows_at_cap_pass_and_one_over_refused() -> None:
    # `<sheetData>` is one loose element itself
    assert guard_message(_rows(LOOSE - 1)) is None
    assert guard_message(_rows(LOOSE)) == xlsx_guard.LOOSE_ELEMENTS


def test_rows_and_loose_elements_share_one_budget() -> None:
    assert guard_message(_rows(LOOSE - 2, "<x/>")) is None
    assert guard_message(_rows(LOOSE - 1, "<x/>")) == xlsx_guard.LOOSE_ELEMENTS


def test_real_sheet_past_the_reader_row_cap_passes_the_guard() -> None:
    # blank formatted rows past 20,000 stay the reader's call, not the guard's
    rows = "".join(f'<row r="{n}"><c r="A{n}"><v>1</v></c></row>' for n in range(1, 25_001))
    assert guard_message(sheet(f"<sheetData>{rows}</sheetData>")) is None


def test_row_count_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "MAX_LOOSE_ELEMENTS", 10**9)
    assert guard_message(_rows(LOOSE + 1)) is None


def test_repeated_row_numbers_stay_under_the_memory_bound() -> None:
    # moved from repro test_r10: 3M `<row r="1"/>` (1.02 MiB upload) was accepted at 239 MiB
    header = '<row r="1"><c t="inlineStr"><is><t>sku</t></is></c></row>'
    body = f"<sheetData>{header}{noisy(_REPEAT_ROW, 3_000_000)}</sheetData>"
    peak, outcome = peak_of(sheet(body))
    assert outcome == xlsx_guard.LOOSE_ELEMENTS
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


@pytest.mark.parametrize(
    ("head", "unit", "per_unit"),
    [
        ("<si><t>a</t></si>", "<x/>", 1),
        ("", "<x/>", 1),  # no `<si>` at all
        ("<si><t>a</t></si>", '<f:si xmlns:f="urn:x"><f:t/></f:si>', 2),  # a foreign si
    ],
    ids=["after-si", "no-si", "foreign-si"],
)
def test_loose_shared_string_elements_at_cap_pass_and_one_over_refused(
    head: str, unit: str, per_unit: int
) -> None:
    count = LOOSE // per_unit
    assert guard_message(_loose_sst(head + noisy(unit, count))) is None
    over = head + noisy(unit, count) + "<x/>" * (LOOSE - count * per_unit + 1)
    assert guard_message(_loose_sst(over)) == xlsx_guard.LOOSE_ELEMENTS


def test_shared_strings_are_not_loose() -> None:
    assert guard_message(_loose_sst(noisy("<si><t>a</t></si>", LOOSE + 1))) is None


def test_loose_element_cap_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "MAX_LOOSE_ELEMENTS", 10**9)
    assert guard_message(_loose_sheet("<x/>", LOOSE + 1)) is None
    assert guard_message(_loose_sst(noisy("<x/>", LOOSE + 1))) is None


def test_loose_shared_string_elements_stay_under_the_memory_bound() -> None:
    # moved from repro test_r7: 5M loose `<x/>` (1.34 MiB upload) was accepted at a 382 MiB peak
    peak, outcome = peak_of(_loose_sst("<si><t>a</t></si>" + noisy("<x/>", 5_000_000)))
    assert outcome == xlsx_guard.LOOSE_ELEMENTS
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


def test_loose_worksheet_elements_stay_under_the_memory_bound() -> None:
    # moved from repro test_r8 (D-20): 3M `<x/>` in `<sheetViews>` was accepted at a 230 MiB peak
    peak, outcome = peak_of(_loose_sheet("<x/>", 3_000_000))
    assert outcome == xlsx_guard.LOOSE_ELEMENTS
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


# ---- round 2 F9: a chart sheet is parsed whole at load time, so it gets the 1 MiB cap ----

CHART = "xl/chartsheets/sheet2.xml"


def _chart_book(size: int, rel_type: str | None = None, *, override: bool = True) -> bytes:
    """A workbook whose chart sheet is exactly `size` bytes, padded with random comments split
    by tags (each gap under the text cap, so the chart sheet's streaming pass admits them)."""
    parts = Book(sheets=[Sheet("S", rows_xml([["a"]])), Sheet("C", chart=True)]).parts()
    head = (XML_DECL + f'<chartsheet xmlns="{MAIN_NS}"><sheetPr/>').encode()
    tail = b"</chartsheet>"
    pad = size - len(head) - len(tail)
    comments = b""
    while pad:  # `<x/><!--...-->` pieces of up to 64 KiB: a tag between comments
        body = min(pad - 11, 64 * 1024)
        if pad - 11 - body < 12:  # leave nothing too small for a last piece
            body = pad - 11
        comments += b"<x/><!--" + os.urandom(body // 2 + 1).hex()[:body].encode() + b"-->"
        pad -= body + 11
    parts[CHART] = head + comments + tail
    assert len(parts[CHART]) == size
    if rel_type is not None:
        parts["xl/_rels/workbook.xml.rels"] = parts["xl/_rels/workbook.xml.rels"].replace(
            f"{REL_TYPE}/chartsheet".encode(), rel_type.encode()
        )
    if not override:
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
            f'<Override PartName="/{CHART}"'.encode(), b'<Override PartName="/xl/unused.xml"'
        )
    return zip_parts(parts)


def test_chart_sheet_at_part_cap_passes_and_one_over_refused() -> None:
    assert guard_message(_chart_book(PART)) is None
    assert guard_message(_chart_book(PART + 1)) == xlsx_guard.PART_BYTES


@pytest.mark.parametrize("override", [True, False], ids=["override", "rel-only"])
def test_chart_sheet_found_by_any_rel_type_naming_chartsheet(override: bool) -> None:
    # openpyxl reads a sheet whole when `"chartsheet" in rel.Type`, whatever the prefix
    book = _chart_book(PART + 1, "http://example.com/x/chartsheet", override=override)
    assert guard_message(book) == xlsx_guard.PART_BYTES


def test_chart_sheet_cap_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "MAX_PART_BYTES", 64 * MiB)
    assert guard_message(_chart_book(PART + 1)) is None


def test_padded_chart_sheet_stays_under_the_memory_bound() -> None:
    # moved from repro test_r6: 5M `<x/>` in a chart sheet (1.34 MiB upload), 406 MiB peak
    parts = Book(sheets=[Sheet("S", rows_xml([["a"]])), Sheet("C", chart=True)]).parts()
    parts[CHART] = (
        XML_DECL + f'<chartsheet xmlns="{MAIN_NS}"><sheetPr/>'
        f"{noisy('<x/>', 5_000_000)}</chartsheet>"
    ).encode()
    peak, outcome = peak_of(zip_parts(parts))
    # the loose-element count (F10-F13) now trips before the 1 MiB chart cap
    assert outcome in (xlsx_guard.LOOSE_ELEMENTS, xlsx_guard.PART_BYTES)
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


# ---- round 2 F14: a declared role never lifts a package part past the 1 MiB cap ----


def _relabelled(name: str, kind: str, size: int) -> bytes:
    """A workbook whose part `name` is `size` bytes of small attributed elements (fewer than the
    loose cap) and is declared again as `kind` in `[Content_Types].xml`."""
    parts = Book().parts()
    base = parts.get(name, (XML_DECL + "<x></x>").encode())
    cut = base.index(b">", base.index(b"?>") + 2) + 1
    pad = size - len(base)
    unit = f'<y a="{os.urandom(32).hex()}"/>'.encode()
    whole, rest = divmod(pad, len(unit))
    filler = b"".join(f'<y a="{os.urandom(32).hex()}"/>'.encode() for _ in range(whole))
    filler += b"<!--" + b"z" * (rest - 7) + b"-->" if rest >= 7 else b" " * rest
    parts[name] = base[:cut] + filler + base[cut:]
    assert len(parts[name]) == size
    override = f'<Override PartName="/{name}" ContentType="{kind}"/></Types>'.encode()
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(b"</Types>", override)
    return zip_parts(parts)


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("docProps/core.xml", SST_TYPE),
        ("docProps/app.xml", SHEET_TYPE),
        ("docProps/custom.xml", SHEET_TYPE),
        ("xl/theme/theme1.xml", STYLES_TYPE),
    ],
)
def test_relabelled_package_part_keeps_the_part_cap(name: str, kind: str) -> None:
    assert guard_message(_relabelled(name, kind, PART)) is None
    assert guard_message(_relabelled(name, kind, PART + 1)) == xlsx_guard.PART_BYTES


@pytest.mark.parametrize("kind", [SHEET_TYPE, SST_TYPE, STYLES_TYPE, CHART_SHEET_TYPE])
def test_workbook_declared_in_another_role_is_refused(kind: str) -> None:
    assert guard_message(_relabelled("xl/workbook.xml", kind, 4096)) == xlsx_guard.ROLES


@pytest.mark.parametrize("kind", [SST_TYPE, STYLES_TYPE, CHART_SHEET_TYPE])
def test_part_with_two_roles_is_refused(kind: str) -> None:
    assert guard_message(_relabelled("xl/worksheets/sheet1.xml", kind, 4096)) == xlsx_guard.ROLES


def test_rel_typed_chart_sheet_declared_a_worksheet_is_refused() -> None:
    parts = Book().parts()
    parts["xl/_rels/workbook.xml.rels"] = parts["xl/_rels/workbook.xml.rels"].replace(
        f"{REL_TYPE}/worksheet".encode(), b"http://example.com/chartsheet"
    )
    assert guard_message(zip_parts(parts)) == xlsx_guard.ROLES


def test_role_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard, "_package_part", lambda name, workbook: False)
    assert guard_message(_relabelled("docProps/core.xml", SST_TYPE, PART + 1)) is None


@pytest.mark.parametrize(
    ("name", "kind", "size"),
    [("docProps/core.xml", SST_TYPE, 20 * MiB), ("xl/workbook.xml", SHEET_TYPE, 40 * MiB)],
)
def test_relabelled_package_part_stays_under_the_memory_bound(
    name: str, kind: str, size: int
) -> None:
    # security-review probes: core.xml as shared strings peaked at 283 MiB, the workbook as a
    # worksheet at 555 MiB, both accepted
    parts = Book().parts()
    base = parts.get(name, (XML_DECL + "<x></x>").encode())
    cut = base.index(b">", base.index(b"?>") + 2) + 1
    parts[name] = base[:cut] + noisy("<xAbc/>", size // 7).encode() + base[cut:]
    override = f'<Override PartName="/{name}" ContentType="{kind}"/></Types>'.encode()
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(b"</Types>", override)
    peak, outcome = peak_of(zip_parts(parts))
    assert outcome in (xlsx_guard.PART_BYTES, xlsx_guard.ROLES)
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


def _sst_as_sheet(
    rel_type: str = "http://example.com/x", target: str = "sharedStrings.xml"
) -> bytes:
    """A workbook whose second `<sheet r:id>` names a rel to `target` (round 2 residual (b))."""
    parts = Book(sheets=[Sheet("S", rows_xml([["a"]]))], shared=["<t>a</t>"]).parts()
    parts["xl/workbook.xml"] = parts["xl/workbook.xml"].replace(
        b"<sheets>", b'<sheets><sheet name="X" sheetId="9" r:id="rId9"/>'
    )
    rel = f'<Relationship Id="rId9" Type="{rel_type}" Target="{target}"/></Relationships>'
    parts["xl/_rels/workbook.xml.rels"] = parts["xl/_rels/workbook.xml.rels"].replace(
        b"</Relationships>", rel.encode()
    )
    return zip_parts(parts)


def test_shared_strings_named_as_a_sheet_are_refused() -> None:
    # openpyxl would read the part as the shared strings and again as a worksheet, which keeps
    # every `<si>` element: 2M elements (0.5 MiB upload) peaked at 154 MiB, accepted
    assert guard_message(_sst_as_sheet()) == xlsx_guard.ROLES
    assert guard_message(_sst_as_sheet(target="worksheets/sheet1.xml")) is None


_XDR = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_DML = "http://schemas.openxmlformats.org/drawingml/2006/main"
_CHART_RELS = "xl/chartsheets/_rels/sheet2.xml.rels"
_SHEET_RELS = "xl/worksheets/_rels/sheet1.xml.rels"


def _with_drawing(kind: str | None, rels: str = _SHEET_RELS) -> bytes:
    """A workbook with a chart sheet whose `rels` part names a drawing, declared as `kind`
    (round 2 residual (c)); the drawing is reached from the worksheet's rels by default."""
    parts = Book(sheets=[Sheet("S", rows_xml([["a"]])), Sheet("C", chart=True)]).parts()
    parts[rels] = relationships([(f"{REL_TYPE}/drawing", "../drawings/drawing1.xml")])
    parts["xl/drawings/drawing1.xml"] = (XML_DECL + f'<xdr:wsDr xmlns:xdr="{_XDR}"/>').encode()
    if kind is not None:
        override = f'<Override PartName="/xl/drawings/drawing1.xml" ContentType="{kind}"/>'
        parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(
            b"</Types>", override.encode() + b"</Types>"
        )
    return zip_parts(parts)


@pytest.mark.parametrize("kind", [SHEET_TYPE, SST_TYPE, STYLES_TYPE])
def test_part_parsed_whole_through_other_rels_cannot_take_a_big_cap(kind: str) -> None:
    # a drawing declared a worksheet and filled with rows, 2M cells (0.5 MiB upload) peaked at
    # 166 MiB, accepted
    assert guard_message(_with_drawing(None)) is None
    assert guard_message(_with_drawing(kind)) == xlsx_guard.ROLES


def test_reached_part_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(xlsx_guard._Roles, "big", lambda self: set())
    assert guard_message(_with_drawing(SHEET_TYPE)) is None


# ---- round 3 F19 (D-23): openpyxl reads a chart sheet's drawings, charts and pictures at load ----
# time, one copy per anchor; the reader drops chart sheets, so one with any relationship is
# refused. An empty rels part (openpyxl 3.1.5 needs one) still passes.


def test_chart_sheet_with_empty_rels_passes() -> None:
    book = Book(sheets=[Sheet("S", rows_xml([["a"]])), Sheet("C", chart=True)]).build()
    assert guard_message(book) is None


@pytest.mark.parametrize(
    ("kind", "target", "mode"),
    [
        (f"{REL_TYPE}/drawing", "../drawings/drawing1.xml", ""),
        ("http://example.com/x", "../media/image1.png", ""),
        (f"{REL_TYPE}/drawing", "https://example.com/d.xml", ' TargetMode="External"'),
    ],
    ids=["drawing", "any-type", "external"],
)
def test_chart_sheet_with_any_relationship_is_refused(kind: str, target: str, mode: str) -> None:
    book = _with_drawing(None, rels=_CHART_RELS)
    parts = Book(sheets=[Sheet("S", rows_xml([["a"]])), Sheet("C", chart=True)]).parts()
    parts[_CHART_RELS] = (
        XML_DECL + f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/'
        f'relationships"><Relationship Id="rId1" Type="{kind}" Target="{target}"{mode}/>'
        "</Relationships>"
    ).encode()
    assert guard_message(book) == xlsx_guard.CHART_LINKS
    assert guard_message(zip_parts(parts)) == xlsx_guard.CHART_LINKS


def test_chart_sheet_relationship_guard_must_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    targets = xlsx_guard._rel_targets
    monkeypatch.setattr(xlsx_guard, "_rel_targets", lambda name, data: (targets(name, data)[0], 0))
    assert guard_message(_with_drawing(None, rels=_CHART_RELS)) is None


def _png(extra: int) -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (1, 1)).save(out, format="PNG")
    return out.getvalue() + os.urandom(extra)


def test_repeated_chart_sheet_pictures_stay_under_the_memory_bound() -> None:
    # security-review probe: 300 `<xdr:pic>` anchors embedding one 1 MiB image (1.01 MiB upload)
    # were accepted at a 306 MiB peak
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
    book = Book(sheets=[Sheet("S", rows_xml([["a"]])), Sheet("C", chart=True)]).parts()
    book[_CHART_RELS] = relationships([(f"{REL_TYPE}/drawing", "../drawings/drawing1.xml")])
    book["xl/drawings/drawing1.xml"] = drawing
    book["xl/drawings/_rels/drawing1.xml.rels"] = relationships(
        [(f"{REL_TYPE}/image", "../media/image1.png")]
    )
    book["xl/media/image1.png"] = _png(MiB)
    parts = zip_parts(book)
    peak, outcome = peak_of(parts)
    assert outcome == xlsx_guard.CHART_LINKS
    assert peak <= PEAK, f"peak {peak / MiB:.0f} MiB"


def test_repeated_rel_id_counts_every_target_as_a_sheet() -> None:
    # two rels share the id a `<sheet>` names: whichever target a reader keeps, neither may be
    # the shared strings
    parts = Book(sheets=[Sheet("S", rows_xml([["a"]]))], shared=["<t>a</t>"]).parts()
    rels = parts["xl/_rels/workbook.xml.rels"].decode()
    first = rels.index("<Relationship ")
    duplicate = '<Relationship Id="rId1" Type="http://example.com/x" Target="sharedStrings.xml"/>'
    parts["xl/_rels/workbook.xml.rels"] = (rels[:first] + duplicate + rels[first:]).encode()
    assert guard_message(zip_parts(parts)) == xlsx_guard.ROLES


@pytest.mark.parametrize("name", ["xl/./sharedStrings.xml", "xl//sharedStrings.xml", "./x.xml"])
def test_non_canonical_part_name_is_refused(name: str) -> None:
    # openpyxl strips the `/` of an absolute Target but never normalises it, so a part whose
    # name is not its own normal form could dodge the guard's resolved roles
    parts = Book().parts()
    parts[name] = (XML_DECL + "<x/>").encode()
    assert guard_message(zip_parts(parts)) == xlsx_guard.BAD_NAME


def test_directory_entries_are_still_accepted() -> None:
    parts = Book().parts()
    parts["xl/"] = b""
    assert guard_message(zip_parts(parts)) is None
