"""W3CA-29 (v2-6 T32; guard-must-fail): all four competitor ops answer 501 `NOT_IMPLEMENTED` unless
`COMPETITORS_ENABLED` and `LISTING_HEALTH_ENABLED` are both on for the caller's tenant, decided
only by `v2_feature_on` (a pilot without the caller's tenant, `off` or `false` stays closed; one
switch on alone stays closed). Auth comes first. The 200/202 paths and the 429s against Postgres
are the DB case matrices (`tests/integration/test_competitors_listing_*_api.py`)."""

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
LISTING = "0b1c2d3e-0000-4000-8000-00000000d001"
JOB = "0b1c2d3e-0000-4000-8000-00000000d002"
OTHER_TENANT = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"
CALLS: list[tuple[str, str, str, int]] = [
    ("competitors_listing_get", "GET", f"{PREFIX}/competitors/listings/{LISTING}", 200),
    (
        "competitors_listing_refresh",
        "POST",
        f"{PREFIX}/competitors/listings/{LISTING}/refresh",
        202,
    ),
    # V2 week 2 T15
    ("competitors_product_get", "GET", f"{PREFIX}/competitors/products/{LISTING}", 200),
    (
        "competitors_product_refresh",
        "POST",
        f"{PREFIX}/competitors/products/{LISTING}/refresh",
        202,
    ),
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


def _send(app: TestClient, method: str, url: str) -> Any:
    headers = {**BEARER, "Idempotency-Key": "replay-1"} if method == "POST" else BEARER
    return app.request(method, url, headers=headers)


def _501(response: Any, op_id: str) -> None:
    assert response.status_code == 501, response.text
    error = response.json()["error"]
    assert error["type"] == ErrorCode.NOT_IMPLEMENTED.value
    assert op_id in error["message"]


@pytest.mark.parametrize(("op_id", "method", "url", "ok"), CALLS)
def test_off_by_default_is_501(
    client: Callable[..., TestClient], op_id: str, method: str, url: str, ok: int
) -> None:
    _501(_send(client(), method, url), op_id)


@pytest.mark.parametrize(
    "env",
    [
        {"COMPETITORS_ENABLED": "on"},  # competitors alone
        {"LISTING_HEALTH_ENABLED": "on"},  # health alone
        {"COMPETITORS_ENABLED": "off", "LISTING_HEALTH_ENABLED": "on"},
        {"COMPETITORS_ENABLED": "false", "LISTING_HEALTH_ENABLED": "on"},
        {"COMPETITORS_ENABLED": "on", "LISTING_HEALTH_ENABLED": "off"},
        {
            "COMPETITORS_ENABLED": "pilot",
            "LISTING_HEALTH_ENABLED": "on",
            "V2_PILOT_TENANT_IDS": OTHER_TENANT,
        },
        {
            "COMPETITORS_ENABLED": "on",
            "LISTING_HEALTH_ENABLED": "pilot",
            "V2_PILOT_TENANT_IDS": OTHER_TENANT,
        },
    ],
)
@pytest.mark.parametrize(("op_id", "method", "url", "ok"), CALLS)
def test_both_switches_or_501(
    client: Callable[..., TestClient],
    monkeypatch: pytest.MonkeyPatch,
    op_id: str,
    method: str,
    url: str,
    ok: int,
    env: dict[str, str],
) -> None:
    from app.services.market_data import competitors

    refused: list[str] = []

    async def never(*_a: Any, **_k: Any) -> Any:
        refused.append("called")
        raise AssertionError("the service ran while switched off")

    for name in ("competitors_get", "request_refresh"):
        monkeypatch.setattr(competitors, name, never)
    for name in ("product_research_get", "request_product_refresh"):
        monkeypatch.setattr(competitors, name, never)
    _501(_send(client(**env), method, url), op_id)
    assert refused == []
    assert str(FAKE_TENANT) != OTHER_TENANT


@pytest.mark.parametrize(
    "env",
    [
        {"COMPETITORS_ENABLED": "on", "LISTING_HEALTH_ENABLED": "on"},
        {"COMPETITORS_ENABLED": "pilot", "LISTING_HEALTH_ENABLED": "pilot"},
    ],
    ids=["on", "pilot_with_the_callers_tenant"],
)
@pytest.mark.parametrize(("op_id", "method", "url", "ok"), CALLS)
def test_both_switches_on_for_the_tenant_open_the_route(
    client: Callable[..., TestClient],
    monkeypatch: pytest.MonkeyPatch,
    op_id: str,
    method: str,
    url: str,
    ok: int,
    env: dict[str, str],
) -> None:
    # guard-must-fail: a gate that always answers 501 passes every case above, never this one
    from app.services.market_data import competitors

    async def got(_principal: Any, listing_id: Any) -> dict[str, Any]:
        return {"listing_id": listing_id, "comparables": None, "cannot_measure": []}

    async def got_product(_principal: Any, product_id: Any) -> dict[str, Any]:
        return {"product_id": product_id, "comparables": None, "cannot_measure": []}

    async def refreshed(*_a: Any, **_k: Any) -> tuple[int, dict[str, Any]]:
        return 202, {"job_id": JOB, "status": "queued", "poll_url": f"/api/v1/jobs/{JOB}"}

    monkeypatch.setattr(competitors, "competitors_get", got)
    monkeypatch.setattr(competitors, "request_refresh", refreshed)
    monkeypatch.setattr(competitors, "product_research_get", got_product)
    monkeypatch.setattr(competitors, "request_product_refresh", refreshed)
    pilot = {"V2_PILOT_TENANT_IDS": str(FAKE_TENANT)}
    response = _send(client(**env, **pilot), method, url)
    assert response.status_code == ok, (op_id, response.text)


@pytest.mark.parametrize(("op_id", "method", "url", "ok"), CALLS)
def test_401_without_auth(
    client: Callable[..., TestClient], op_id: str, method: str, url: str, ok: int
) -> None:
    env = {"COMPETITORS_ENABLED": "on", "LISTING_HEALTH_ENABLED": "on"}
    assert client(**env).request(method, url).status_code == 401


def test_router_reads_both_switches_only_through_v2_feature_on() -> None:
    source = (APP / "api/v1/routers/competitors.py").read_text(encoding="utf-8")
    assert "competitors_enabled" not in source and "listing_health_enabled" not in source
    asked = {
        node.args[0].value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "v2_feature_on"
        and isinstance(node.args[0], ast.Constant)
    }
    assert asked == {"COMPETITORS_ENABLED", "LISTING_HEALTH_ENABLED"}


@pytest.mark.parametrize("cause", ["not_connected", "reconnect"])
def test_a_missing_account_answers_409_in_the_sellers_words(
    client: Callable[..., TestClient], monkeypatch: pytest.MonkeyPatch, cause: str
) -> None:
    from app.services.market_data import competitors

    async def refused(*_a: Any, **_k: Any) -> Any:
        raise competitors.AccountNeededError(cause, "Connect Amazon first, then try again.")

    monkeypatch.setattr(competitors, "request_product_refresh", refused)
    app = client(COMPETITORS_ENABLED="on", LISTING_HEALTH_ENABLED="on")
    response = _send(app, "POST", f"{PREFIX}/competitors/products/{LISTING}/refresh")
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["type"] == ErrorCode.AUTH_EXPIRED.value
    assert error["message"] == "Connect Amazon first, then try again."
    assert error["details"][0]["loc"] == ["marketplace_account", cause]
