"""Bulk import models (owner step S13). The report and row shapes are `mkos_schemas.imports`.
`SheetRead` is v2-2's XLSX sheet read (T8, D13)."""

from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from mkos_schemas.base import NonBlankStr, WireModel
from mkos_schemas.imports import ImportRowResult
from pydantic import Field

from app.api.pagination import Page

ImportStatus = Literal["queued", "running", "succeeded", "partial", "failed", "cancelled"]
ImportRowStatus = Literal["imported", "failed"]


class ImportAccepted(WireModel):
    import_id: UUID
    job_id: UUID
    status: ImportStatus = "queued"
    poll_url: NonBlankStr


class ImportRowPage(Page[ImportRowResult]):
    pass


class SheetRead(WireModel):
    """One sheet of an XLSX file as CSV text (`imports_sheet_read`; nothing is stored).

    `sheets` are the workbook's visible worksheet names in order, `sheet` the one read (the first
    visible one unless named), `csv` its CSV text (UTF-8, RFC 4180, CRLF), the bytes an upload of
    this sheet would be imported from."""

    sheets: Annotated[list[Annotated[str, Field(max_length=31)]], Field(max_length=255)]
    sheet: Annotated[str, Field(min_length=1, max_length=31)]
    csv: str
