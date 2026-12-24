"""Imports (owner step S13): the brand's imports, the import report, its rows (keyset on the row number, opaque
cursor), and the rows retry. Another tenant's import is 404, never 403.

v2-2 T8: `imports_sheet_read` reads one sheet of an XLSX file as CSV and stores nothing; it is
501 while XLSX upload is off for the caller's tenant (Week 1: the one V2 switch)."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi import Path as PathParam
from mkos_schemas.codes import ErrorCode
from mkos_schemas.imports import ImportReport
from mkos_schemas.jobs import JobAccepted

from app.api.errors import ApiError, NotImplementedYet
from app.api.pagination import PageInfo, PageParams, encode_cursor
from app.api.v1.admission import admission_error
from app.api.v1.deps import IdempotencyKey, get_current_principal
from app.api.v1.schemas.batches import BatchDraftAccepted, ImportDraftRequest
from app.api.v1.schemas.imports import (
    ImportListItem,
    ImportPage,
    ImportRowPage,
    ImportRowStatus,
    SheetRead,
)
from app.api.v1.surface import OPS, route
from app.core.config import get_settings
from app.core.errors import ConflictError
from app.core.flags import v2_feature_on
from app.core.rbac import Principal
from app.services.budget import BudgetExceededError, CreditPausedError
from app.services.bulk_draft import request as bulk_draft
from app.services.imports import reports, retry, sheet_read, upload
from app.services.imports.csv_file import ImportFileError

router = APIRouter()
CurrentPrincipal = Annotated[Principal, Depends(get_current_principal)]


@route(router, OPS["imports_list"])
async def imports_list(
    page: Annotated[PageParams, Depends()], principal: CurrentPrincipal
) -> ImportPage:
    """Every spreadsheet import of the brand, whoever uploaded it and from any device, newest
    first, each with its newest bulk draft run."""
    found, more = await reports.list_imports(principal, limit=page.limit, after=page.after)
    items = [ImportListItem.model_validate(i) for i in found]
    last = items[-1] if more and items else None
    next_cursor = encode_cursor(last.created_at, last.import_id) if last is not None else None
    return ImportPage(
        data=items, page=PageInfo(next_cursor=next_cursor, has_more=more, limit=page.limit)
    )


@route(router, OPS["imports_get"])
async def imports_get(
    import_id: Annotated[UUID, PathParam()], principal: CurrentPrincipal
) -> ImportReport:
    """The import report: counts and the import-level error. `rows` is always empty here; read
    rows from `/imports/{import_id}/rows`."""
    return await reports.get_report(principal, import_id)


@route(router, OPS["imports_rows"])
async def imports_rows(
    import_id: Annotated[UUID, PathParam()],
    page: Annotated[PageParams, Depends()],
    principal: CurrentPrincipal,
    status: Annotated[ImportRowStatus | None, Query()] = None,
) -> ImportRowPage:
    """The import's rows, optionally only `imported` or `failed` ones."""
    after = page.after[1] if page.after is not None else None
    found = await reports.rows_page(
        principal, import_id, status=status, after_row=after, limit=page.limit
    )
    if found is None:
        raise ApiError(
            422,
            ErrorCode.VALIDATION_FAILED,
            details=[{"loc": ["query", "cursor"], "msg": "Invalid cursor."}],
        )
    last = found.last
    next_cursor = encode_cursor(last.created_at, last.id) if found.has_more and last else None
    return ImportRowPage(
        data=found.rows,
        page=PageInfo(next_cursor=next_cursor, has_more=found.has_more, limit=page.limit),
    )


@route(router, OPS["imports_rows_retry"])
async def imports_rows_retry(
    import_id: Annotated[UUID, PathParam()],
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> JobAccepted:
    """Re-run every failed row of the import, and only those."""
    try:
        body = await retry.retry_failed_rows(
            principal, import_id, idempotency_key, request.url.path
        )
    except ConflictError as exc:
        if exc.code not in (ErrorCode.INVALID_STATUS_TRANSITION, ErrorCode.IDEMPOTENCY_KEY_REUSED):
            raise
        raise ApiError(409, exc.code) from None
    return JobAccepted.model_validate(body)


@route(router, OPS["imports_sheet_read"])
async def imports_sheet_read(
    file: Annotated[UploadFile, File(description="The XLSX file (multipart only, 10 MiB cap).")],
    principal: CurrentPrincipal,
    sheet: Annotated[
        str | None,
        Form(
            max_length=31,
            description=(
                "The sheet to read (an exact name, hidden sheets included); the first visible "
                "sheet when absent. 422 IMPORT_FAILED (at `request`) for a name not in the "
                "workbook."
            ),
        ),
    ] = None,
) -> SheetRead:
    """Read one sheet of an XLSX file as CSV text, with the workbook's visible sheet names, so
    the columns can be matched before the upload. Nothing is stored. One XLSX is read per brand
    at a time (429 RATE_LIMITED for a second); 501 while XLSX upload is off."""
    if not upload.xlsx_enabled(principal.tenant_id):
        raise NotImplementedYet("imports_sheet_read")
    data = await file.read()
    try:
        converted = await sheet_read.read_sheet(principal.tenant_id, data, sheet)
    except ImportFileError as exc:
        raise ApiError(422, ErrorCode.IMPORT_FAILED, report=exc.report) from None
    return SheetRead(
        sheets=converted.sheets, sheet=converted.sheet, csv=converted.csv.decode("utf-8")
    )


@route(router, OPS["imports_draft"])
async def imports_draft(
    import_id: Annotated[UUID, PathParam()],
    body: ImportDraftRequest,
    idempotency_key: IdempotencyKey,
    principal: CurrentPrincipal,
    request: Request,
) -> BatchDraftAccepted:
    """Draft every product of the import on the given marketplaces, server-side: one call, and
    the run keeps going after the page closes. 202 with the batch and its driver job; poll
    `batch_url` at most once per 3 s. One run per brand at a time (429 RATE_LIMITED); nothing
    left to draft is 409; 501 while bulk drafting is off for the brand."""
    if not v2_feature_on("LISTING_HEALTH_ENABLED", principal.tenant_id, get_settings()):
        raise NotImplementedYet("imports_draft")
    try:
        stored = await bulk_draft.accept_import_draft(
            principal,
            idempotency_key,
            request.url.path,
            import_id,
            [m.value for m in body.marketplaces],
            body.model_dump_json().encode(),
        )
    except (BudgetExceededError, CreditPausedError) as exc:
        raise admission_error(exc) from None
    return BatchDraftAccepted.model_validate(stored)
