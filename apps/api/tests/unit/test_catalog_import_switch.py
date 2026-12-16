"""v2-1 T36 (AC15; guard-must-fail): `CATALOG_IMPORT_ENABLED` with `LISTING_HEALTH_ENABLED`.

The route answers 501 `NOT_IMPLEMENTED` unless both are on for the caller's tenant, and the job
stops (`switch_off`) unless both are on for the job's tenant, at start and before every batch
(`test_catalog_import_job.py`). Both are decided only by `v2_feature_on` (the string `off` is
truthy): on, pilot listed, pilot unlisted, off, the health switch off. The 202 paths are the DB
case matrix (`tests/integration/test_listing_health_catalog_imports_create_api.py`)."""

from __future__ import annotations

import ast
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from app.core.config import get_settings
from app.workers import catalog_import
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import BEARER, PREFIX
from tests.support.fake_auth import FAKE_TENANT

APP = Path(__file__).resolve().parents[2] / "app"
URL = f"{PREFIX}/listing-health/catalog-imports"
BODY = {"marketplace_account_id": "0b1c2d3e-0000-4000-8000-00000000d001"}
OTHER_TENANT = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"
OP = "listing_health_catalog_imports_create"

# (env, open for FAKE_TENANT)
MATRIX: list[tuple[dict[str, str], bool]] = [
    ({"CATALOG_IMPORT_ENABLED": "on", "LISTING_HEALTH_ENABLED": "on"}, True),
    (
        {
            "CATALOG_IMPORT_ENABLED": "pilot",
            "LISTING_HEALTH_ENABLED": "pilot",
            "V2_PILOT_TENANT_IDS": str(FAKE_TENANT),
        },
        True,
    ),
    (
        {
            "CATALOG_IMPORT_ENABLED": "pilot",
            "LISTING_HEALTH_ENABLED": "on",
            "V2_PILOT_TENANT_IDS": OTHER_TENANT,
        },
        False,
    ),
    ({"CATALOG_IMPORT_ENABLED": "off", "LISTING_HEALTH_ENABLED": "on"}, False),
    ({"CATALOG_IMPORT_ENABLED": "false", "LISTING_HEALTH_ENABLED": "on"}, False),
    ({"CATALOG_IMPORT_ENABLED": "on", "LISTING_HEALTH_ENABLED": "off"}, False),
    ({"CATALOG_IMPORT_ENABLED": "on"}, False),  # the health switch unset (off)
    ({}, False),
]
IDS = ["on", "pilot_listed", "pilot_unlisted", "off", "false", "health_off", "only_import", "unset"]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[dict[str, str]], None]]:
    def apply(values: dict[str, str]) -> None:
        for name in ("CATALOG_IMPORT_ENABLED", "LISTING_HEALTH_ENABLED", "V2_PILOT_TENANT_IDS"):
            monkeypatch.delenv(name, raising=False)
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()

    yield apply
    get_settings.cache_clear()


@pytest.mark.parametrize(("values", "open_"), MATRIX, ids=IDS)
def test_the_job_switch_matrix(
    env: Callable[[dict[str, str]], None], values: dict[str, str], open_: bool
) -> None:
    env(values)
    assert catalog_import.catalog_import_on(FAKE_TENANT) is open_
    if values.get("V2_PILOT_TENANT_IDS") == str(FAKE_TENANT):
        # the pilot names one tenant: every other tenant stays closed
        assert catalog_import.catalog_import_on(uuid.UUID(OTHER_TENANT)) is False


@pytest.mark.parametrize(("values", "open_"), MATRIX, ids=IDS)
def test_the_route_switch_matrix(
    make_app: Callable[[], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    env: Callable[[dict[str, str]], None],
    values: dict[str, str],
    open_: bool,
) -> None:
    from app.services import catalog_imports

    started: list[Any] = []

    async def start(principal: Any, account_id: Any, *_a: Any) -> tuple[int, dict[str, Any]]:
        started.append(account_id)
        job = str(uuid.uuid4())
        return 202, {"job_id": job, "status": "queued", "poll_url": f"/api/v1/jobs/{job}"}

    monkeypatch.setattr(catalog_imports, "start_catalog_import", start)
    env(values)
    client = TestClient(make_app(), raise_server_exceptions=False)
    headers = {**BEARER, "Idempotency-Key": "k-catalog-import-0001"}
    response = client.post(URL, headers=headers, json=BODY)
    if open_:
        assert response.status_code == 202, response.text
        assert started == [uuid.UUID(BODY["marketplace_account_id"])]
    else:
        assert response.status_code == 501, response.text
        error = response.json()["error"]
        assert error["type"] == ErrorCode.NOT_IMPLEMENTED.value and OP in error["message"]
        assert started == []  # no job, no audit: the service never ran


def test_401_without_auth(make_app: Callable[[], FastAPI], env: Callable[..., None]) -> None:
    env({"CATALOG_IMPORT_ENABLED": "on", "LISTING_HEALTH_ENABLED": "on"})
    client = TestClient(make_app(), raise_server_exceptions=False)
    assert client.post(URL, json=BODY).status_code == 401


@pytest.mark.parametrize("path", ["api/v1/routers/listing_health.py", "workers/catalog_import.py"])
def test_switches_read_only_through_v2_feature_on(path: str) -> None:
    source = (APP / path).read_text(encoding="utf-8")
    assert "catalog_import_enabled" not in source and "listing_health_enabled" not in source
    tree = ast.parse(source)
    asked = {
        node.args[0].value if isinstance(node.args[0], ast.Constant) else node.args[0].id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "v2_feature_on"
        and isinstance(node.args[0], ast.Constant | ast.Name)
    }
    assert asked >= ({"CATALOG_IMPORT_ENABLED", "LISTING_HEALTH_ENABLED"} if "workers" in path
                     else {"CATALOG_FLAG", "FLAG"})  # fmt: skip


def test_a_truthy_read_would_let_off_through(env: Callable[[dict[str, str]], None]) -> None:
    """Guard-must-fail: the setting itself is the string `off`, which is truthy."""
    env({"CATALOG_IMPORT_ENABLED": "off", "LISTING_HEALTH_ENABLED": "on"})
    assert bool(get_settings().catalog_import_enabled) is True
    assert catalog_import.catalog_import_on(FAKE_TENANT) is False
