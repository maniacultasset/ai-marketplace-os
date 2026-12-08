"""v2-2 T23 (AC6; D16; Week 1 slice): every bulk route and the driver read the one V2 switch
`LISTING_HEALTH_ENABLED` through `v2_feature_on`, with the caller's tenant (the driver: the job
row's). While it is off for the tenant each route answers 501 `NOT_IMPLEMENTED` before any
service, unit of work or repository runs, and `products_bulk` never sniffs or converts an XLSX.
`pilot` opens it only for a listed tenant; the value `off` (a truthy string) keeps it closed. The
role check still runs first (a reviewer is 403, not 501)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from app.api.v1 import deps
from app.core.config import get_settings
from app.core.rbac import Principal
from app.services.bulk_draft import driver, read, resume
from app.services.bulk_draft import request as draft_request
from app.services.imports import sheet_read, upload
from app.workers.errors import JobFailed
from app.workers.registry import JobContext
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.enums import JobKind
from tests.api_requests import BEARER, PREFIX
from tests.support.fake_auth import FAKE_TENANT, FAKE_USER
from tests.support.xlsx_books import Book

OTHER = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"
ID = "0b1c2d3e-0000-4000-8000-00000000abcd"
KEY = {"Idempotency-Key": "switch-test-0001"}
XLSX = Book().build()
ROUTES: dict[str, tuple[str, str, dict[str, Any]]] = {
    "imports_draft": ("POST", f"/imports/{ID}/draft", {"json": {"marketplaces": ["amazon"]}}),
    "listings_generate_batch": (
        "POST",
        "/listings/generate/batch",
        {"json": {"product_ids": [ID], "marketplaces": ["amazon"]}},
    ),
    "batches_get": ("GET", f"/batches/{ID}", {}),
    # Week 1 item 5: the failed-rows report, its CSV and "retry failed only"
    "batches_failed_items": ("GET", f"/batches/{ID}/failed-items", {}),
    "batches_failed_items_csv": ("GET", f"/batches/{ID}/failed-items.csv", {}),
    "batches_retry_failed": ("POST", f"/batches/{ID}/retry-failed", {}),
    "imports_sheet_read": (
        "POST",
        "/imports/sheet-read",
        {"files": {"file": ("x.xlsx", XLSX, "application/octet-stream")}},
    ),
}


@pytest.fixture
def reached(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every service behind the four routes, and the XLSX steps of `products_bulk`, recorded."""
    seen: list[str] = []

    def spy(name: str, result: Any = None) -> Callable[..., Any]:
        async def fake(*args: Any, **kwargs: Any) -> Any:
            seen.append(name)
            if result is None:
                raise AssertionError(f"{name} reached")
            return result

        return fake

    accepted = {
        "batch_id": ID, "job_id": ID, "item_count": 1, "poll_url": "/p", "batch_url": "/b",
    }  # fmt: skip
    monkeypatch.setattr(draft_request, "accept_import_draft", spy("imports_draft", accepted))
    monkeypatch.setattr(draft_request, "accept_selection_draft", spy("batch", accepted))
    monkeypatch.setattr(read, "read_batch", spy("batches_get"))
    monkeypatch.setattr(read, "failed_page", spy("batches_failed_items"))
    monkeypatch.setattr(read, "failed_csv", spy("batches_failed_items_csv"))
    monkeypatch.setattr(resume, "accept_retry_failed", spy("batches_retry_failed", accepted))
    monkeypatch.setattr(sheet_read, "read_sheet", spy("sheet_read"))

    def sniff(data: bytes) -> Any:
        seen.append("sniff")
        raise AssertionError("sniff reached")

    monkeypatch.setattr(upload, "sniff", sniff)
    monkeypatch.setattr(upload, "convert_for_tenant", spy("convert"))
    return seen


@pytest.fixture
def client(
    make_app: Callable[[], FastAPI], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., TestClient]]:
    def factory(role: str = "owner", **env: str) -> TestClient:
        for key in ("LISTING_HEALTH_ENABLED", "V2_PILOT_TENANT_IDS"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        app = make_app()

        async def principal() -> Principal:
            return Principal(FAKE_USER, FAKE_TENANT, role, "u@fabrica.example", "jti")  # type: ignore[arg-type]

        app.dependency_overrides[deps.get_current_principal] = principal
        return TestClient(app, raise_server_exceptions=False)

    yield factory
    get_settings.cache_clear()


def send(client: TestClient, op: str) -> Any:
    method, path, kwargs = ROUTES[op]
    headers = {**BEARER, **(KEY if method == "POST" and op != "imports_sheet_read" else {})}
    return client.request(method, PREFIX + path, headers=headers, **kwargs)


def is_501(response: Any, op: str) -> None:
    assert response.status_code == 501, response.text
    error = response.json()["error"]
    assert error["type"] == "NOT_IMPLEMENTED" and op in error["message"]


OFF_ENVS = [
    {},
    {"LISTING_HEALTH_ENABLED": "off"},
    {"LISTING_HEALTH_ENABLED": "pilot"},
    {"LISTING_HEALTH_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": OTHER},
]


@pytest.mark.parametrize("env", OFF_ENVS, ids=["default", "off", "pilot_empty", "pilot_other"])
@pytest.mark.parametrize("op", list(ROUTES))
def test_closed_switch_is_501_before_any_service(
    client: Callable[..., TestClient], reached: list[str], op: str, env: dict[str, str]
) -> None:
    is_501(send(client(**env), op), op)
    assert reached == []


@pytest.mark.parametrize("op", ["imports_draft", "listings_generate_batch", "batches_retry_failed"])
def test_listed_pilot_tenant_is_served(
    client: Callable[..., TestClient], reached: list[str], op: str
) -> None:
    on = client(LISTING_HEALTH_ENABLED="pilot", V2_PILOT_TENANT_IDS=str(FAKE_TENANT))
    response = send(on, op)
    assert response.status_code == 202, response.text
    assert len(reached) == 1


@pytest.mark.parametrize("env", OFF_ENVS[:2], ids=["default", "off"])
def test_products_bulk_never_sniffs_while_closed(
    client: Callable[..., TestClient],
    reached: list[str],
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str],
) -> None:
    """The closed path is today's CSV path: the peek passes, the file is parsed as CSV (and
    refused: an XLSX is not UTF-8 CSV), and the sniff and the converter never run."""
    parsed: list[bytes] = []
    stored: list[int] = []

    async def peek(*args: Any) -> None:
        return None

    async def idempotent(p: Any, key: str, method: str, path: str, h: bytes, handler: Any) -> Any:
        status, body = await handler(object())
        stored.append(status)
        return status, body

    real_problem = upload._file_problem

    def file_problem(data: bytes, column_map: Any = None) -> Any:
        parsed.append(data)
        return real_problem(data, column_map)

    monkeypatch.setattr(upload, "_peek_and_precheck", peek)
    monkeypatch.setattr(upload, "idempotent", idempotent)
    monkeypatch.setattr(upload, "_file_problem", file_problem)
    response = client(**env).post(
        f"{PREFIX}/products/bulk",
        headers={**BEARER, **KEY},
        files={"file": ("x.xlsx", XLSX, "application/octet-stream")},
        data={"sheet": "Sheet1"},
    )
    assert response.status_code == 422, response.text
    assert response.json()["error"]["type"] == "IMPORT_FAILED"
    assert parsed == [XLSX] and stored == [422]
    assert "sniff" not in reached and "convert" not in reached


@pytest.mark.parametrize("op", ["imports_draft", "listings_generate_batch", "batches_retry_failed"])
def test_rbac_runs_before_the_switch(
    client: Callable[..., TestClient], reached: list[str], op: str
) -> None:
    response = send(client(role="reviewer"), op)
    assert response.status_code == 403
    assert response.json()["error"]["type"] == "PERMISSION_DENIED"


def test_capability_follows_the_switch(client: Callable[..., TestClient]) -> None:
    from app.core.flags import v2_feature_on

    for env, expected in (({}, False), ({"LISTING_HEALTH_ENABLED": "on"}, True)):
        client(**env)
        assert v2_feature_on("LISTING_HEALTH_ENABLED", FAKE_TENANT, get_settings()) is expected


async def test_driver_of_a_tenant_off_the_pilot_stops_before_any_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batch = uuid.uuid4()
    job = SimpleNamespace(
        entity_type="import_draft", entity_id=batch, tenant_id=FAKE_TENANT, created_by=FAKE_USER
    )

    class _Jobs:
        async def get_by_id(self, _id: Any) -> Any:
            return job

    @asynccontextmanager
    async def uow(*_: Any, **__: Any) -> Any:
        yield SimpleNamespace(job_runs=_Jobs())

    async def no_actor(*_: Any) -> Any:
        raise AssertionError("the actor is read after the switch")

    monkeypatch.setattr(driver, "tenant_uow", uow)
    monkeypatch.setattr(driver, "actor_for", no_actor)
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "pilot")
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", OTHER)
    get_settings.cache_clear()
    try:
        ctx = JobContext(
            uuid.uuid4(), FAKE_TENANT, JobKind.BULK_IMPORT, "req",
            {"op": "import_draft", "batch_id": str(batch), "marketplaces": ["amazon"]},
        )  # fmt: skip
        with pytest.raises(JobFailed) as caught:
            await driver.run_draft(ctx)
        assert caught.value.report.error_code is not None
        assert caught.value.report.error_code.value == "NOT_IMPLEMENTED"
    finally:
        get_settings.cache_clear()
