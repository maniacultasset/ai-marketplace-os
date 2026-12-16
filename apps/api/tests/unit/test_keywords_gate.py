"""v2-6 (Week 2; AC11, AC20; guard-must-fail): every keyword op answers 501 `NOT_IMPLEMENTED` unless
`KEYWORDS_ENABLED` and `LISTING_HEALTH_ENABLED` are both on for the caller's tenant, decided only
by `v2_feature_on` (a pilot without the caller's tenant, `off` or `false` stays closed; one switch
on alone stays closed). Auth comes first. The 200 paths are the DB case matrix
(`tests/integration/test_keywords_listing_api.py`)."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from app.core.config import get_settings
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import BEARER, PREFIX
from tests.support.fake_auth import FAKE_TENANT

APP = Path(__file__).resolve().parents[2] / "app"
LISTING = "0b1c2d3e-0000-4000-8000-00000000c001"
OTHER_TENANT = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"
APPLY = {
    "keyword_set_id": "0b1c2d3e-0000-4000-8000-00000000c002",
    "based_on_version_id": "0b1c2d3e-0000-4000-8000-00000000c003",
    "terms": ["linen shirt"],
}
CALLS: list[tuple[str, str, str, dict[str, Any] | None]] = [
    ("keywords_listing_get", "GET", f"{PREFIX}/keywords/listings/{LISTING}", None),
    ("keywords_listing_apply", "POST", f"{PREFIX}/keywords/listings/{LISTING}/apply", APPLY),
]


@pytest.fixture
def client(
    make_app: Callable[[], FastAPI], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., TestClient]]:
    def factory(**env: str) -> TestClient:
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        return TestClient(make_app(), raise_server_exceptions=False)

    yield factory
    get_settings.cache_clear()


def _send(app: TestClient, method: str, url: str, body: dict[str, Any] | None) -> Any:
    headers = {**BEARER, "Idempotency-Key": "k-keywords-0001"} if method == "POST" else BEARER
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


@pytest.mark.parametrize(
    "env",
    [
        {"KEYWORDS_ENABLED": "on"},  # keywords alone
        {"LISTING_HEALTH_ENABLED": "on"},  # health alone
        {"KEYWORDS_ENABLED": "off", "LISTING_HEALTH_ENABLED": "on"},
        {"KEYWORDS_ENABLED": "false", "LISTING_HEALTH_ENABLED": "on"},
        {"KEYWORDS_ENABLED": "on", "LISTING_HEALTH_ENABLED": "off"},
        {
            "KEYWORDS_ENABLED": "pilot",
            "LISTING_HEALTH_ENABLED": "on",
            "V2_PILOT_TENANT_IDS": OTHER_TENANT,
        },
        {
            "KEYWORDS_ENABLED": "on",
            "LISTING_HEALTH_ENABLED": "pilot",
            "V2_PILOT_TENANT_IDS": OTHER_TENANT,
        },
    ],
)
@pytest.mark.parametrize(("op_id", "method", "url", "body"), CALLS)
def test_both_switches_or_501(
    client: Callable[..., TestClient],
    op_id: str,
    method: str,
    url: str,
    body: Any,
    env: dict[str, str],
) -> None:
    _501(_send(client(**env), method, url, body), op_id)
    assert str(FAKE_TENANT) != OTHER_TENANT


@pytest.mark.parametrize(
    "env",
    [
        {"KEYWORDS_ENABLED": "on", "LISTING_HEALTH_ENABLED": "on"},
        {"KEYWORDS_ENABLED": "pilot", "LISTING_HEALTH_ENABLED": "pilot"},
    ],
    ids=["on", "pilot_with_the_callers_tenant"],
)
@pytest.mark.parametrize(("op_id", "method", "url", "body"), CALLS)
def test_both_switches_on_for_the_tenant_open_the_route(
    client: Callable[..., TestClient],
    monkeypatch: pytest.MonkeyPatch,
    op_id: str,
    method: str,
    url: str,
    body: Any,
    env: dict[str, str],
) -> None:
    # guard-must-fail: a gate that always answers 501 passes every case above, never this one
    from app.services.market_data import keywords

    async def got(_principal: Any, listing_id: Any) -> dict[str, Any]:
        return {"listing_id": listing_id, "keyword_set": None}

    async def applied(_principal: Any, *_a: Any, **_k: Any) -> dict[str, Any]:
        return {"listing_id": LISTING, "version_id": APPLY["based_on_version_id"]}

    monkeypatch.setattr(keywords, "keywords_get", got)
    monkeypatch.setattr(keywords, "keywords_apply", applied)
    pilot = {"V2_PILOT_TENANT_IDS": str(FAKE_TENANT)}
    response = _send(client(**env, **pilot), method, url, body)
    assert response.status_code == 200, (op_id, response.text)


@pytest.mark.parametrize(("op_id", "method", "url", "body"), CALLS)
def test_401_without_auth(
    client: Callable[..., TestClient], op_id: str, method: str, url: str, body: Any
) -> None:
    env = {"KEYWORDS_ENABLED": "on", "LISTING_HEALTH_ENABLED": "on"}
    assert client(**env).request(method, url, json=body).status_code == 401


def test_router_reads_both_switches_only_through_v2_feature_on() -> None:
    source = (APP / "api/v1/routers/keywords.py").read_text(encoding="utf-8")
    assert "keywords_enabled" not in source and "listing_health_enabled" not in source
    asked = {
        node.args[0].value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "v2_feature_on"
        and isinstance(node.args[0], ast.Constant)
    }
    assert asked == {"KEYWORDS_ENABLED", "LISTING_HEALTH_ENABLED"}
