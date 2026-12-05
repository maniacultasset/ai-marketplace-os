"""v2-2 T6 (AC6, AC8; D9, B12, B15): the upload service's XLSX path.

While the XLSX path is closed for the tenant (Week 1: `LISTING_HEALTH_ENABLED` through
`v2_feature_on`) the upload is today's CSV path byte for byte: no sniff, `sheet` ignored and not
hashed. While it is open, an XLSX is converted and stored as CSV, an OLE file and a `sheet` on a
CSV are refused, and one tenant parses one XLSX at a time (429 `RATE_LIMITED`). The database and
the object store are faked here; the real-stack matrix is
`tests/integration/test_products_bulk_api.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import anyio
import pytest
from app.core.config import get_settings
from app.core.errors import LimitError
from app.core.rbac import Principal
from app.services.imports import upload
from app.services.imports.column_map import apply_map
from app.services.imports.csv_file import ImportFileError, file_report
from app.services.imports.xlsx_reader import OLE_MAGIC, REQUEST_FIELD, XlsxConverted, sniff
from tests.support.xlsx_books import Book, Sheet, rows_xml

TENANT = uuid.UUID("6a0f1e2d-3c4b-4a59-8e7f-1a2b3c4d5e6f")
OTHER = uuid.UUID("7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70")
USER = uuid.UUID("5d4c3b2a-1908-4f7e-8d6c-5b4a39281706")
HEADER = ["seller_sku", "product_name", "category"]
ROWS = [HEADER, ["SKU-1", "Kurta", "kurta"], ["SKU-2", "Saree", "saree"]]
CSV = b"seller_sku,product_name,category\r\nSKU-1,Kurta,kurta\r\nSKU-2,Saree,saree\r\n"
PATH = "/api/v1/products/bulk"


def principal(tenant: uuid.UUID = TENANT) -> Principal:
    return Principal(USER, tenant, "owner", "owner@fabrica.example", "jti")


def xlsx(rows: list[list[str]] = ROWS, name: str = "Sheet1") -> bytes:
    return Book(sheets=[Sheet(name, rows_xml(rows))]).build()


@dataclass
class Recorded:
    hashed: list[bytes] = field(default_factory=list)
    stored: list[tuple[str, bytes, str]] = field(default_factory=list)
    created: list[dict[str, Any]] = field(default_factory=list)
    parsed: list[bytes] = field(default_factory=list)


class _Storage:
    def __init__(self, rec: Recorded) -> None:
        self.rec = rec

    async def put(self, bucket: str, key: str, data: bytes, content_type: str) -> None:
        self.rec.stored.append((key, data, content_type))


class _Imports:
    def __init__(self, rec: Recorded) -> None:
        self.rec = rec

    async def lock_tenant_imports(self) -> None:
        return None

    async def create(self, **row: Any) -> None:
        self.rec.created.append(row)


@dataclass
class _Job:
    id: uuid.UUID = field(default_factory=uuid.uuid4)


@dataclass
class _Enqueued:
    job: _Job = field(default_factory=_Job)


class _Jobs:
    async def enqueue(self, spec: object) -> _Enqueued:
        return _Enqueued()


@pytest.fixture
def rec(monkeypatch: pytest.MonkeyPatch) -> Iterator[Recorded]:
    """Fakes for every DB and storage seam of `accept_upload`; the switch is off by default."""
    recorded = Recorded()

    async def peek(p: Principal, key: str, path: str, hashed: bytes) -> None:
        recorded.hashed.append(hashed)
        return None

    async def idempotent(
        p: Principal,
        key: str,
        method: str,
        path: str,
        hashed: bytes,
        handler: Callable[[Any], Awaitable[tuple[int, dict[str, Any]]]],
    ) -> tuple[int, dict[str, Any]]:
        return await handler(object())

    async def no_cap(repo: object) -> None:
        return None

    real_problem = upload._file_problem

    def file_problem(data: bytes, column_map: Any = None) -> Any:
        recorded.parsed.append(data)
        return real_problem(data, column_map)

    monkeypatch.setattr(upload, "_peek_and_precheck", peek)
    monkeypatch.setattr(upload, "idempotent", idempotent)
    monkeypatch.setattr(upload, "enforce_live_cap", no_cap)
    monkeypatch.setattr(upload, "get_storage", lambda: _Storage(recorded))
    monkeypatch.setattr(upload, "ImportRepository", lambda s, t: _Imports(recorded))
    monkeypatch.setattr(upload, "JobRunRepository", lambda s, t: _Jobs())
    monkeypatch.setattr(upload, "_file_problem", file_problem)
    monkeypatch.delenv("LISTING_HEALTH_ENABLED", raising=False)
    get_settings.cache_clear()
    yield recorded
    get_settings.cache_clear()


def switch(monkeypatch: pytest.MonkeyPatch, value: str, pilot: str = "") -> None:
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", value)
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", pilot)
    get_settings.cache_clear()


def accept(
    data: bytes,
    *,
    sheet: str | None = None,
    name: str = "x.xlsx",
    column_map_id: uuid.UUID | None = None,
    tenant: uuid.UUID = TENANT,
) -> upload.UploadResult:
    async def run() -> upload.UploadResult:
        return await upload.accept_upload(
            principal(tenant), "key-1", PATH, name, data, column_map_id, sheet
        )

    return anyio.run(run)


def spy_sniff(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    calls: list[bytes] = []
    real = sniff

    def spy(data: bytes) -> Any:
        calls.append(data)
        return real(data)

    monkeypatch.setattr(upload, "sniff", spy)
    return calls


# ---- 1-2: closed ----


def test_off_an_xlsx_reaches_the_csv_parser_unchanged(
    rec: Recorded, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = spy_sniff(monkeypatch)
    book = xlsx()
    result = accept(book)
    assert calls == []
    assert rec.parsed == [book]
    assert result.status == 422 and rec.stored == []


@pytest.mark.parametrize("value", ["off", "pilot"])
def test_off_or_unlisted_pilot_ignores_sheet_in_the_hash(
    rec: Recorded, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    switch(monkeypatch, value, pilot=str(OTHER))
    calls = spy_sniff(monkeypatch)
    accept(CSV, sheet="Sheet1", name="x.csv")
    assert rec.hashed == [upload.hashed_body(CSV, None)] == [CSV]
    assert calls == []
    assert rec.stored[0][1] == CSV


def test_hash_without_sheet_is_unchanged() -> None:
    map_id = uuid.uuid4()
    assert upload.hashed_body(CSV, None) == CSV
    assert upload.hashed_body(CSV, map_id) == CSV + b"\x00column_map_id=" + str(map_id).encode()
    assert upload.hashed_body(CSV, None, "S") == CSV + b"\x00sheet=S"


# ---- 3-8: open ----


@pytest.mark.parametrize(("value", "pilot"), [("on", ""), ("pilot", str(TENANT))])
def test_on_an_xlsx_is_stored_as_csv(
    rec: Recorded, monkeypatch: pytest.MonkeyPatch, value: str, pilot: str
) -> None:
    switch(monkeypatch, value, pilot)
    result = accept(xlsx(), name="x.xlsx")
    assert result.status == 202, result.body
    [(key, data, content_type)] = rec.stored
    assert key.endswith(".csv") and content_type == "text/csv"
    assert data == CSV
    assert rec.created[0]["filename"] == "x.xlsx"


def test_on_a_column_map_renames_the_converted_header(
    rec: Recorded, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch, "on")
    headers = ["sku", "name", "type"]
    renamer = apply_map(
        headers,
        [
            {"position": 1, "key": "seller_sku"},
            {"position": 2, "key": "product_name"},
            {"position": 3, "key": "category"},
        ],
    )

    async def confirmed(p: Principal, map_id: uuid.UUID) -> Any:
        return upload._ConfirmedMap(headers, renamer)

    monkeypatch.setattr(upload, "_confirmed_map", confirmed)
    own = [["SKU", "Name", "Type"], ["SKU-1", "Kurta", "kurta"]]
    result = accept(xlsx(own), column_map_id=uuid.uuid4())
    assert result.status == 202, result.body
    assert rec.stored[0][1] == b"SKU,Name,Type\r\nSKU-1,Kurta,kurta\r\n"


def _refusal(result: upload.UploadResult) -> tuple[str, str]:
    report = result.report
    assert result.status == 422 and report is not None
    [item] = report.errors
    return item.field, item.message


def test_on_an_ole_file_is_refused(rec: Recorded, monkeypatch: pytest.MonkeyPatch) -> None:
    switch(monkeypatch, "on")
    result = accept(OLE_MAGIC + b"\x00" * 512, name="x.xls")
    assert _refusal(result) == ("file.row", upload.OLE_MESSAGE)
    assert rec.stored == []


def test_on_a_csv_with_sheet_is_refused_at_request(
    rec: Recorded, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch, "on")
    result = accept(CSV, sheet="Sheet1", name="x.csv")
    assert _refusal(result) == (REQUEST_FIELD, upload.SHEET_ON_CSV)
    assert rec.stored == []


def test_on_a_csv_without_sheet_is_today_path(
    rec: Recorded, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch, "on")
    assert accept(CSV, name="x.csv").status == 202
    assert rec.stored[0][1] == CSV and rec.hashed == [CSV]


def test_on_an_unknown_sheet_is_refused_at_request(
    rec: Recorded, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch, "on")
    field_path, _ = _refusal(accept(xlsx(), sheet="Nope"))
    assert field_path == REQUEST_FIELD and rec.stored == []


def test_on_another_sheet_changes_the_hash(rec: Recorded, monkeypatch: pytest.MonkeyPatch) -> None:
    switch(monkeypatch, "on")
    book = Book(sheets=[Sheet("A", rows_xml(ROWS)), Sheet("B", rows_xml(ROWS))]).build()
    accept(book, sheet="A")
    accept(book, sheet="B")
    assert rec.hashed[0] != rec.hashed[1]
    assert rec.hashed[0] == upload.hashed_body(book, None, "A")


def test_on_parsing_runs_in_the_limiter(rec: Recorded, monkeypatch: pytest.MonkeyPatch) -> None:
    switch(monkeypatch, "on")
    limiters: list[object] = []
    real = anyio.to_thread.run_sync

    async def run_sync(fn: Callable[..., Any], *args: Any, limiter: Any = None) -> Any:
        limiters.append((getattr(fn, "__name__", fn), limiter))
        return await real(fn, *args, limiter=limiter)

    monkeypatch.setattr(anyio.to_thread, "run_sync", run_sync)
    accept(xlsx())
    assert ("xlsx_to_csv", upload._PARSE_LIMITER) in limiters


# ---- 9: one XLSX parse per tenant (B15) ----


def test_one_parse_per_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    """A held parse makes the tenant's second one 429; another tenant proceeds; the tenant is
    freed after its parse ends, and after a parse that raises."""
    gate = anyio.Event()
    entered = anyio.Event()
    outcome: dict[str, object] = {}

    def held(data: bytes, sheet: str | None) -> XlsxConverted:
        if data == b"hold":
            entered_set()
            anyio.from_thread.run(gate.wait)
        if data == b"boom":
            raise ImportFileError(file_report("bad"))
        return XlsxConverted(csv=b"a\r\n", sheets=["S"], sheet="S", row_count=0)

    def entered_set() -> None:
        anyio.from_thread.run_sync(entered.set)

    monkeypatch.setattr(upload, "xlsx_to_csv", held)

    async def run() -> None:
        async with anyio.create_task_group() as tg:

            async def first() -> None:
                outcome["first"] = await upload.convert_for_tenant(TENANT, b"hold", None)

            tg.start_soon(first)
            await entered.wait()
            with pytest.raises(LimitError) as busy:
                await upload.convert_for_tenant(TENANT, b"x", None)
            outcome["busy"] = busy.value.limit
            outcome["other"] = await upload.convert_for_tenant(OTHER, b"x", None)
            gate.set()
        outcome["after"] = await upload.convert_for_tenant(TENANT, b"x", None)
        with pytest.raises(ImportFileError):
            await upload.convert_for_tenant(TENANT, b"boom", None)
        outcome["after_raise"] = await upload.convert_for_tenant(TENANT, b"x", None)

    anyio.run(run)
    assert outcome["busy"] == upload.XLSX_PARSE_LIMIT
    assert isinstance(outcome["other"], XlsxConverted)
    assert isinstance(outcome["after"], XlsxConverted)
    assert isinstance(outcome["after_raise"], XlsxConverted)
    assert not upload._XLSX_BUSY


def test_busy_tenant_upload_stores_nothing(rec: Recorded, monkeypatch: pytest.MonkeyPatch) -> None:
    """The 429 is raised before `idempotent` stores anything under the key."""
    switch(monkeypatch, "on")
    stored: list[bytes] = []

    async def idempotent(*args: Any) -> tuple[int, dict[str, Any]]:
        stored.append(args[4])
        return 422, {}

    monkeypatch.setattr(upload, "idempotent", idempotent)
    upload._XLSX_BUSY.add(TENANT)
    try:
        with pytest.raises(LimitError):
            accept(xlsx())
    finally:
        upload._XLSX_BUSY.discard(TENANT)
    assert stored == [] and rec.stored == []
