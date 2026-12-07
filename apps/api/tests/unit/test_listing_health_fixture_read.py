"""v2-0 T25a (AC16; M1-02; CODE-PLAN B11 option a): `GET /listing-health/scans/{scan_id}`.

While Listing Health is on for the caller's tenant (through `v2_feature_on`), it answers the
fixture report under the asked id; while it is off, 501 `NOT_IMPLEMENTED`, as a stub. It reads no
table and reaches neither the pipeline nor the workers. The real-auth case matrix is
`tests/integration/test_listing_health_scans_get_api.py`.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from app.api.v1 import deps
from app.api.v1.health_stub import FIXTURE
from app.api.v1.schemas.listing_health import HealthScanOut
from app.core.config import get_settings
from app.core.rbac import Principal
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import BEARER, PREFIX
from tests.support.fake_auth import FAKE_TENANT, FAKE_USER

APP = Path(__file__).resolve().parents[2] / "app"
SCHEMA_FIXTURE = Path(__file__).resolve().parents[4] / "packages/schemas/fixtures/HealthReport.json"
SCAN = "0b1c2d3e-0000-4000-8000-00000000c001"
URL = f"{PREFIX}/listing-health/scans/{SCAN}"
OTHER_TENANT = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"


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


def _501(response: object) -> None:
    assert response.status_code == 501, response.text  # type: ignore[attr-defined]
    error = response.json()["error"]  # type: ignore[attr-defined]
    assert error["type"] == ErrorCode.NOT_IMPLEMENTED.value
    assert "listing_health_scans_get" in error["message"]


def test_off_by_default_is_501(client: Callable[..., TestClient]) -> None:
    _501(client().get(URL, headers=BEARER))


def test_on_answers_the_fixture_report(client: Callable[..., TestClient]) -> None:
    response = client(LISTING_HEALTH_ENABLED="on").get(URL, headers=BEARER)
    assert response.status_code == 200, response.text
    body = response.json()
    scan = HealthScanOut.model_validate(body)
    assert str(scan.id) == SCAN and scan.status == "succeeded"
    golden = json.loads(SCHEMA_FIXTURE.read_text(encoding="utf-8"))
    assert "agent_runs" not in body["report"]
    assert body["report"] == {k: v for k, v in golden.items() if k != "agent_runs"}
    assert (body["score"], body["band"]) == (golden["score"], golden["band"])
    assert body["created_at"] == body["finished_at"]


def test_pilot_opens_it_only_for_a_listed_tenant(client: Callable[..., TestClient]) -> None:
    listed = client(LISTING_HEALTH_ENABLED="pilot", V2_PILOT_TENANT_IDS=str(FAKE_TENANT))
    assert listed.get(URL, headers=BEARER).status_code == 200
    other = client(LISTING_HEALTH_ENABLED="pilot", V2_PILOT_TENANT_IDS=OTHER_TENANT)
    _501(other.get(URL, headers=BEARER))


@pytest.mark.parametrize("value", ["off", "false", "pilot"])
def test_off_values_never_open_it(client: Callable[..., TestClient], value: str) -> None:
    # the string "off" is truthy: only v2_feature_on decides; pilot with no list is off
    _501(client(LISTING_HEALTH_ENABLED=value).get(URL, headers=BEARER))


def test_401_without_auth(client: Callable[..., TestClient]) -> None:
    response = client(LISTING_HEALTH_ENABLED="on").get(URL)
    assert response.status_code == 401
    assert response.json()["error"]["type"] == ErrorCode.UNAUTHENTICATED.value


def test_403_without_tenant_read(client: Callable[..., TestClient]) -> None:
    async def no_role() -> Principal:
        return Principal(FAKE_USER, FAKE_TENANT, "ghost", "ghost@fabrica.example", "jti")  # type: ignore[arg-type]

    app_client = client(LISTING_HEALTH_ENABLED="on")
    app_client.app.dependency_overrides[deps.get_current_principal] = no_role  # type: ignore[attr-defined]
    response = app_client.get(URL, headers=BEARER)
    assert response.status_code == 403
    assert response.json()["error"]["type"] == ErrorCode.PERMISSION_DENIED.value


def test_bad_scan_id_is_422(client: Callable[..., TestClient]) -> None:
    response = client(LISTING_HEALTH_ENABLED="on").get(
        f"{PREFIX}/listing-health/scans/not-a-uuid", headers=BEARER
    )
    assert response.status_code == 422


def test_fixture_copy_equals_the_contract_fixture() -> None:
    copy = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert copy == json.loads(SCHEMA_FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("module", ["api/v1/routers/listing_health.py", "api/v1/health_stub.py"])
def test_reads_no_pipeline_worker_or_table(module: str) -> None:
    tree = ast.parse((APP / module).read_text(encoding="utf-8"))
    imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
    }
    for name in imported:
        assert not name.startswith(("mkos_pipeline", "app.workers", "app.db", "app.repositories"))
        assert not name.startswith("app.services"), name
