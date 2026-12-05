"""`POST /api/v1/imports/sheet-read` (v2-2 T8; AC12, D13, B15): one sheet of an XLSX file as CSV,
for the web's column matching. Nothing is stored: no object, no row, no job, no idempotency key.

`read_sheet(tenant_id, data, sheet)` sniffs the upload; anything but an XLSX zip is 422
`IMPORT_FAILED` at `file.row`. An XLSX goes through `upload.convert_for_tenant`, so it shares the
upload's rules: one XLSX parse per tenant at a time (429 `RATE_LIMITED`), in the parse thread
limiter, with every reader refusal as the one `IMPORT_FAILED` report. The caller checks the
switch first (501 while XLSX upload is off for the tenant).
"""

from __future__ import annotations

import uuid
from typing import Final

from app.services.imports.csv_file import ImportFileError, file_report
from app.services.imports.upload import convert_for_tenant
from app.services.imports.xlsx_reader import XlsxConverted, sniff

NOT_XLSX_UPLOAD: Final = "only an XLSX file can be read as sheets"


async def read_sheet(tenant_id: uuid.UUID, data: bytes, sheet: str | None) -> XlsxConverted:
    """The chosen sheet as CSV; raises `ImportFileError` (422) or `LimitError` (429)."""
    if sniff(data) != "xlsx":
        raise ImportFileError(file_report(NOT_XLSX_UPLOAD))
    return await convert_for_tenant(tenant_id, data, sheet)
