"""The zip and XML container guard of an XLSX upload (v2-2 T2; AC11, D12, B15).

`check_container(data)` runs before openpyxl ever sees the file, so the upload's safety never
rests on the library's own hardening (B11). It refuses, as one `IMPORT_FAILED` item at `file.row`
with a fixed message (never a part name or a cell):
- anything that is not a readable zip, or holds an encrypted entry;
- more than `MAX_ENTRIES` entries, an unsafe or duplicate entry name, or one not in normal form
  (`xl/./a.xml`, `xl//a.xml`);
- macros, binary parts and encryption (`xl/vbaProject.bin`, any `.bin` under `xl/`, `.xlsb`,
  `EncryptionInfo`), and any workbook type but `.xlsx` (`.xlsm`, `.xltx`, `.xltm`);
- more than `MAX_INFLATED_BYTES` inflated in total, or one entry inflated beyond `MAX_RATIO` x its
  compressed size. Real bytes are counted while reading; declared sizes are never trusted;
- a part that is not UTF-8 (a UTF-16/32 BOM, an XML declaration naming another encoding, a NUL
  byte, or bytes that do not decode), or that holds `<!DOCTYPE` or `<!ENTITY`. Every entry is scanned, whatever
  its name, except the allow-listed media (`xl/media/*`, `docProps/thumbnail.*`), which must start
  with an image signature;
- the parts openpyxl loads (the workbook, every internal target of the workbook rels, including
  the worksheets and chart sheets (a rel whose Type contains `chartsheet`), the shared strings
  and the styles, found by role through `[Content_Types].xml` and the workbook rels) under a
  name that does not end in `.xml`, and those parts over their caps: shared strings over
  `MAX_SHARED_STRINGS_BYTES` or `MAX_SHARED_STRINGS` `<si>` entries, styles over
  `MAX_STYLES_BYTES`, a worksheet over `MAX_WORKSHEET_BYTES`, and every other scanned part
  (the chart sheets, anything else) over `MAX_PART_BYTES`; the package parts openpyxl parses
  whole (`[Content_Types].xml`, every `.rels`, the workbook, `docProps/*`, the theme) and the
  chart sheets keep that cap whatever role is declared for them;
- the workbook declared in another role, or one part declared in two roles (worksheet, chart
  sheet, shared strings, styles); the workbook or the shared strings named by a `<sheet>`'s
  rel id (every target of a repeated id counts); and a worksheet, shared-strings or styles
  part that any `.rels` but the workbook rels names (openpyxl parses a chart sheet's drawing
  and charts whole);
- a chart sheet whose `.rels` part holds any relationship: openpyxl reads its drawings, charts
  and pictures at load time, one copy per anchor, and the reader drops chart sheets anyway (an
  empty `.rels` part, which openpyxl needs, still passes);
- in a worksheet (any internal target of the workbook rels), counted while streaming with expat
  because openpyxl builds a whole `<row>` before the reader sees it: more than
  `MAX_SHEET_COLUMNS` `<c>` or `MAX_ROW_ELEMENTS` elements in one row, or more than
  `MAX_SHEET_CELLS` `<c>` in the part; in a worksheet or the shared strings, more than
  `MAX_RUNS` `<r>` runs in one `<si>` or `<is>`, or more than `MAX_STRING_ELEMENTS` elements in
  one `<si>`; in either, more than `MAX_TEXT_BYTES` between two tags (one text node, or one
  tag with its attributes); and more than `MAX_LOOSE_ELEMENTS` rows and elements below the root
  outside every row (a worksheet) or elements outside every main-namespace `<si>` (the shared
  strings), which openpyxl never frees until the part is done.
The caps are bomb guards sized for a 10,000 x 64 sheet of distinct text (PLAN D12, B15), not CSV
limits. The guard keeps no file on disk and logs nothing.
"""

from __future__ import annotations

import codecs
import io
import posixpath
import re
import zipfile
import zlib
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Final, Literal, NoReturn
from xml.etree.ElementTree import Element, ParseError
from xml.parsers import expat

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import fromstring

from app.services.imports.csv_file import ImportFileError, file_report

MiB: Final = 1024 * 1024
XLSX_MAGIC: Final = b"PK\x03\x04"
OLE_MAGIC: Final = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

MAX_INFLATED_BYTES: Final = 64 * MiB
MAX_ENTRIES: Final = 1_000
MAX_RATIO: Final = 100
RATIO_SLACK: Final = 1_024
CHUNK: Final = 64 * 1024
MAX_SHARED_STRINGS_BYTES: Final = 24 * MiB
MAX_SHARED_STRINGS: Final = 1_000_000
MAX_STYLES_BYTES: Final = 4 * MiB
MAX_WORKSHEET_BYTES: Final = MAX_INFLATED_BYTES
# every other scanned part: openpyxl parses the package parts whole (content types, rels, the
# workbook, docProps/*, the theme), and real ones are a few KiB (round 1, F1/F5; D-15)
MAX_PART_BYTES: Final = 1 * MiB
# openpyxl builds a whole <row> (every element in it) before the reader sees the row, so the
# guard counts them while streaming (round 1, F0/F3/F6)
MAX_SHEET_COLUMNS: Final = 1_024
MAX_SHEET_CELLS: Final = 2_621_440  # 10,240 x 256: a header and 10,000 full rows, 239 spare
MAX_ROW_ELEMENTS: Final = 65_536  # every element inside one row: 64 per cell at the column cap
# openpyxl builds every rich-text run of a string as objects (round 1, F7)
MAX_RUNS: Final = 1_000  # `<r>` runs in one `<si>` or inline `<is>`
MAX_STRING_ELEMENTS: Final = 16_384  # every element inside one `<si>`
# openpyxl builds each text node and tag as one Python object; a CSV cell holds at most 5,000
# characters (round 1, F4)
MAX_TEXT_BYTES: Final = 256 * 1024
# openpyxl clears only the rows of a worksheet and the main-namespace `<si>` of the shared
# strings; every other element stays in the tree until the part is done (round 2, F10-F13, F15;
# D-20). Real ones are cols, merges, hyperlinks, validations and formats: far fewer. A cleared
# row's empty shell stays too, so every outermost row counts (round 3, F16-F18): 200,000 keeps
# real sheets whose blank formatted rows run past the reader's 20,000-row cap.
MAX_LOOSE_ELEMENTS: Final = 200_000

NOT_XLSX: Final = "the file is not a readable XLSX workbook"
TOO_MANY_ENTRIES: Final = f"the XLSX file has more than {MAX_ENTRIES} parts"
BAD_NAME: Final = "the XLSX file has an unsafe or repeated part name"
MACRO: Final = "XLSX files with macros, binary parts or encryption are not accepted"
WRONG_TYPE: Final = "only .xlsx workbooks are accepted (not .xlsm, .xltx, .xltm or .xlsb)"
TOO_LARGE: Final = "the XLSX file expands to more than 64 MiB"
RATIO: Final = "the XLSX file is compressed beyond the allowed ratio"
ENCODING: Final = "the XLSX file has a part that is not UTF-8"
DTD: Final = "the XLSX file has a part with a DTD or an entity declaration"
MEDIA: Final = "the XLSX file has a media part that is not an image"
PART_NAME: Final = "the XLSX file has a workbook part whose name does not end in .xml"
SST_BYTES: Final = "the XLSX shared strings are larger than 24 MiB"
SST_COUNT: Final = f"the XLSX file has more than {MAX_SHARED_STRINGS:,} shared strings"
STYLES_BYTES: Final = "the XLSX styles are larger than 4 MiB"
SHEET_BYTES: Final = "an XLSX worksheet expands to more than 64 MiB"
PART_BYTES: Final = "an XLSX package part expands to more than 1 MiB"
ROW_CELLS: Final = f"an XLSX row has more than {MAX_SHEET_COLUMNS:,} cells"
SHEET_CELLS: Final = f"the sheet has more than {MAX_SHEET_CELLS:,} cells"
ROW_ELEMENTS: Final = f"an XLSX row has more than {MAX_ROW_ELEMENTS:,} elements"
RUNS: Final = f"an XLSX string has more than {MAX_RUNS:,} formatted runs"
STRING_ELEMENTS: Final = f"an XLSX shared string has more than {MAX_STRING_ELEMENTS:,} elements"
LONG_TEXT: Final = "an XLSX part has a text or a tag longer than 256 KiB"
ROLES: Final = "the XLSX file gives one part more than one role"
CHART_LINKS: Final = "XLSX chart sheets with charts or pictures are not accepted; remove them"
LOOSE_ELEMENTS: Final = (
    f"an XLSX part has more than {MAX_LOOSE_ELEMENTS:,} rows or elements outside its rows or"
    " strings"
)
MESSAGES: Final = frozenset(
    {
        NOT_XLSX,
        TOO_MANY_ENTRIES,
        BAD_NAME,
        MACRO,
        WRONG_TYPE,
        TOO_LARGE,
        RATIO,
        ENCODING,
        DTD,
        MEDIA,
        PART_NAME,
        SST_BYTES,
        SST_COUNT,
        STYLES_BYTES,
        SHEET_BYTES,
        PART_BYTES,
        ROW_CELLS,
        SHEET_CELLS,
        ROW_ELEMENTS,
        RUNS,
        STRING_ELEMENTS,
        LONG_TEXT,
        LOOSE_ELEMENTS,
        ROLES,
        CHART_LINKS,
    }
)

CONTENT_TYPES: Final = "[Content_Types].xml"
_SML: Final = "application/vnd.openxmlformats-officedocument.spreadsheetml"
MAIN_TYPE: Final = f"{_SML}.sheet.main+xml"
WORKSHEET_TYPE: Final = f"{_SML}.worksheet+xml"
CHART_SHEET_TYPE: Final = f"{_SML}.chartsheet+xml"
SST_TYPE: Final = f"{_SML}.sharedStrings+xml"
STYLES_TYPE: Final = f"{_SML}.styles+xml"
STYLES_PART: Final = "xl/styles.xml"  # openpyxl reads this name whatever the content types say
_REL: Final = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
_MAIN_NS: Final = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_NS_END: Final = "}"  # expat joins a namespace and a local name with this
_ROW: Final = f"{_MAIN_NS}{_NS_END}row"  # the only row tag openpyxl reads
_SI: Final = f"{_MAIN_NS}{_NS_END}si"  # a shared string, built whole
_IS: Final = f"{_MAIN_NS}{_NS_END}is"  # an inline string

# Zip errors from reading a damaged or unsupported archive (bad CRC, truncated deflate stream,
# an unknown compression method).
_ZIP_ERRORS: Final = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError)
_XML_ERRORS: Final = (ParseError, DefusedXmlException, ValueError)
_EXPAT_ERRORS: Final = (expat.ExpatError, ValueError)

_DTD_RE: Final = re.compile(rb"<!(?:DOCTYPE|ENTITY)", re.IGNORECASE)
_TAIL: Final = 80  # bytes carried across chunks: longer than any token the scans look for
_ENCODING_RE: Final = re.compile(rb"""encoding\s*=\s*["']([A-Za-z0-9._-]+)["']""")
_FOREIGN_BOMS: Final = (
    codecs.BOM_UTF32_LE,
    codecs.BOM_UTF32_BE,
    codecs.BOM_UTF16_LE,
    codecs.BOM_UTF16_BE,
)
_HEAD: Final = 1_024
_IMAGE_MAGIC: Final = (
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
    b"BM",
    b"II*\x00",
    b"MM\x00*",
    b"\xd7\xcd\xc6\x9a",  # placeable WMF
    b"\x01\x00\x09\x00",  # WMF in memory
    b"\x02\x00\x09\x00",  # WMF on disk
)


def _refuse(message: str) -> NoReturn:
    raise ImportFileError(file_report(message))


def sniff(data: bytes) -> Literal["xlsx", "ole", "other"]:
    """What the upload's first bytes say it is: a zip (an XLSX candidate), an OLE compound file
    (an `.xls`, or an encrypted OOXML), or anything else (CSV)."""
    if data.startswith(XLSX_MAGIC):
        return "xlsx"
    if data.startswith(OLE_MAGIC):
        return "ole"
    return "other"


def _is_media(name: str) -> bool:
    return name.startswith("xl/media/") or name.startswith("docProps/thumbnail.")


def _scanned(name: str) -> bool:
    """Whether an entry gets the UTF-8 and DTD scan: every entry but the allow-listed media."""
    return not _is_media(name)


def _is_image(head: bytes) -> bool:
    if head.startswith(_IMAGE_MAGIC):
        return True
    return head.startswith(b"\x01\x00\x00\x00") and head[40:44] == b" EMF"


def _package_part(name: str, workbook: str) -> bool:
    """A part openpyxl parses whole whatever role the upload declares for it: it keeps
    `MAX_PART_BYTES` (round 2, F14)."""
    return (
        name in (CONTENT_TYPES, workbook)
        or name.endswith(".rels")
        or name.startswith(("docProps/", "xl/theme/"))
    )


def _check_name(info: zipfile.ZipInfo) -> None:
    name = info.orig_filename
    segments = name.split("/")
    if (
        not name
        or name.startswith("/")
        or "\\" in name
        or "\x00" in name
        or ".." in segments
        or re.match(r"^[A-Za-z]:", name)
        # openpyxl never normalises an absolute rel Target, so every part name must already be
        # in normal form for the guard's resolved roles to match it (round 2, F14)
        or posixpath.normpath(name.rstrip("/")) != name.rstrip("/")
    ):
        _refuse(BAD_NAME)


def _blocked(name: str) -> bool:
    lowered = name.lower()
    return (
        lowered == "xl/vbaproject.bin"
        or (lowered.startswith("xl/") and lowered.endswith(".bin"))
        or posixpath.basename(lowered) == "encryptioninfo"
    )


@dataclass(slots=True)
class _Roles:
    """The parts openpyxl loads, by role."""

    workbook: str
    sheets: set[str] = field(default_factory=set)
    # parsed whole at load time (openpyxl `read_chartsheet`), so they keep `MAX_PART_BYTES`
    chart_sheets: set[str] = field(default_factory=set)
    shared_strings: set[str] = field(default_factory=set)
    styles: set[str] = field(default_factory=lambda: {STYLES_PART})
    # every internal target of the workbook rels: openpyxl opens a sheet through whatever rel its
    # `<sheet r:id>` names, whatever that rel's Type, so the name rule covers them all
    linked: set[str] = field(default_factory=set)
    # workbook rel Id -> every target under it (a repeated Id keeps them all)
    by_id: dict[str, set[str]] = field(default_factory=dict)
    # the targets of the workbook's `<sheet r:id>`: the parts openpyxl streams as worksheets
    sheet_targets: set[str] = field(default_factory=set)
    # the shared strings declared in `[Content_Types].xml`: the ones openpyxl reads as such
    read_strings: set[str] = field(default_factory=set)

    def big(self) -> set[str]:
        """The parts that may take a cap above `MAX_PART_BYTES`."""
        return self.sheets | self.sheet_targets | self.shared_strings | self.styles

    def loaded(self) -> Iterable[str]:
        yield self.workbook
        yield from self.sheets
        yield from self.chart_sheets
        yield from self.shared_strings
        yield from self.styles
        yield from self.linked


@dataclass(slots=True)
class _Budget:
    total: int = 0


def _no_dtd(*_: object) -> NoReturn:
    _refuse(DTD)


class _Structure:
    """Element counts of a part openpyxl reads element by element (a worksheet, any target of
    the workbook rels, or the shared strings), taken while streaming with expat: no tree is
    built, comments, CDATA and processing instructions are never mistaken for tags, and every
    namespace prefix resolves exactly.

    Cells (`c`), strings (`si`) and elements count by local name in any namespace (a superset of
    what openpyxl reads). A row is only the outermost main-namespace `<row>`, the one openpyxl
    builds whole; a row nested in a row, or in another namespace, never resets the count. A
    string is likewise the outermost main-namespace `<si>` (shared strings) or `<is>` (a
    worksheet); its `<r>` runs count in any namespace."""

    def __init__(self, *, shared: bool = False) -> None:
        parser = expat.ParserCreate(namespace_separator=_NS_END)
        parser.ordered_attributes = True  # a list per tag is cheaper than a dict; never read
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        # the byte scan refuses a DTD first; these keep expat from ever acting on one
        parser.StartDoctypeDeclHandler = _no_dtd
        parser.EntityDeclHandler = _no_dtd
        parser.ExternalEntityRefHandler = _no_dtd
        self.parser = parser
        self.max_columns = MAX_SHEET_COLUMNS
        self.max_cells = MAX_SHEET_CELLS
        self.max_row_elements = MAX_ROW_ELEMENTS
        self.max_strings = MAX_SHARED_STRINGS
        self.max_runs = MAX_RUNS
        self.max_string_elements = MAX_STRING_ELEMENTS
        self.max_text = MAX_TEXT_BYTES
        self.max_loose = MAX_LOOSE_ELEMENTS
        self.last = 0  # byte offset of the last start or end tag
        self.shared = shared
        self.string_tag = _SI if shared else _IS
        self.strings = 0
        self.string_depth = 0  # depth of the open outermost string, 0 outside one
        self.runs = 0
        self.string_elements = 0
        self.depth = 0
        self.row_depth = 0  # depth of the open outermost row, 0 outside one
        self.row_cells = 0
        self.row_elements = 0
        self.cells = 0
        self.loose = 0  # elements outside every row (worksheet) or string (shared strings)

    def feed(self, chunk: bytes, final: bool = False) -> None:
        try:
            self.parser.Parse(chunk, final)
        except _EXPAT_ERRORS:
            _refuse(NOT_XLSX)

    # The handlers run once per tag (about 10M times for a full 10,000 x 256 sheet), so the
    # text-gap check is inlined in both rather than a method call.

    def _start(self, name: str, _attrs: object) -> None:
        # the bytes since the last tag event (text, comments, CDATA, or the last tag itself):
        # a bound on every text node and tag openpyxl builds, however comments or CDATA split it
        at = self.parser.CurrentByteIndex
        if at - self.last > self.max_text:
            _refuse(LONG_TEXT)
        self.last = at
        self.depth += 1
        local = name[name.rfind(_NS_END) + 1 :]
        if self.row_depth:
            self.row_elements += 1
            if self.row_elements > self.max_row_elements:
                _refuse(ROW_ELEMENTS)
            if local == "c":
                self.row_cells += 1
                if self.row_cells > self.max_columns:
                    _refuse(ROW_CELLS)
        elif name == _ROW:
            self.row_depth = self.depth
            self.row_cells = 0
            self.row_elements = 0
            # openpyxl clears a row but keeps its empty shell attached until the sheet is done,
            # and the reader never sees a row whose `r` repeats (round 3, F16-F18)
            if not self.shared:
                self.loose += 1
                if self.loose > self.max_loose:
                    _refuse(LOOSE_ELEMENTS)
        elif not self.shared and self.depth > 1:  # below the root, outside every row
            self.loose += 1
            if self.loose > self.max_loose:
                _refuse(LOOSE_ELEMENTS)
        if self.string_depth:
            if local == "r":
                self.runs += 1
                if self.runs > self.max_runs:
                    _refuse(RUNS)
            if self.shared:
                self.string_elements += 1
                if self.string_elements > self.max_string_elements:
                    _refuse(STRING_ELEMENTS)
        elif name == self.string_tag:
            self.string_depth = self.depth
            self.runs = 0
            self.string_elements = 0
        elif self.shared and self.depth > 1:  # below the root, outside every main-namespace si
            self.loose += 1
            if self.loose > self.max_loose:
                _refuse(LOOSE_ELEMENTS)
        if self.shared:
            if local == "si":
                self.strings += 1
                if self.strings > self.max_strings:
                    _refuse(SST_COUNT)
        elif local == "c":
            self.cells += 1
            if self.cells > self.max_cells:
                _refuse(SHEET_CELLS)

    def _end(self, _name: str) -> None:
        at = self.parser.CurrentByteIndex
        if at - self.last > self.max_text:
            _refuse(LONG_TEXT)
        self.last = at
        if self.depth == self.row_depth:
            self.row_depth = 0
        if self.depth == self.string_depth:
            self.string_depth = 0
        self.depth -= 1


class _Scanner:
    """One entry's streaming checks: inflated size, ratio, per-role cap, UTF-8, DTD, image
    signature, and the element counts (`_Structure`). The DTD scan carries the last `_TAIL`
    bytes across chunk boundaries; expat carries its own state."""

    def __init__(self, info: zipfile.ZipInfo, roles: _Roles | None, budget: _Budget) -> None:
        self.name = info.filename
        self.budget = budget
        self.ratio_limit = MAX_RATIO * info.compress_size + RATIO_SLACK
        self.media = _is_media(self.name)
        self.text = _scanned(self.name)
        # media count only toward the total; every other part is capped by its role
        self.cap, self.cap_message = MAX_INFLATED_BYTES, TOO_LARGE
        if self.text:
            self.cap, self.cap_message = MAX_PART_BYTES, PART_BYTES
        self.structure: _Structure | None = None
        if (
            roles is not None
            and self.name not in roles.chart_sheets
            and not _package_part(self.name, roles.workbook)
        ):
            if self.name in roles.shared_strings and self.name not in roles.sheet_targets:
                self.cap, self.cap_message = MAX_SHARED_STRINGS_BYTES, SST_BYTES
                if self.text:
                    self.structure = _Structure(shared=True)
            elif self.name in roles.styles:
                self.cap, self.cap_message = MAX_STYLES_BYTES, STYLES_BYTES
            elif self.name in roles.sheets or self.name in roles.sheet_targets:
                self.cap, self.cap_message = MAX_WORKSHEET_BYTES, SHEET_BYTES
        # openpyxl opens any internal target of the workbook rels as a sheet, whatever the rel's
        # Type (D-16), so every one without the shared-strings pass gets the worksheet pass
        if (
            roles is not None
            and self.text
            and self.structure is None
            and (
                self.name in roles.sheets
                or self.name in roles.chart_sheets
                or self.name in roles.linked
            )
        ):
            self.structure = _Structure()
        self.size = 0
        self.head = b""
        self.head_done = False
        self.tail = b""
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")

    def feed(self, chunk: bytes) -> None:
        self.size += len(chunk)
        self.budget.total += len(chunk)
        if self.size > self.ratio_limit:
            _refuse(RATIO)
        if self.budget.total > MAX_INFLATED_BYTES:
            _refuse(TOO_LARGE)
        if self.size > self.cap:
            _refuse(self.cap_message)
        if not self.head_done:
            self.head += chunk[: _HEAD - len(self.head)]
            if len(self.head) >= _HEAD:
                self._check_head()
        if not self.text:
            return
        # NUL is never in XML 1.0; refusing it also refuses UTF-16/32 text that has no BOM
        if b"\x00" in chunk:
            _refuse(ENCODING)
        try:
            self.decoder.decode(chunk)
        except UnicodeDecodeError:
            _refuse(ENCODING)
        window = self.tail + chunk
        if _DTD_RE.search(window):
            _refuse(DTD)
        self.tail = window[-_TAIL:]
        if self.structure is not None:  # after the DTD scan of this chunk
            self.structure.feed(chunk)

    def _check_head(self) -> None:
        self.head_done = True
        head = self.head
        if self.media and not _is_image(head):
            _refuse(MEDIA)
        if not self.text:
            return
        if head.startswith(_FOREIGN_BOMS):
            _refuse(ENCODING)
        body = head.removeprefix(codecs.BOM_UTF8)
        if body.startswith(b"<?xml"):
            end = body.find(b"?>")
            if end == -1:
                _refuse(ENCODING)
            declared = _ENCODING_RE.search(body[:end])
            if declared is not None and declared.group(1).lower() not in (b"utf-8", b"utf8"):
                _refuse(ENCODING)

    def finish(self) -> None:
        if not self.head_done:
            self._check_head()
        if not self.text:
            return
        try:
            self.decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            _refuse(ENCODING)
        if self.structure is not None:
            self.structure.feed(b"", final=True)


def _scan(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    roles: _Roles | None,
    budget: _Budget,
    *,
    keep: bool = False,
) -> bytes:
    """Stream one entry through the checks; return its bytes only when `keep` (small parts)."""
    if info.flag_bits & 0x1:
        _refuse(MACRO)
    scanner = _Scanner(info, roles, budget)
    kept = bytearray()
    try:
        with archive.open(info) as handle:
            while chunk := handle.read(CHUNK):
                scanner.feed(chunk)
                if keep:
                    kept += chunk
    except _ZIP_ERRORS:
        _refuse(NOT_XLSX)
    scanner.finish()
    return bytes(kept)


def _local(tag: object) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


def _parse(data: bytes) -> Element:
    try:
        root: Element = fromstring(
            data, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
    except _XML_ERRORS:
        _refuse(NOT_XLSX)
    return root


def _roles_from_content_types(root: Element) -> _Roles:
    workbooks: list[str] = []
    roles = _Roles(workbook="")
    for element in root.iter():
        kind = element.get("ContentType", "")
        local = _local(element.tag)
        lowered = kind.lower()
        if (
            "macroenabled" in lowered
            or "vbaproject" in lowered
            or ".binary" in lowered
            or (lowered.endswith(".main+xml") and kind != MAIN_TYPE)
        ):
            _refuse(WRONG_TYPE)
        if local == "Default":
            if kind == MAIN_TYPE:
                _refuse(WRONG_TYPE)
            if (
                kind in (WORKSHEET_TYPE, CHART_SHEET_TYPE, SST_TYPE, STYLES_TYPE)
                and element.get("Extension", "").lower() != "xml"
            ):
                _refuse(PART_NAME)
            continue
        if local != "Override":
            continue
        part = element.get("PartName", "").lstrip("/")
        if kind == MAIN_TYPE:
            workbooks.append(part)
        elif kind == WORKSHEET_TYPE:
            roles.sheets.add(part)
        elif kind == CHART_SHEET_TYPE:
            roles.chart_sheets.add(part)
        elif kind == SST_TYPE:
            roles.shared_strings.add(part)
        elif kind == STYLES_TYPE:
            roles.styles.add(part)
    if len(workbooks) != 1:
        _refuse(WRONG_TYPE)
    roles.workbook = workbooks[0]
    roles.read_strings = set(roles.shared_strings)
    return roles


def _rels_path(part: str) -> str:
    folder, name = posixpath.split(part)
    return posixpath.join(folder, "_rels", f"{name}.rels")


def _add_rels(roles: _Roles, root: Element) -> None:
    folder = posixpath.dirname(roles.workbook)
    for element in root.iter():
        if _local(element.tag) != "Relationship" or element.get("TargetMode") == "External":
            continue
        kind = element.get("Type", "")
        target = element.get("Target", "")
        path = target[1:] if target.startswith("/") else posixpath.join(folder, target)
        path = posixpath.normpath(path)
        roles.linked.add(path)
        roles.by_id.setdefault(element.get("Id", ""), set()).add(path)
        # openpyxl reads a sheet whole when `"chartsheet" in rel.Type`, whatever the prefix
        if "chartsheet" in kind:
            roles.chart_sheets.add(path)
            continue
        if not kind.startswith(_REL):
            continue
        role = kind.removeprefix(_REL)
        if role == "worksheet":
            roles.sheets.add(path)
        elif role == "sharedStrings":
            roles.shared_strings.add(path)
        elif role == "styles":
            roles.styles.add(path)


def _add_sheet_targets(roles: _Roles, workbook: Element) -> None:
    """The targets of every `<sheet>`'s relationship id (any namespace: a superset of what
    openpyxl reads)."""
    for element in workbook.iter():
        if _local(element.tag) != "sheet":
            continue
        for key, value in element.attrib.items():
            if _local(key) == "id" and value in roles.by_id:
                roles.sheet_targets |= roles.by_id[value]


def _check_roles(roles: _Roles) -> None:
    """Refuse the workbook declared in another role, any part declared in two roles, and the
    shared strings openpyxl reads named as a sheet (read twice, once keeping every element)."""
    declared = (roles.sheets, roles.chart_sheets, roles.shared_strings, roles.styles)
    seen: set[str] = {roles.workbook}
    for parts in declared:
        if parts & seen:
            _refuse(ROLES)
        seen |= parts
    if roles.workbook in roles.sheet_targets or roles.sheet_targets & roles.read_strings:
        _refuse(ROLES)


def _rel_targets(name: str, data: bytes) -> tuple[set[str], int]:
    """The internal targets of the `.rels` part `name`, resolved against its source part, and
    how many relationships it holds (external ones included). Streamed with expat (no tree): a
    package may hold many `.rels` parts of up to 1 MiB."""
    folder = posixpath.dirname(posixpath.dirname(name))
    targets: set[str] = set()
    count = 0

    def start(tag: str, attrs: dict[str, str]) -> None:
        nonlocal count
        if tag[tag.rfind(_NS_END) + 1 :] != "Relationship":
            return
        count += 1
        if attrs.get("TargetMode") == "External":
            return
        target = attrs.get("Target", "")
        path = target[1:] if target.startswith("/") else posixpath.join(folder, target)
        targets.add(posixpath.normpath(path))

    parser = expat.ParserCreate(namespace_separator=_NS_END)
    parser.StartElementHandler = start
    parser.StartDoctypeDeclHandler = _no_dtd
    parser.EntityDeclHandler = _no_dtd
    parser.ExternalEntityRefHandler = _no_dtd
    try:
        parser.Parse(data, True)
    except _EXPAT_ERRORS:
        _refuse(NOT_XLSX)
    return targets, count


def check_container(data: bytes) -> None:
    """Refuse an unsafe XLSX container (module docstring), or return None."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except _ZIP_ERRORS:
        _refuse(NOT_XLSX)
    with archive:
        infos = archive.infolist()
        if len(infos) > MAX_ENTRIES:
            _refuse(TOO_MANY_ENTRIES)
        seen: set[str] = set()
        for info in infos:
            _check_name(info)
            if info.filename in seen:
                _refuse(BAD_NAME)
            seen.add(info.filename)
        if any(_blocked(info.filename) for info in infos):
            _refuse(MACRO)
        if CONTENT_TYPES not in seen:
            _refuse(NOT_XLSX)
        budget = _Budget()
        by_name = {info.filename: info for info in infos}
        types = _scan(archive, by_name[CONTENT_TYPES], None, budget, keep=True)
        roles = _roles_from_content_types(_parse(types))
        rels_name = _rels_path(roles.workbook)
        if rels_name not in seen:
            _refuse(NOT_XLSX)
        rels = _scan(archive, by_name[rels_name], None, budget, keep=True)
        _add_rels(roles, _parse(rels))
        if roles.workbook not in seen:
            _refuse(NOT_XLSX)
        workbook = _scan(archive, by_name[roles.workbook], None, budget, keep=True)
        _add_sheet_targets(roles, _parse(workbook))
        _check_roles(roles)
        if any(not part.lower().endswith(".xml") for part in roles.loaded()):
            _refuse(PART_NAME)
        # a part openpyxl reaches through any other rels (a chart sheet's drawing, its charts)
        # is parsed whole, so it may not take a bigger cap (round 2, F14)
        reached: set[str] = set()
        # openpyxl loads a chart sheet's drawings, charts and pictures, one copy per anchor
        # (round 3, F19; D-23); the reader drops chart sheets, so none may link anything
        chart_rels = {_rels_path(part) for part in roles.chart_sheets}
        for info in infos:
            name = info.filename
            if name in (CONTENT_TYPES, rels_name, roles.workbook):
                continue
            if name.endswith(".rels"):
                targets, count = _rel_targets(name, _scan(archive, info, roles, budget, keep=True))
                if count and name in chart_rels:
                    _refuse(CHART_LINKS)
                reached |= targets
            else:
                _scan(archive, info, roles, budget)
        if reached & roles.big():
            _refuse(ROLES)
