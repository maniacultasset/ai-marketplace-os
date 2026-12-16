"""v2-5 W2-B T42 (AC17; CD14; guard-must-fail): `LISTING_HEALTH_ADOPT_ENABLED` with
`LISTING_HEALTH_ENABLED`.

Bring into Kuinn answers 501 `NOT_IMPLEMENTED` unless both are on for the caller's tenant, decided
only by `v2_feature_on` (the string `off` is truthy): on, pilot listed, pilot unlisted, off, the
health switch on with adopt off, the health switch off with adopt on. Only the adopt route reads
the adopt switch (and the tenant capability, which shows it). The 201/200 paths are the DB case
matrix (`tests/integration/test_listing_health_snapshots_adopt_api.py`)."""

from __future__ import annotations

import ast
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import BEARER, PREFIX
from tests.support.fake_auth import FAKE_TENANT

APP = Path(__file__).resolve().parents[2] / "app"
SNAPSHOT = "0b1c2d3e-0000-4000-8000-00000000e001"
URL = f"{PREFIX}/listing-health/snapshots/{SNAPSHOT}/adopt"
OTHER_TENANT = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"
OP = "listing_health_snapshots_adopt"
NAMES = ("LISTING_HEALTH_ADOPT_ENABLED", "LISTING_HEALTH_ENABLED", "V2_PILOT_TENANT_IDS")

# (env, open for FAKE_TENANT)
MATRIX: list[tuple[dict[str, str], bool]] = [
    ({"LISTING_HEALTH_ADOPT_ENABLED": "on", "LISTING_HEALTH_ENABLED": "on"}, True),
    (
        {
            "LISTING_HEALTH_ADOPT_ENABLED": "pilot",
            "LISTING_HEALTH_ENABLED": "pilot",
            "V2_PILOT_TENANT_IDS": str(FAKE_TENANT),
        },
        True,
    ),
    (
        {
            "LISTING_HEALTH_ADOPT_ENABLED": "pilot",
            "LISTING_HEALTH_ENABLED": "on",
            "V2_PILOT_TENANT_IDS": OTHER_TENANT,
        },
        False,
    ),
    ({"LISTING_HEALTH_ADOPT_ENABLED": "off", "LISTING_HEALTH_ENABLED": "on"}, False),
    ({"LISTING_HEALTH_ADOPT_ENABLED": "false", "LISTING_HEALTH_ENABLED": "on"}, False),
    ({"LISTING_HEALTH_ENABLED": "on"}, False),  # adopt unset (off), health on
    ({"LISTING_HEALTH_ADOPT_ENABLED": "on", "LISTING_HEALTH_ENABLED": "off"}, False),
    ({"LISTING_HEALTH_ADOPT_ENABLED": "on"}, False),  # the health switch unset (off)
    ({}, False),
]
IDS = [
    "on",
    "pilot_listed",
    "pilot_unlisted",
    "off",
    "false",
    "adopt_unset",
    "health_off",
    "only_adopt",
    "unset",
]


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[dict[str, str]], None]]:
    def apply(values: dict[str, str]) -> None:
        for name in NAMES:
            monkeypatch.delenv(name, raising=False)
        for name, value in values.items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()

    yield apply
    get_settings.cache_clear()


def _open(tenant: uuid.UUID) -> bool:
    s = get_settings()
    return v2_feature_on("LISTING_HEALTH_ENABLED", tenant, s) and v2_feature_on(
        "LISTING_HEALTH_ADOPT_ENABLED", tenant, s
    )


@pytest.mark.parametrize(("values", "open_"), MATRIX, ids=IDS)
def test_the_route_switch_matrix(
    make_app: Callable[[], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    env: Callable[[dict[str, str]], None],
    values: dict[str, str],
    open_: bool,
) -> None:
    from app.services import health_adopt as adopt

    started: list[Any] = []

    async def accept(principal: Any, key: str, path: str, snapshot_id: Any) -> Any:
        started.append(snapshot_id)
        ids = {name: str(uuid.uuid4()) for name in ("product_id", "listing_id", "version")}
        return 201, {
            "product_id": ids["product_id"],
            "listing_id": ids["listing_id"],
            "listing_version_id": ids["version"],
            "created": True,
        }

    monkeypatch.setattr(adopt, "accept_adopt", accept)
    env(values)
    assert _open(FAKE_TENANT) is open_
    if values.get("V2_PILOT_TENANT_IDS") == str(FAKE_TENANT):
        assert _open(uuid.UUID(OTHER_TENANT)) is False  # the pilot names one tenant
    client = TestClient(make_app(), raise_server_exceptions=False)
    response = client.post(URL, headers={**BEARER, "Idempotency-Key": "k-adopt-0001"})
    if open_:
        assert response.status_code == 201, response.text
        assert response.json()["created"] is True
        assert started == [uuid.UUID(SNAPSHOT)]
    else:
        assert response.status_code == 501, response.text
        error = response.json()["error"]
        assert error["type"] == ErrorCode.NOT_IMPLEMENTED.value and OP in error["message"]
        assert started == []  # nothing ran: zero rows


def test_a_replay_answers_200_with_created_false(
    make_app: Callable[[], FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    env: Callable[[dict[str, str]], None],
) -> None:
    from app.services import health_adopt as adopt

    async def accept(*_a: Any) -> Any:
        ids = [str(uuid.uuid4()) for _ in range(3)]
        return 200, {
            "product_id": ids[0],
            "listing_id": ids[1],
            "listing_version_id": ids[2],
            "created": False,
        }

    monkeypatch.setattr(adopt, "accept_adopt", accept)
    env({"LISTING_HEALTH_ADOPT_ENABLED": "on", "LISTING_HEALTH_ENABLED": "on"})
    client = TestClient(make_app(), raise_server_exceptions=False)
    response = client.post(URL, headers={**BEARER, "Idempotency-Key": "k-adopt-0002"})
    assert response.status_code == 200 and response.json()["created"] is False


def test_401_without_auth(make_app: Callable[[], FastAPI], env: Callable[..., None]) -> None:
    env({"LISTING_HEALTH_ADOPT_ENABLED": "on", "LISTING_HEALTH_ENABLED": "on"})
    client = TestClient(make_app(), raise_server_exceptions=False)
    assert client.post(URL, headers={"Idempotency-Key": "k-adopt-0003"}).status_code == 401


def test_the_switch_is_read_only_through_v2_feature_on() -> None:
    source = (APP / "api/v1/routers/listing_health.py").read_text(encoding="utf-8")
    assert "listing_health_adopt_enabled" not in source
    tree = ast.parse(source)
    asked = {
        node.args[0].id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "v2_feature_on"
        and isinstance(node.args[0], ast.Name)
    }
    assert {"ADOPT_FLAG", "FLAG"} <= asked


def _reads(path: Path) -> bool:
    """The module names the switch in code: the exact env name as a string, or the setting
    as an attribute or keyword (comments and docstrings do not count)."""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Constant) and node.value == "LISTING_HEALTH_ADOPT_ENABLED":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "listing_health_adopt_enabled":
            return True
        if isinstance(node, ast.keyword) and node.arg == "listing_health_adopt_enabled":
            return True
    return False


def test_no_other_app_path_reads_the_adopt_switch() -> None:
    """CD14: the adopt route and the tenant capability that shows it are the only readers (the
    settings and the switch list name it); the patch-only rule of an adopted listing reads no
    switch."""
    readers = sorted(str(p.relative_to(APP)) for p in APP.rglob("*.py") if _reads(p))
    assert readers == [
        "api/v1/routers/listing_health.py",
        "api/v1/routers/tenants.py",
        "core/flags.py",
    ]


def test_a_truthy_read_would_let_off_through(env: Callable[[dict[str, str]], None]) -> None:
    """Guard-must-fail: the setting itself is the string `off`, which is truthy."""
    env({"LISTING_HEALTH_ADOPT_ENABLED": "off", "LISTING_HEALTH_ENABLED": "on"})
    assert bool(get_settings().listing_health_adopt_enabled) is True
    assert _open(FAKE_TENANT) is False
