"""v2-2 T8 (AC12, AC6; D13, B15): `POST /api/v1/imports/sheet-read` over HTTP with real auth.

One sheet of an XLSX file as CSV text, with the visible sheet names; nothing is stored (no
object, no `imports` row, no job, no idempotency key). 501 while XLSX upload is off for the
caller's tenant (Week 1: `LISTING_HEALTH_ENABLED` through `v2_feature_on`); one XLSX parse per
tenant at a time (429 `RATE_LIMITED`)."""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections.abc import Iterator, Mapping
from typing import Any

import httpx
import pytest
from app.core.config import get_settings
from app.services.imports import sheet_read, xlsx_reader
from app.services.imports import upload as upload_service
from mkos_schemas.errors import ErrorReport
from tests.support.xlsx_books import Book, Sheet, rows_xml

from .auth_support import PREFIX
from .conftest import LOCAL_HOSTS
from .imports_support import headers, imports_db
from .jobs_support import JobWorld, bad_token, count

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["imports_db"]
URL = f"{PREFIX}/imports/sheet-read"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TABLE = [["seller_sku", "product_name"], ["KUR-001", "Cotton Kurta"]]
CSV_TEXT = "seller_sku,product_name\r\nKUR-001,Cotton Kurta\r\n"


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def book(*names: str, table: list[list[str]] = TABLE) -> bytes:
    return Book(sheets=[Sheet(name, rows_xml(table)) for name in names or ("Sheet1",)]).build()


def hdrs(jw: JobWorld, email: str = "operator@acme.test") -> dict[str, str]:
    out = headers(jw, email)
    out.pop("Idempotency-Key", None)
    return out


async def read(
    api: httpx.AsyncClient, h: Mapping[str, str], data: bytes, sheet: str | None = None
) -> httpx.Response:
    return await api.post(
        URL,
        headers=dict(h),
        files={"file": ("products.xlsx", data, XLSX_MIME)},
        data={} if sheet is None else {"sheet": sheet},
    )


WRITTEN = (
    "SELECT count(*) FROM imports WHERE tenant_id = %s",
    "SELECT count(*) FROM job_runs WHERE tenant_id = %s",
    "SELECT count(*) FROM idempotency_keys WHERE tenant_id = %s",
)


def written(jw: JobWorld, tenant: uuid.UUID) -> tuple[int, ...]:
    return tuple(count(jw.conn, query, [tenant]) for query in WRITTEN)


def import_failed(response: httpx.Response, field: str) -> None:
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["type"] == "IMPORT_FAILED"
    report = ErrorReport.model_validate(error["error_report"])
    assert {e.field for e in report.errors} == {field}


# ---- the case matrix ----


@pytest.mark.endpoint("imports_sheet_read", case="success")
@pytest.mark.parametrize("role", ["owner", "operator"])
async def test_imports_sheet_read_success(
    imports_db: JobWorld, api: httpx.AsyncClient, role: str
) -> None:
    tenant = imports_db.tenant("acme")
    before = written(imports_db, tenant)
    response = await read(api, hdrs(imports_db, f"{role}@acme.test"), book("Products", "Sizes"))
    assert response.status_code == 200, response.text
    assert response.json() == {
        "sheets": ["Products", "Sizes"],
        "sheet": "Products",
        "csv": CSV_TEXT,
    }
    named = await read(api, hdrs(imports_db), book("Products", "Sizes"), sheet="Sizes")
    assert named.json()["sheet"] == "Sizes"
    assert written(imports_db, tenant) == before


@pytest.mark.endpoint("imports_sheet_read", case="validation")
@pytest.mark.parametrize("case", ["no_file", "csv_body", "unknown_sheet", "long_sheet"])
async def test_imports_sheet_read_validation(
    imports_db: JobWorld, api: httpx.AsyncClient, case: str
) -> None:
    h = hdrs(imports_db)
    if case == "no_file":
        response = await api.post(URL, headers=h, data={"sheet": "x"})
        assert response.status_code == 422
        assert response.json()["error"]["type"] == "VALIDATION_FAILED"
    elif case == "csv_body":
        response = await api.post(
            URL, headers=h, files={"file": ("x.csv", b"a,b\r\n1,2\r\n", "text/csv")}
        )
        import_failed(response, "file.row")
    elif case == "unknown_sheet":
        import_failed(await read(api, h, book(), sheet="Nope"), "request")
    else:
        response = await read(api, h, book(), sheet="x" * 32)
        assert response.status_code == 422
        assert response.json()["error"]["type"] == "VALIDATION_FAILED"


@pytest.mark.endpoint("imports_sheet_read", case="missing_auth")
async def test_imports_sheet_read_missing_auth(
    imports_db: JobWorld, api: httpx.AsyncClient
) -> None:
    response = await api.post(URL, files={"file": ("x.xlsx", book(), XLSX_MIME)})
    assert response.status_code == 401


@pytest.mark.endpoint("imports_sheet_read", case="invalid_token", variant="expired")
@pytest.mark.endpoint("imports_sheet_read", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("imports_sheet_read", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_imports_sheet_read_invalid_token(
    imports_db: JobWorld, api: httpx.AsyncClient, variant: str
) -> None:
    assert (await read(api, bad_token(imports_db, variant), book())).status_code == 401


@pytest.mark.endpoint("imports_sheet_read", case="wrong_role")
@pytest.mark.parametrize("role", ["reviewer", "admin"])
async def test_imports_sheet_read_wrong_role(
    imports_db: JobWorld, api: httpx.AsyncClient, role: str
) -> None:
    response = await read(api, hdrs(imports_db, f"{role}@acme.test"), book())
    assert response.status_code == 403
    assert response.json()["error"]["type"] == "PERMISSION_DENIED"


@pytest.mark.endpoint("imports_sheet_read", case="wrong_tenant")
async def test_imports_sheet_read_wrong_tenant(
    imports_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pilot is per tenant: acme listed reads the sheet, bharat off the list gets 501, and
    neither call writes a row in either tenant."""
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "pilot")
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", str(imports_db.tenant("acme")))
    get_settings.cache_clear()
    acme = await read(api, hdrs(imports_db, "operator@acme.test"), book())
    bharat = await read(api, hdrs(imports_db, "operator@bharat.test"), book())
    assert acme.status_code == 200, acme.text
    assert bharat.status_code == 501
    assert bharat.json()["error"]["type"] == "NOT_IMPLEMENTED"
    for slug in ("acme", "bharat"):
        assert written(imports_db, imports_db.tenant(slug))[:2] == (0, 0)


# ---- the rest of T8 ----


@pytest.mark.parametrize(
    "data",
    [
        b"PK\x03\x04not-a-zip",
        Book(sheets=[Sheet("S", rows_xml(TABLE))], extra={"xl/vbaProject.bin": b"x"}).build(),
        Book(sheets=[Sheet("S", "<!DOCTYPE x><sheetData/>")]).build(),
    ],
    ids=["truncated", "macro", "dtd"],
)
async def test_reader_refusals_are_422_at_file_row(
    imports_db: JobWorld, api: httpx.AsyncClient, data: bytes
) -> None:
    import_failed(await read(api, hdrs(imports_db), data), "file.row")


async def test_off_is_501_and_never_reads(
    imports_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[object] = []

    async def spy(*args: Any) -> Any:
        calls.append(args)
        raise AssertionError("read_sheet reached while off")

    monkeypatch.setattr(sheet_read, "read_sheet", spy)
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "off")
    get_settings.cache_clear()
    response = await read(api, hdrs(imports_db), book())
    assert response.status_code == 501
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
    assert calls == []


async def test_one_parse_per_tenant(
    imports_db: JobWorld, api: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = imports_db.tenant("acme")
    hold = threading.Event()
    real = xlsx_reader.xlsx_to_csv
    calls: list[int] = []

    def held(data: bytes, sheet: str | None = None) -> Any:
        calls.append(1)
        if len(calls) == 1:  # only the first parse is held
            hold.wait(10)
        return real(data, sheet)

    monkeypatch.setattr(upload_service, "xlsx_to_csv", held)
    first = asyncio.create_task(read(api, hdrs(imports_db), book()))
    for _ in range(200):
        if tenant in upload_service._XLSX_BUSY:
            break
        await asyncio.sleep(0.01)
    second = await read(api, hdrs(imports_db), book())
    assert second.status_code == 429, second.text
    assert second.json()["error"]["type"] == "RATE_LIMITED"
    bharat = await read(api, hdrs(imports_db, "operator@bharat.test"), book())
    assert bharat.status_code == 200, bharat.text
    hold.set()
    assert (await first).status_code == 200
    again = await read(api, hdrs(imports_db), book())
    assert again.status_code == 200
