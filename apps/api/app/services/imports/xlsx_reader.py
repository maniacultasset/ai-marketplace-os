"""One XLSX worksheet as CSV bytes, read by our own streaming reader (v2-2 T2+T4; AC7, AC8, AC11,
D9, D12, D13, B13, B15; reader switch 2026-12-05, VD answer 19).

`xlsx_to_csv(data, sheet=None)` turns an upload into the bytes a seller's CSV export would be, so
the CSV parser (`csv_file.parse_upload`, `iter_rows`) applies every row and cell rule unchanged.
It uses only the standard library: `zipfile` and expat, fed in 64 KiB chunks, never a tree.

What it opens. Only these zip members, at most five, each at most once:
`xl/_rels/workbook.xml.rels`, `xl/workbook.xml`, the styles and shared strings that the workbook
rels name, and the one chosen worksheet. It never opens `[Content_Types].xml`, `_rels/.rels`,
sheet rels, drawings, charts, chart sheets, comments, media or document properties, so their
content cannot cost memory or CPU. Chart sheets and other non-worksheet tabs are skipped.

What it refuses, as one `IMPORT_FAILED` item with a fixed message (never a part name or a cell),
at `file.row` (an unknown `sheet` name at `request`):
- a zip it cannot read, a central directory over `MAX_DIRECTORY_BYTES` or a Zip64 one (checked
  before `zipfile` parses it), more than `MAX_ENTRIES` entries, an unsafe or repeated entry name;
- an opened member stored in any method but stored or deflate (`zipfile` inflates bzip2 and
  LZMA with no output limit, so no cap could run in time);
- macros, binary parts and encryption by entry name (`xl/vbaProject.bin`, any `.bin` under `xl/`,
  `.xlsb`, `EncryptionInfo`), and an opened member with the zip encryption flag;
- a workbook rel with `TargetMode="External"` (a link to an outside file);
- per opened member, counted on the real inflated bytes (declared sizes are never trusted):
  more than `MAX_RATIO` x its compressed size, more than its role's cap (`MAX_PART_BYTES` for the
  workbook and its rels, `MAX_STYLES_BYTES`, `MAX_SHARED_STRINGS_BYTES`, `MAX_WORKSHEET_BYTES`),
  or more than `MAX_INFLATED_BYTES` over all of them;
- in an opened member: text that is not UTF-8 (a UTF-16/32 BOM, another declared encoding, a NUL,
  invalid bytes), a DTD or an entity declaration, XML that is not well formed, more than
  `MAX_TEXT_BYTES` between two tags (one text node, or one tag with its attributes; also checked
  while expat buffers an unfinished tag), more than `MAX_ATTRIBUTES` attributes on one element,
  nesting deeper than `MAX_DEPTH`, or more than `MAX_SHARED_STRINGS` shared strings;
- in the sheet, checked on each start tag before a row is padded or a gap filled: a row past
  `MAX_SHEET_ROWS`, a cell past column `MAX_SHEET_COLUMNS`, more than `MAX_SHEET_CELLS` cells
  counted as padded rows, a row or cell out of order or repeated, a row of more than
  `MAX_CSV_BYTES` of text, or more than `MAX_CSV_BYTES` of CSV in all;
- a cell holding a NUL or a lone surrogate (B13; both come only from `_xHHHH_` escapes), a
  duration, a malformed number, index or reference (not readable);
- a number format code over `MAX_FORMAT_CODE` characters (Excel's limit);
- a sheet name over 31 characters, or no visible worksheet when `sheet` is not given.

The sheet: with no `sheet`, the first visible worksheet in workbook order; with `sheet`, the
worksheet of exactly that name, hidden or not. A missing row is written as a blank record, so a
CSV `row_number` is the sheet row; each row is padded to its last cell. Values become text
through `xlsx_cells`. The caps are bomb guards sized for a 10,000 x 64 sheet of distinct text
(PLAN D12, B15), not CSV limits; the column cap sits above the CSV's 256 on purpose, so a wider
header or row reaches the CSV parser and gets its answer. Peak memory is bounded by the shared
strings (kept as one UTF-8 buffer), the styles, one row and the CSV output.
"""

from __future__ import annotations

import codecs
import csv
import io
import posixpath
import re
import struct
import zipfile
import zlib
from array import array
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final, Literal, NoReturn
from xml.parsers import expat

from app.services.imports.csv_file import ImportFileError, file_report
from app.services.imports.xlsx_cells import (
    GENERAL,
    cell_text,
    cell_value,
    decode_escapes,
    is_date_format,
    is_duration_format,
    number_format,
)

MiB: Final = 1024 * 1024
XLSX_MAGIC: Final = b"PK\x03\x04"
OLE_MAGIC: Final = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

MAX_ENTRIES: Final = 1_000
MAX_DIRECTORY_BYTES: Final = 1 * MiB
MAX_INFLATED_BYTES: Final = 64 * MiB
MAX_RATIO: Final = 100
RATIO_SLACK: Final = 1_024
CHUNK: Final = 64 * 1024
MAX_PART_BYTES: Final = 1 * MiB  # the workbook and its rels: a few KiB in real files
MAX_STYLES_BYTES: Final = 4 * MiB
MAX_SHARED_STRINGS_BYTES: Final = 24 * MiB
MAX_SHARED_STRINGS: Final = 1_000_000
MAX_WORKSHEET_BYTES: Final = MAX_INFLATED_BYTES
MAX_TEXT_BYTES: Final = 256 * 1024
MAX_ATTRIBUTES: Final = 256
MAX_DEPTH: Final = 64
MAX_SHEET_ROWS: Final = 20_000
MAX_SHEET_COLUMNS: Final = 1_024
MAX_SHEET_CELLS: Final = 2_621_440  # 10,240 x 256: a header and 10,000 full rows, 239 spare
MAX_CSV_BYTES: Final = 10 * MiB
MAX_SHEET_NAME: Final = 31  # Excel's own limit
MAX_FORMAT_CODE: Final = 255  # Excel's own limit on a number format code
REQUEST_FIELD: Final = "request"

NOT_XLSX: Final = "the file is not a readable XLSX workbook"
TOO_MANY_ENTRIES: Final = f"the XLSX file has more than {MAX_ENTRIES} parts"
BAD_NAME: Final = "the XLSX file has an unsafe or repeated part name"
MACRO: Final = "XLSX files with macros, binary parts or encryption are not accepted"
EXTERNAL: Final = "XLSX workbooks that link to outside files are not accepted"
TOO_LARGE: Final = "the XLSX file expands to more than 64 MiB"
RATIO: Final = "the XLSX file is compressed beyond the allowed ratio"
ENCODING: Final = "the XLSX file has a part that is not UTF-8"
DTD: Final = "the XLSX file has a part with a DTD or an entity declaration"
PART_BYTES: Final = "an XLSX workbook part expands to more than 1 MiB"
STYLES_BYTES: Final = "the XLSX styles are larger than 4 MiB"
SST_BYTES: Final = "the XLSX shared strings are larger than 24 MiB"
SST_COUNT: Final = f"the XLSX file has more than {MAX_SHARED_STRINGS:,} shared strings"
SHEET_BYTES: Final = "an XLSX worksheet expands to more than 64 MiB"
LONG_TEXT: Final = "an XLSX part has a text or a tag longer than 256 KiB"
ATTRIBUTES: Final = f"an XLSX element has more than {MAX_ATTRIBUTES} attributes"
DEPTH: Final = f"an XLSX part nests elements more than {MAX_DEPTH} deep"
ORDER: Final = "the sheet has rows or cells out of order or repeated"
UNKNOWN_SHEET: Final = "the named sheet is not in the workbook"
NO_VISIBLE_SHEET: Final = "the workbook has no visible worksheet"
LONG_SHEET_NAME: Final = f"a sheet name is longer than {MAX_SHEET_NAME} characters"
TOO_MANY_ROWS: Final = f"the sheet has data past row {MAX_SHEET_ROWS:,}"
TOO_MANY_COLUMNS: Final = f"the sheet has data past column {MAX_SHEET_COLUMNS:,}"
TOO_MANY_CELLS: Final = f"the sheet has more than {MAX_SHEET_CELLS:,} cells"
TOO_LARGE_CSV: Final = "the sheet converts to more than 10 MiB of CSV"
NUL_CELL: Final = "a cell contains a NUL character"
BAD_TEXT: Final = "a cell contains text that is not valid Unicode"
FORMAT_CODE: Final = f"an XLSX number format is longer than {MAX_FORMAT_CODE} characters"
MESSAGES: Final = frozenset(
    {
        NOT_XLSX,
        TOO_MANY_ENTRIES,
        BAD_NAME,
        MACRO,
        EXTERNAL,
        TOO_LARGE,
        RATIO,
        ENCODING,
        DTD,
        PART_BYTES,
        STYLES_BYTES,
        SST_BYTES,
        SST_COUNT,
        SHEET_BYTES,
        LONG_TEXT,
        ATTRIBUTES,
        DEPTH,
        ORDER,
        UNKNOWN_SHEET,
        NO_VISIBLE_SHEET,
        LONG_SHEET_NAME,
        TOO_MANY_ROWS,
        TOO_MANY_COLUMNS,
        TOO_MANY_CELLS,
        TOO_LARGE_CSV,
        NUL_CELL,
        BAD_TEXT,
        FORMAT_CODE,
    }
)

WORKBOOK: Final = "xl/workbook.xml"
WORKBOOK_RELS: Final = "xl/_rels/workbook.xml.rels"
_SEP: Final = "}"  # expat joins a namespace and a local name with this
_MAIN: Final = "http://schemas.openxmlformats.org/spreadsheetml/2006/main" + _SEP
_PKG_RELS: Final = "http://schemas.openxmlformats.org/package/2006/relationships" + _SEP
_REL: Final = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_REL_ID: Final = _REL + _SEP + "id"
_WORKSHEET_REL: Final = _REL + "/worksheet"
_STYLES_REL: Final = _REL + "/styles"
_SST_REL: Final = _REL + "/sharedStrings"
_STRING_KINDS: Final = frozenset({"s", "inlineStr", "str"})

_METHODS: Final = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})
_EOCD: Final = b"PK\x05\x06"
_EOCD_SIZE: Final = 22
_ZIP64_LOCATOR: Final = b"PK\x06\x07"
# Zip errors from reading a damaged or unsupported archive (bad CRC, truncated deflate stream,
# an unknown compression method, a header that points outside the data).
_ZIP_ERRORS: Final = (
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    NotImplementedError,
    ValueError,
    OSError,
    struct.error,
)
_DTD_RE: Final = re.compile(rb"<!(?:DOCTYPE|ENTITY)", re.IGNORECASE)
_TAIL: Final = 16  # bytes carried across chunks: longer than the tokens the scan looks for
_ENCODING_RE: Final = re.compile(rb"""encoding\s*=\s*["']([A-Za-z0-9._-]+)["']""")
_FOREIGN_BOMS: Final = (
    codecs.BOM_UTF32_LE,
    codecs.BOM_UTF32_BE,
    codecs.BOM_UTF16_LE,
    codecs.BOM_UTF16_BE,
)
_HEAD: Final = 1_024
_PIECE_COST: Final = 64  # a kept text piece: a str object and its list slot, charged as bytes
_CELL_REF: Final = re.compile(r"([A-Z]{1,3})([0-9]{1,7})")


def _refuse(message: str, field_path: str | None = None) -> NoReturn:
    if field_path is None:
        raise ImportFileError(file_report(message))
    raise ImportFileError(file_report(message, field_path))


def sniff(data: bytes) -> Literal["xlsx", "ole", "other"]:
    """What the upload's first bytes say it is: a zip (an XLSX candidate), an OLE compound file
    (an `.xls`, or an encrypted OOXML), or anything else (CSV)."""
    if data.startswith(XLSX_MAGIC):
        return "xlsx"
    if data.startswith(OLE_MAGIC):
        return "ole"
    return "other"


# ---- the zip container ----


def _check_directory(data: bytes) -> None:
    """Bound the central directory before `zipfile` builds one object per entry: find the end
    record where `zipfile` does, refuse Zip64 (never needed under 10 MiB) and a directory over
    `MAX_DIRECTORY_BYTES` or `MAX_ENTRIES` entries."""
    tail = data[-_EOCD_SIZE:]
    if len(tail) == _EOCD_SIZE and tail.startswith(_EOCD) and tail[-2:] == b"\x00\x00":
        end = len(data) - _EOCD_SIZE
    else:
        end = data.rfind(_EOCD, max(0, len(data) - _EOCD_SIZE - 0xFFFF))
    if end < 0 or end + _EOCD_SIZE > len(data):
        _refuse(NOT_XLSX)
    if end >= 20 and data[end - 20 : end - 16] == _ZIP64_LOCATOR:
        _refuse(NOT_XLSX)
    entries, size = struct.unpack_from("<HI", data, end + 10)
    if entries == 0xFFFF or size == 0xFFFFFFFF:
        _refuse(NOT_XLSX)
    if entries > MAX_ENTRIES or size > MAX_DIRECTORY_BYTES:
        _refuse(TOO_MANY_ENTRIES)


def _check_names(infos: list[zipfile.ZipInfo]) -> None:
    seen: set[str] = set()
    for info in infos:
        name = info.orig_filename
        segments = name.split("/")
        if (
            not name
            or name.startswith("/")
            or "\\" in name
            or "\x00" in name
            or ".." in segments
            or re.match(r"^[A-Za-z]:", name)
            or posixpath.normpath(name.rstrip("/")) != name.rstrip("/")
            or info.filename in seen
        ):
            _refuse(BAD_NAME)
        seen.add(info.filename)
        lowered = name.lower()
        if (lowered.startswith("xl/") and lowered.endswith(".bin")) or posixpath.basename(
            lowered
        ) == "encryptioninfo":
            _refuse(MACRO)


def _resolve(target: str) -> str | None:
    """A workbook rel target as a member name (relative to `xl/`, or absolute from the root);
    None when it leaves the package."""
    path = target[1:] if target.startswith("/") else posixpath.join("xl", target)
    path = posixpath.normpath(path)
    if path.startswith("../") or path in ("..", ".") or path.startswith("/"):
        return None
    return path


@dataclass(slots=True)
class _Budget:
    total: int = 0


# ---- streaming XML ----


class _Part:
    """One opened member, streamed through expat in `CHUNK`s with the byte checks (size, ratio,
    UTF-8, DTD) and the element checks (text and tag size, attributes, depth). Subclasses
    handle the elements they read; everything else is counted and dropped."""

    def __init__(self, cap: int, cap_message: str) -> None:
        self.cap = cap
        self.cap_message = cap_message
        parser = expat.ParserCreate(namespace_separator=_SEP)
        parser.ordered_attributes = True  # a flat list per tag, cheaper than a dict
        parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        parser.CharacterDataHandler = self._chars
        # the byte scan refuses a DTD first; these keep expat from ever acting on one
        parser.StartDoctypeDeclHandler = _no_dtd
        parser.EntityDeclHandler = _no_dtd
        parser.ExternalEntityRefHandler = _no_dtd
        self.parser = parser
        parser.buffer_text = True  # one call per text node (up to expat's buffer), not per line
        self.depth = 0
        self.last = 0  # byte offset of the last start or end tag
        self.capture = 0  # the depth of the element whose character data is kept; 0 for none
        self.pieces: list[str] = []

    def read(self, archive: zipfile.ZipFile, info: zipfile.ZipInfo, budget: _Budget) -> None:
        if info.flag_bits & 0x1:
            _refuse(MACRO)
        # zipfile inflates bzip2 and LZMA with no output limit: one read could expand a whole
        # compressed chunk (about 1 GiB from 1 KB of bzip2) before any cap below runs
        if info.compress_type not in _METHODS:
            _refuse(NOT_XLSX)
        ratio_limit = MAX_RATIO * info.compress_size + RATIO_SLACK
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        size = 0
        head = b""
        tail = b""
        try:
            with archive.open(info) as handle:
                while chunk := handle.read(CHUNK):
                    size += len(chunk)
                    budget.total += len(chunk)
                    if size > ratio_limit:
                        _refuse(RATIO)
                    if budget.total > MAX_INFLATED_BYTES:
                        _refuse(TOO_LARGE)
                    if size > self.cap:
                        _refuse(self.cap_message)
                    if len(head) < _HEAD:
                        head += chunk[: _HEAD - len(head)]
                        if len(head) >= _HEAD:
                            _check_head(head)
                    # NUL is never in XML 1.0; refusing it also refuses BOM-less UTF-16/32
                    if b"\x00" in chunk:
                        _refuse(ENCODING)
                    try:
                        decoder.decode(chunk)
                    except UnicodeDecodeError:
                        _refuse(ENCODING)
                    window = tail + chunk
                    if _DTD_RE.search(window):
                        _refuse(DTD)
                    tail = window[-_TAIL:]
                    self._feed(chunk, size, final=False)
        except _ZIP_ERRORS:
            _refuse(NOT_XLSX)
        if len(head) < _HEAD:
            _check_head(head)
        try:
            decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            _refuse(ENCODING)
        self._feed(b"", size, final=True)

    def _feed(self, chunk: bytes, fed: int, *, final: bool) -> None:
        try:
            self.parser.Parse(chunk, final)
        except expat.ExpatError:
            _refuse(NOT_XLSX)
        # expat holds an unfinished tag until it closes; at most one text node and one tag can
        # be pending since the last tag event
        if fed - self.last > 2 * MAX_TEXT_BYTES:
            _refuse(LONG_TEXT)

    # The two tag handlers run once per tag (about 10M times for a full 10,000 x 256 sheet), so
    # the checks are inlined rather than a shared method call.

    def _start(self, name: str, attrs: list[str]) -> None:
        # the bytes since the last tag (text, comments, CDATA, or the last tag itself): a bound
        # on every text node and tag, however comments or CDATA split it
        at = self.parser.CurrentByteIndex
        if at - self.last > MAX_TEXT_BYTES:
            _refuse(LONG_TEXT)
        self.last = at
        if len(attrs) > 2 * MAX_ATTRIBUTES:
            _refuse(ATTRIBUTES)
        self.depth += 1
        if self.depth > MAX_DEPTH:
            _refuse(DEPTH)
        self.start(name, attrs)

    def _end(self, name: str) -> None:
        at = self.parser.CurrentByteIndex
        if at - self.last > MAX_TEXT_BYTES:
            _refuse(LONG_TEXT)
        self.last = at
        self.end(name)
        self.depth -= 1

    def _chars(self, data: str) -> None:
        if self.capture:
            self.pieces.append(data)
            # in UTF-8 bytes, as the CSV cap and the shared strings count, plus what keeping the
            # piece costs: an inline string can hold millions of tiny `<t>` pieces until `</is>`
            self.text_added(_utf8_length(data) + _PIECE_COST)

    def start(self, name: str, attrs: list[str]) -> None:
        """A start tag at `self.depth` (1 is the root)."""

    def end(self, name: str) -> None:
        """An end tag at `self.depth`."""

    def text_added(self, length: int) -> None:
        """Captured character data grew by `length` bytes (UTF-8 plus a per-piece cost)."""

    def take(self) -> str:
        text = "".join(self.pieces)
        self.pieces.clear()
        self.capture = 0
        return text


def _utf8_length(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8", "surrogatepass"))


def _no_dtd(*_: object) -> NoReturn:
    _refuse(DTD)


def _check_head(head: bytes) -> None:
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


def _attr(attrs: list[str], key: str) -> str | None:
    for index in range(0, len(attrs), 2):
        if attrs[index] == key:
            return attrs[index + 1]
    return None


@dataclass(frozen=True, slots=True)
class _Rel:
    kind: str
    target: str


class _Rels(_Part):
    """`xl/_rels/workbook.xml.rels`: Id → (Type, Target). An External rel is refused."""

    def __init__(self) -> None:
        super().__init__(MAX_PART_BYTES, PART_BYTES)
        self.by_id: dict[str, _Rel] = {}

    def start(self, name: str, attrs: list[str]) -> None:
        if self.depth == 1 and name != _PKG_RELS + "Relationships":
            _refuse(NOT_XLSX)
        if self.depth != 2 or name != _PKG_RELS + "Relationship":
            return
        if _attr(attrs, "TargetMode") == "External":
            _refuse(EXTERNAL)
        rel_id = _attr(attrs, "Id")
        if rel_id is not None and rel_id not in self.by_id:
            self.by_id[rel_id] = _Rel(_attr(attrs, "Type") or "", _attr(attrs, "Target") or "")


@dataclass(frozen=True, slots=True)
class _SheetEntry:
    name: str
    state: str
    rel_id: str


class _Workbook(_Part):
    """`xl/workbook.xml`: the sheets in order, and the date system."""

    def __init__(self) -> None:
        super().__init__(MAX_PART_BYTES, PART_BYTES)
        self.sheets: list[_SheetEntry] = []
        self.date1904 = False

    def start(self, name: str, attrs: list[str]) -> None:
        if self.depth == 1 and name != _MAIN + "workbook":
            _refuse(NOT_XLSX)
        if self.depth == 2 and name == _MAIN + "workbookPr":
            self.date1904 = _attr(attrs, "date1904") in ("1", "true")
        elif self.depth == 3 and name == _MAIN + "sheet":
            if len(self.sheets) >= MAX_ENTRIES:
                _refuse(TOO_MANY_ENTRIES)
            rel_id = _attr(attrs, _REL_ID)
            sheet_name = _attr(attrs, "name")
            if rel_id is None or sheet_name is None:
                _refuse(NOT_XLSX)
            self.sheets.append(_SheetEntry(sheet_name, _attr(attrs, "state") or "visible", rel_id))


class _Styles(_Part):
    """The styles part, number formats only: each cell format's code, date and duration flags."""

    def __init__(self) -> None:
        super().__init__(MAX_STYLES_BYTES, STYLES_BYTES)
        self.custom: dict[int, str] = {}
        self.xf_ids: list[int] = []
        self.in_xfs = False
        self.in_formats = False

    def start(self, name: str, attrs: list[str]) -> None:
        if self.depth == 1 and name != _MAIN + "styleSheet":
            _refuse(NOT_XLSX)
        if self.depth == 2:
            self.in_xfs = name == _MAIN + "cellXfs"
            self.in_formats = name == _MAIN + "numFmts"
        elif self.depth == 3 and self.in_xfs and name == _MAIN + "xf":
            self.xf_ids.append(_int(_attr(attrs, "numFmtId") or "0"))
        elif self.depth == 3 and self.in_formats and name == _MAIN + "numFmt":
            code = _attr(attrs, "formatCode")
            fmt_id = _attr(attrs, "numFmtId")
            if code is None or fmt_id is None:
                _refuse(NOT_XLSX)
            # bounds the per-format date check (a regex quadratic in the code's length) and the
            # text a zero-padding format makes of each cell
            if len(code) > MAX_FORMAT_CODE:
                _refuse(FORMAT_CODE)
            self.custom[_int(fmt_id)] = code

    def end(self, name: str) -> None:
        if self.depth == 2:
            self.in_xfs = self.in_formats = False


@dataclass(slots=True)
class _Formats:
    """Per cell-format index: its format code and whether it is a date and a duration format,
    computed once per distinct format, never per cell."""

    codes: list[str] = field(default_factory=lambda: [GENERAL])
    dates: list[bool] = field(default_factory=lambda: [False])
    durations: list[bool] = field(default_factory=lambda: [False])

    @classmethod
    def of(cls, styles: _Styles) -> _Formats:
        codes: list[str] = []
        dates: list[bool] = []
        durations: list[bool] = []
        known: dict[int, tuple[str, bool, bool]] = {}
        for fmt_id in styles.xf_ids:
            if fmt_id not in known:
                code = number_format(fmt_id, styles.custom)
                known[fmt_id] = (code, is_date_format(code), is_duration_format(code))
            code, is_date, is_duration = known[fmt_id]
            codes.append(code)
            dates.append(is_date)
            durations.append(is_duration)
        if not codes:
            return cls()
        return cls(codes, dates, durations)


def _int(text: str) -> int:
    try:
        return int(text)
    except ValueError:
        _refuse(NOT_XLSX)


class _SharedStrings(_Part):
    """The shared strings, kept as one UTF-8 buffer and an offset array: no Python object per
    string. Each `<si>` is its `<t>` text and its runs' `<t>` text; phonetic runs are left out."""

    def __init__(self) -> None:
        super().__init__(MAX_SHARED_STRINGS_BYTES, SST_BYTES)
        self.buffer = bytearray()
        self.offsets = array("Q", [0])
        self.in_si = False
        self.in_run = False

    def __len__(self) -> int:
        return len(self.offsets) - 1

    def get(self, index: int) -> str:
        if not 0 <= index < len(self):
            _refuse(NOT_XLSX)
        start, end = self.offsets[index], self.offsets[index + 1]
        return self.buffer[start:end].decode("utf-8")

    def byte_length(self, index: int) -> int:
        if not 0 <= index < len(self):
            _refuse(NOT_XLSX)
        return self.offsets[index + 1] - self.offsets[index]

    def _chars(self, data: str) -> None:
        # straight into the buffer: child elements can split one `<t>` into millions of pieces,
        # and the part cap bounds the buffer however many there are
        if self.capture:
            self.buffer += data.encode("utf-8")

    def start(self, name: str, attrs: list[str]) -> None:
        depth = self.depth
        if depth == 1 and name != _MAIN + "sst":
            _refuse(NOT_XLSX)
        if depth == 2 and name == _MAIN + "si":
            if len(self) >= MAX_SHARED_STRINGS:
                _refuse(SST_COUNT)
            self.in_si = True
        elif self.in_si and name == _MAIN + "t" and (depth == 3 or (depth == 4 and self.in_run)):
            self.capture = depth
        elif self.in_si and depth == 3 and name == _MAIN + "r":
            self.in_run = True

    def end(self, name: str) -> None:
        depth = self.depth
        if depth == self.capture:
            self.capture = 0
        elif depth == 3 and self.in_run and name == _MAIN + "r":
            self.in_run = False
        elif depth == 2 and self.in_si:
            self.in_si = False
            self.offsets.append(len(self.buffer))


class _Sink:
    """`csv.writer`'s target: UTF-8 bytes with no BOM, refusing past `MAX_CSV_BYTES` and on text
    that cannot be encoded (a lone surrogate)."""

    def __init__(self) -> None:
        self.parts: list[bytes] = []
        self.size = 0

    def write(self, text: str) -> int:
        try:
            encoded = text.encode("utf-8")
        except UnicodeEncodeError:
            _refuse(BAD_TEXT)
        self.size += len(encoded)
        if self.size > MAX_CSV_BYTES:
            _refuse(TOO_LARGE_CSV)
        self.parts.append(encoded)
        return len(text)


def _column(letters: str) -> int:
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - 64
    return number


class _Sheet(_Part):
    """The chosen worksheet, written to CSV row by row as it streams. Only the main-namespace
    `worksheet/sheetData/row/c` path is read, with a cell's `<v>` or its inline `<is>` text
    (`<t>` and runs' `<t>`; phonetic runs left out)."""

    def __init__(self, strings: _SharedStrings, formats: _Formats, date1904: bool) -> None:
        super().__init__(MAX_WORKSHEET_BYTES, SHEET_BYTES)
        self.strings = strings
        self.formats = formats
        self.date1904 = date1904
        self.sink = _Sink()
        self.writer: Callable[[list[str]], object] = csv.writer(
            self.sink, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n"
        ).writerow
        self.in_data = False
        self.in_row = False
        self.row: list[str] = []  # the open row's texts
        self.row_number = 0  # the last row started
        self.row_bytes = 0
        self.cells = 0  # padded cells of the finished rows
        self.data_rows = 0
        # the open cell
        self.in_cell = False
        self.column = 0
        self.kind = "n"
        self.style = 0
        self.raw: str | None = None
        self.in_is = False
        self.in_run = False

    def start(self, name: str, attrs: list[str]) -> None:
        depth = self.depth
        if depth == 5 and self.in_cell:
            if name == _MAIN + "v":
                self.capture = depth
            elif name == _MAIN + "is":
                self.in_is = True
                self.pieces.clear()
        elif depth == 4 and self.in_row:
            if name == _MAIN + "c":
                self._cell(attrs)
        elif self.in_is and name == _MAIN + "t" and (depth == 6 or (depth == 7 and self.in_run)):
            self.capture = depth
        elif self.in_is and depth == 6 and name == _MAIN + "r":
            self.in_run = True
        elif depth == 3 and self.in_data:
            if name == _MAIN + "row":
                self._row(attrs)
        elif depth == 2:
            self.in_data = name == _MAIN + "sheetData"
        elif depth == 1 and name != _MAIN + "worksheet":
            _refuse(NOT_XLSX)

    def end(self, name: str) -> None:
        depth = self.depth
        if depth == self.capture:
            if self.in_is:
                # the runs' pieces stay in `pieces` and are joined once, at `</is>`: joining per
                # run would copy the string so far for every run (quadratic in the run count)
                self.capture = 0
            else:
                self.raw = self.take() or None
        elif depth == 6 and self.in_run:
            self.in_run = False
        elif depth == 5 and self.in_is:
            self.in_is = False
            self.raw = self.take()
        elif depth == 4 and self.in_cell:
            self._end_cell()
        elif depth == 3 and self.in_row:
            self._end_row()
        elif depth == 2:
            self.in_data = False

    def text_added(self, length: int) -> None:
        self.row_bytes += length
        if self.row_bytes > MAX_CSV_BYTES:
            _refuse(TOO_LARGE_CSV)

    def _row(self, attrs: list[str]) -> None:
        ref = _attr(attrs, "r")
        number = self.row_number + 1 if ref is None else _int(ref)
        if number <= self.row_number:
            _refuse(ORDER)
        if number > MAX_SHEET_ROWS:
            _refuse(TOO_MANY_ROWS)
        for _ in range(self.row_number + 1, number):  # missing rows are blank records
            self.writer([])
        self.row_number = number
        self.in_row = True
        self.row = []
        self.row_bytes = 0

    def _cell(self, attrs: list[str]) -> None:
        ref = _attr(attrs, "r")
        if ref is None:
            column = len(self.row) + 1
        else:
            match = _CELL_REF.fullmatch(ref)
            if match is None:
                _refuse(NOT_XLSX)
            column = _column(match.group(1))
            if column <= len(self.row):
                _refuse(ORDER)
        if column > MAX_SHEET_COLUMNS:
            _refuse(TOO_MANY_COLUMNS)
        if self.cells + column > MAX_SHEET_CELLS:
            _refuse(TOO_MANY_CELLS)
        self.row.extend([""] * (column - 1 - len(self.row)))
        self.in_cell = True
        self.column = column
        self.kind = _attr(attrs, "t") or "n"
        self.style = _int(_attr(attrs, "s") or "0")
        self.raw = None

    def _end_cell(self) -> None:
        self.in_cell = False
        kind, raw = self.kind, self.raw
        style = self.style
        if not 0 <= style < len(self.formats.codes):
            _refuse(NOT_XLSX)
        fmt = self.formats.codes[style]
        value: object = None
        is_date = False
        if kind in _STRING_KINDS:
            if kind == "s" and raw is not None:
                index = _int(raw)
                self.text_added(self.strings.byte_length(index))
                raw = self.strings.get(index)
            if raw is not None:
                value = decode_escapes(raw)
        else:
            try:
                value, is_date = cell_value(
                    kind,
                    raw,
                    fmt,
                    is_date=self.formats.dates[style],
                    date1904=self.date1904,
                    duration=self.formats.durations[style],
                )
            except (ValueError, OverflowError):
                _refuse(NOT_XLSX)
        text = cell_text(value, fmt, is_date=is_date)
        if kind not in _STRING_KINDS:
            # a number's text can be longer than its `<v>` (a zero-padding format); a string's
            # text was charged as it was read, and decoding escapes only shortens it
            self.text_added(_utf8_length(text))
        if "\x00" in text:
            _refuse(NUL_CELL)
        self.row.append(text)

    def _end_row(self) -> None:
        texts = self.row
        self.cells += len(texts)
        self.writer(texts)
        if self.row_number > 1 and any(text.strip() for text in texts):
            self.data_rows += 1
        self.in_row = False
        self.row = []


# ---- the workbook ----


@dataclass(frozen=True)
class XlsxConverted:
    csv: bytes
    sheets: list[str]  # the visible worksheet names, in workbook order
    sheet: str  # the name of the sheet read
    row_count: int  # non-blank records after the header record


def _member(infos: dict[str, zipfile.ZipInfo], name: str | None) -> zipfile.ZipInfo:
    if name is None or name not in infos:
        _refuse(NOT_XLSX)
    return infos[name]


def _pick(
    workbook: _Workbook, rels: _Rels, sheet: str | None
) -> tuple[_SheetEntry, str, list[str]]:
    worksheets: list[tuple[_SheetEntry, str]] = []
    for entry in workbook.sheets:
        rel = rels.by_id.get(entry.rel_id)
        if rel is None:
            _refuse(NOT_XLSX)
        if rel.kind != _WORKSHEET_REL:
            continue  # chart sheets, dialog and macro sheets
        if len(entry.name) > MAX_SHEET_NAME:
            _refuse(LONG_SHEET_NAME)
        target = _resolve(rel.target)
        if target is None:
            _refuse(NOT_XLSX)
        worksheets.append((entry, target))
    visible = [(entry, target) for entry, target in worksheets if entry.state == "visible"]
    names = [entry.name for entry, _ in visible]
    if sheet is None:
        if not visible:
            _refuse(NO_VISIBLE_SHEET)
        return visible[0][0], visible[0][1], names
    for entry, target in worksheets:
        if entry.name == sheet:
            return entry, target, names
    _refuse(UNKNOWN_SHEET, REQUEST_FIELD)


def _single(rels: _Rels, kind: str) -> str | None:
    targets = [rel.target for rel in rels.by_id.values() if rel.kind == kind]
    if not targets:
        return None
    if len(targets) > 1:
        _refuse(NOT_XLSX)
    target = _resolve(targets[0])
    if target is None:
        _refuse(NOT_XLSX)
    return target


def xlsx_to_csv(data: bytes, sheet: str | None = None) -> XlsxConverted:
    """The chosen worksheet of an XLSX upload as CSV bytes (module docstring)."""
    _check_directory(data)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except _ZIP_ERRORS:
        _refuse(NOT_XLSX)
    with archive:
        listing = archive.infolist()
        if len(listing) > MAX_ENTRIES:
            _refuse(TOO_MANY_ENTRIES)
        _check_names(listing)
        infos = {info.filename: info for info in listing}
        budget = _Budget()
        rels = _Rels()
        rels.read(archive, _member(infos, WORKBOOK_RELS), budget)
        workbook = _Workbook()
        workbook.read(archive, _member(infos, WORKBOOK), budget)
        entry, target, names = _pick(workbook, rels, sheet)
        formats = _Formats()
        styles_name = _single(rels, _STYLES_REL)
        if styles_name is not None:
            styles = _Styles()
            styles.read(archive, _member(infos, styles_name), budget)
            formats = _Formats.of(styles)
        strings = _SharedStrings()
        strings_name = _single(rels, _SST_REL)
        if strings_name is not None:
            strings = _SharedStrings()
            strings.read(archive, _member(infos, strings_name), budget)
        reader = _Sheet(strings, formats, workbook.date1904)
        reader.read(archive, _member(infos, target), budget)
    return XlsxConverted(
        csv=b"".join(reader.sink.parts),
        sheets=names,
        sheet=entry.name,
        row_count=reader.data_rows,
    )
