"""v2-3 T20, T21 (AC7, AC8; pilot guard): the three scan ops answer 501 `NOT_IMPLEMENTED` while
Listing Health is off for the caller's tenant, decided only by `v2_feature_on`: the default, the
values `off` and `false`, and `pilot` without the caller's tenant on the list all stay closed (the
string `off` is truthy, so a truthiness read would open them). Auth and the role check come first.
The 200/202 paths are the DB case matrix (`tests/integration/test_listing_health_scans_api.py`).

v2-0 T25a served a fixture report here; the router no longer reads it. The fixture copy stays
only as the OpenAPI example of the read (`app/api/v1/examples.py`), still equal to the
contract's golden report."""

from __future__ import annotations

import ast
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from app.api.v1.health_stub import FIXTURE
from app.core.config import get_settings
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import BEARER, PREFIX
from tests.support.fake_auth import FAKE_TENANT

APP = Path(__file__).resolve().parents[2] / "app"
SCHEMA_FIXTURE = Path(__file__).resolve().parents[4] / "packages/schemas/fixtures/HealthReport.json"
SCAN = "0b1c2d3e-0000-4000-8000-00000000c001"
OTHER_TENANT = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"
CALLS: list[tuple[str, str, str, dict[str, Any] | None]] = [
    ("listing_health_scans_get", "GET", f"{PREFIX}/listing-health/scans/{SCAN}", None),
    ("listing_health_scans_list", "GET", f"{PREFIX}/listing-health/scans", None),
    (
        "listing_health_scans_create",
        "POST",
        f"{PREFIX}/listing-health/scans",
        {"targets": [{"snapshot_id": SCAN}]},
    ),
]


@pytest.fixture
def client(
    make_app: Callable[[], FastAPI], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., TestClient]]:
    """`client(**env)`: a fresh app with the fake auth (tenant FAKE_TENANT) under `env`."""

    def factory(**env: str) -> TestClient:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        return TestClient(make_app(), raise_server_exceptions=False)

    yield factory
    get_settings.cache_clear()


def _send(app: TestClient, method: str, url: str, body: dict[str, Any] | None) -> Any:
    headers = {**BEARER, "Idempotency-Key": "k-gate-0001"} if method == "POST" else BEARER
    return app.request(method, url, headers=headers, json=body)


def _501(response: Any, op_id: str) -> None:
    assert response.status_code == 501, response.text
    error = response.json()["error"]
    assert error["type"] == ErrorCode.NOT_IMPLEMENTED.value
    assert op_id in error["message"]


@pytest.mark.parametrize(("op_id", "method", "url", "body"), CALLS)
def test_off_by_default_is_501(
    client: Callable[..., TestClient], op_id: str, method: str, url: str, body: Any
) -> None:
    _501(_send(client(), method, url, body), op_id)


@pytest.mark.parametrize("value", ["off", "false", "pilot", "OFF"])
@pytest.mark.parametrize(("op_id", "method", "url", "body"), CALLS)
def test_closed_values_never_open_it(
    client: Callable[..., TestClient], op_id: str, method: str, url: str, body: Any, value: str
) -> None:
    _501(_send(client(LISTING_HEALTH_ENABLED=value), method, url, body), op_id)


@pytest.mark.parametrize(("op_id", "method", "url", "body"), CALLS)
def test_pilot_without_the_callers_tenant_is_501(
    client: Callable[..., TestClient], op_id: str, method: str, url: str, body: Any
) -> None:
    app = client(LISTING_HEALTH_ENABLED="pilot", V2_PILOT_TENANT_IDS=OTHER_TENANT)
    _501(_send(app, method, url, body), op_id)
    assert str(FAKE_TENANT) != OTHER_TENANT


@pytest.mark.parametrize(("op_id", "method", "url", "body"), CALLS)
def test_401_without_auth(
    client: Callable[..., TestClient], op_id: str, method: str, url: str, body: Any
) -> None:
    response = client(LISTING_HEALTH_ENABLED="on").request(method, url, json=body)
    assert response.status_code == 401


def test_fixture_copy_equals_the_contract_fixture() -> None:
    copy = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert copy == json.loads(SCHEMA_FIXTURE.read_text(encoding="utf-8"))


def test_router_reads_the_switch_only_through_v2_feature_on() -> None:
    source = (APP / "api/v1/routers/listing_health.py").read_text(encoding="utf-8")
    assert "listing_health_enabled" not in source
    tree = ast.parse(source)
    imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not any(m.startswith(("mkos_pipeline", "app.workers", "app.db")) for m in imported)
    assert "app.api.v1.health_stub" not in imported
