"""Hand-built XLSX workbooks for the v2-2 XLSX tests (T2-T5).

Built in memory with `zipfile`, never on disk or over the network. The openpyxl writer cannot
store cached formula values, error cells or a lying `<dimension>`, so the reader tests build the
sheet XML by hand here. `book()` gives a well-formed workbook; `zip_parts()` zips any part map, so
a test can add, rename or corrupt one part.
"""

from __future__ import annotations

import io
import struct
import zipfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from xml.sax.saxutils import escape, quoteattr

MAIN_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
OFFICE = "application/vnd.openxmlformats-officedocument.spreadsheetml"
MAIN_TYPE = f"{OFFICE}.sheet.main+xml"
XLSM_TYPE = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
SHEET_TYPE = f"{OFFICE}.worksheet+xml"
CHART_SHEET_TYPE = f"{OFFICE}.chartsheet+xml"
SST_TYPE = f"{OFFICE}.sharedStrings+xml"
STYLES_TYPE = f"{OFFICE}.styles+xml"
REL_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
XML_DECL = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'

# style index 0 General, 1 a date, 2 "00000", 3 "0%", 4 "0.00%", 5 a date-time
STYLES = (
    XML_DECL + f'<styleSheet xmlns="{MAIN_NS}">'
    '<numFmts count="2"><numFmt numFmtId="164" formatCode="00000"/>'
    '<numFmt numFmtId="165" formatCode="yyyy-mm-dd hh:mm:ss"/></numFmts>'
    '<fonts count="1"><font><sz val="11"/></font></fonts>'
    '<fills count="1"><fill><patternFill patternType="none"/></fill></fills>'
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>'
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
    '<cellXfs count="6"><xf numFmtId="0"/><xf numFmtId="14" applyNumberFormat="1"/>'
    '<xf numFmtId="164" applyNumberFormat="1"/><xf numFmtId="9" applyNumberFormat="1"/>'
    '<xf numFmtId="10" applyNumberFormat="1"/><xf numFmtId="165" applyNumberFormat="1"/>'
    "</cellXfs>"
    '<cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>'
    "</styleSheet>"
)


@dataclass
class Sheet:
    name: str
    data: str = "<sheetData/>"  # the XML inside <worksheet>, after an optional <dimension>
    state: str | None = None  # "hidden" / "veryHidden"
    chart: bool = False
    part: str | None = None  # the part name, default xl/worksheets/sheet<n>.xml


@dataclass
class Book:
    sheets: Sequence[Sheet] = field(default_factory=lambda: [Sheet("Sheet1", rows_xml([["a"]]))])
    shared: Sequence[str] | None = None  # raw <si> bodies; None = no shared-strings part
    date1904: bool = False
    styles: bool = True
    main_type: str = MAIN_TYPE
    sst_part: str = "xl/sharedStrings.xml"
    extra: Mapping[str, bytes] = field(default_factory=dict)

    def parts(self) -> dict[str, bytes]:
        overrides = [("/xl/workbook.xml", self.main_type)]
        wb_rels: list[tuple[str, str]] = []
        sheet_parts: dict[str, bytes] = {}
        entries = []
        for index, sheet in enumerate(self.sheets, start=1):
            kind = "chartsheet" if sheet.chart else "worksheet"
            folder = "chartsheets" if sheet.chart else "worksheets"
            part = sheet.part or f"xl/{folder}/sheet{index}.xml"
            overrides.append(("/" + part, CHART_SHEET_TYPE if sheet.chart else SHEET_TYPE))
            wb_rels.append((f"{REL_TYPE}/{kind}", part.removeprefix("xl/")))
            state = f" state={quoteattr(sheet.state)}" if sheet.state else ""
            entries.append(
                f"<sheet name={quoteattr(sheet.name)} sheetId={quoteattr(str(index))}{state}"
                f' r:id="rId{index}"/>'
            )
            if sheet.chart:
                body = f'<chartsheet xmlns="{MAIN_NS}"><sheetPr/></chartsheet>'
                # openpyxl 3.1.5 needs a chart sheet's rels part (Excel always writes one)
                folder_name, base = part.rsplit("/", 1)
                sheet_parts[f"{folder_name}/_rels/{base}.rels"] = relationships([])
            else:
                body = f'<worksheet xmlns="{MAIN_NS}">{sheet.data}</worksheet>'
            sheet_parts[part] = (XML_DECL + body).encode()
        parts: dict[str, bytes] = {}
        if self.shared is not None:
            overrides.append(("/" + self.sst_part, SST_TYPE))
            wb_rels.append((f"{REL_TYPE}/sharedStrings", self.sst_part.removeprefix("xl/")))
            parts[self.sst_part] = shared_strings(self.shared)
        if self.styles:
            overrides.append(("/xl/styles.xml", STYLES_TYPE))
            wb_rels.append((f"{REL_TYPE}/styles", "styles.xml"))
            parts["xl/styles.xml"] = STYLES.encode()
        pr = '<workbookPr date1904="1"/>' if self.date1904 else ""
        workbook = (
            XML_DECL + f'<workbook xmlns="{MAIN_NS}" xmlns:r="{REL_NS}">{pr}'
            f"<sheets>{''.join(entries)}</sheets></workbook>"
        )
        return {
            "[Content_Types].xml": content_types(overrides),
            "_rels/.rels": relationships([(f"{REL_TYPE}/officeDocument", "xl/workbook.xml")]),
            "xl/workbook.xml": workbook.encode(),
            "xl/_rels/workbook.xml.rels": relationships(wb_rels),
            **sheet_parts,
            **parts,
            **self.extra,
        }

    def build(self) -> bytes:
        return zip_parts(self.parts())


def content_types(overrides: Sequence[tuple[str, str]], defaults: str = "") -> bytes:
    body = "".join(
        f"<Override PartName={quoteattr(name)} ContentType={quoteattr(kind)}/>"
        for name, kind in overrides
    )
    return (
        XML_DECL + f'<Types xmlns="{CT_NS}">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
        'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
        f'<Default Extension="png" ContentType="image/png"/>{defaults}{body}</Types>'
    ).encode()


def relationships(rels: Sequence[tuple[str, str]]) -> bytes:
    body = "".join(
        f'<Relationship Id="rId{i}" Type={quoteattr(kind)} Target={quoteattr(target)}/>'
        for i, (kind, target) in enumerate(rels, start=1)
    )
    return (XML_DECL + f'<Relationships xmlns="{PKG_REL_NS}">{body}</Relationships>').encode()


def shared_strings(bodies: Sequence[str]) -> bytes:
    return (XML_DECL + f'<sst xmlns="{MAIN_NS}">{"".join(bodies)}</sst>').encode()


def _column(index: int) -> str:
    name = ""
    while index:
        index, rest = divmod(index - 1, 26)
        name = chr(65 + rest) + name
    return name


def cell_xml(row: int, column: int, value: object, style: int | None = None) -> str:
    ref = f"{_column(column)}{row}"
    s = f' s="{style}"' if style is not None else ""
    if value is None:
        return ""
    if isinstance(value, bool):
        return f'<c r="{ref}"{s} t="b"><v>{int(value)}</v></c>'
    if isinstance(value, int | float):
        return f'<c r="{ref}"{s}><v>{value!r}</v></c>'
    text = escape(str(value))
    return f'<c r="{ref}"{s} t="inlineStr"><is><t xml:space="preserve">{text}</t></is></c>'


def rows_xml(rows: Sequence[Sequence[object]], dimension: str | None = None) -> str:
    """Rows 1..n as inline strings, numbers and booleans; None leaves the cell out."""
    body = "".join(
        f'<row r="{r}">' + "".join(cell_xml(r, c, v) for c, v in enumerate(row, start=1)) + "</row>"
        for r, row in enumerate(rows, start=1)
    )
    dim = f'<dimension ref="{dimension}"/>' if dimension else ""
    return f"{dim}<sheetData>{body}</sheetData>"


def zip_parts(
    parts: Mapping[str, bytes], compression: int = zipfile.ZIP_DEFLATED, level: int | None = None
) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression, compresslevel=level) as archive:
        for name, data in parts.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def lie_about_size(data: bytes, name: str, declared: int) -> bytes:
    """`data` with entry `name`'s uncompressed size rewritten to `declared` in both the local
    header and the central directory (a zip whose declared sizes lie)."""
    blob = bytearray(data)
    encoded = name.encode()
    local = blob.find(b"PK\x03\x04")
    while local != -1:
        name_len = struct.unpack_from("<H", blob, local + 26)[0]
        if blob[local + 30 : local + 30 + name_len] == encoded:
            struct.pack_into("<I", blob, local + 22, declared)
        local = blob.find(b"PK\x03\x04", local + 4)
    central = blob.find(b"PK\x01\x02")
    while central != -1:
        name_len = struct.unpack_from("<H", blob, central + 28)[0]
        if blob[central + 46 : central + 46 + name_len] == encoded:
            struct.pack_into("<I", blob, central + 24, declared)
        central = blob.find(b"PK\x01\x02", central + 4)
    return bytes(blob)
