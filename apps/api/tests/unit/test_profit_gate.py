"""W4-P3 (PROFIT-09, PROFIT-11; guard-must-fail): the profit calculate and the fee-table list
answer 501 `NOT_IMPLEMENTED` unless `PROFIT_ENABLED` is on for the caller's tenant, decided only by
`v2_feature_on` and by that switch alone (Q46: Listing Health plays no part). Auth comes first.
The service runs only once the gate opens. The DB case matrices are
`tests/integration/test_profit_*_api.py`."""

from __future__ import annotations

import ast
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from app.api.v1.surface import OPS
from app.core.config import get_settings
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import valid_request
from tests.support.fake_auth import FAKE_TENANT

APP = Path(__file__).resolve().parents[2] / "app"
OTHER_TENANT = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"
OPS_BUILT = ["profit_calculate", "profit_fee_tables_list"]
NONE_OUT: dict[str, Any] = {
    "fee_source": "none",
    "fee_table_version": None,
    "fees": None,
    "payout_paise": None,
    "profit_paise": None,
    "margin_bps": None,
    "break_even_paise": None,
    "target_price_paise": None,
    "reasons": [],
    "warnings": ["fees_not_set"],
}


@pytest.fixture
def client(
    make_app: Callable[[], FastAPI], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., TestClient]]:
    def factory(**env: str) -> TestClient:
        for key in ("PROFIT_ENABLED", "LISTING_HEALTH_ENABLED", "V2_PILOT_TENANT_IDS"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        return TestClient(make_app(), raise_server_exceptions=False)

    yield factory
    get_settings.cache_clear()


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from app.services.market_data import fee_tables, profit_check

    ran: list[str] = []

    async def calculated(_principal: Any, _inputs: Any) -> dict[str, Any]:
        ran.append("profit_calculate")
        return dict(NONE_OUT)

    async def listed(_principal: Any) -> list[dict[str, Any]]:
        ran.append("profit_fee_tables_list")
        table = uuid.UUID("0b1c2d3e-0000-4000-8000-00000000f001")
        return [
            {
                "id": table,
                "marketplace": "amazon",
                "category": "kurta",
                "source": "not_set",
                "version": 0,
                "etag": uuid.uuid5(table, "0"),
                "rules": None,
            }
        ]

    monkeypatch.setattr(profit_check, "profit_calculate", calculated)
    monkeypatch.setattr(fee_tables, "fee_tables_list", listed)
    return ran


def _501(response: Any, op_id: str) -> None:
    assert response.status_code == 501, response.text
    error = response.json()["error"]
    assert error["type"] == ErrorCode.NOT_IMPLEMENTED.value
    assert op_id in error["message"]


CLOSED: dict[str, dict[str, str]] = {
    "unset": {},
    "off": {"PROFIT_ENABLED": "off"},
    "false": {"PROFIT_ENABLED": "false"},
    "OFF": {"PROFIT_ENABLED": "OFF"},
    "pilot_empty": {"PROFIT_ENABLED": "pilot"},
    "pilot_other": {"PROFIT_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": OTHER_TENANT},
    "health_on_alone": {"LISTING_HEALTH_ENABLED": "on"},
}
OPEN: dict[str, dict[str, str]] = {
    "on": {"PROFIT_ENABLED": "on"},
    "on_with_health_off": {"PROFIT_ENABLED": "on", "LISTING_HEALTH_ENABLED": "off"},
    "pilot_listed": {"PROFIT_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": str(FAKE_TENANT)},
}


@pytest.mark.parametrize("env", list(CLOSED.values()), ids=list(CLOSED))
@pytest.mark.parametrize("op_id", OPS_BUILT)
def test_closed_is_501_and_runs_nothing(
    client: Callable[..., TestClient], services: list[str], env: dict[str, str], op_id: str
) -> None:
    _501(valid_request(OPS[op_id]).send(client(**env)), op_id)
    assert services == []
    assert str(FAKE_TENANT) != OTHER_TENANT


@pytest.mark.parametrize("env", list(OPEN.values()), ids=list(OPEN))
@pytest.mark.parametrize("op_id", OPS_BUILT)
def test_open_for_the_tenant_runs_the_service(
    client: Callable[..., TestClient], services: list[str], env: dict[str, str], op_id: str
) -> None:
    # guard-must-fail: a gate that always answers 501 passes every closed case, never this one
    response = valid_request(OPS[op_id]).send(client(**env))
    assert response.status_code == 200, response.text
    assert services == [op_id]


def test_calculate_answers_the_honest_unknown(
    client: Callable[..., TestClient], services: list[str]
) -> None:
    response = valid_request(OPS["profit_calculate"]).send(client(PROFIT_ENABLED="on"))
    assert response.json() == NONE_OUT


def test_the_list_reads_not_set_with_an_etag(
    client: Callable[..., TestClient], services: list[str]
) -> None:
    response = valid_request(OPS["profit_fee_tables_list"]).send(client(PROFIT_ENABLED="on"))
    (table,) = response.json()["data"]
    assert table["source"] == "not_set" and table["version"] == 0 and table["rules"] is None
    assert table["etag"] == str(uuid.uuid5(uuid.UUID(table["id"]), "0"))


@pytest.mark.parametrize("op_id", OPS_BUILT)
def test_401_without_auth(
    client: Callable[..., TestClient], services: list[str], op_id: str
) -> None:
    response = valid_request(OPS[op_id]).send(client(PROFIT_ENABLED="on"), auth=False)
    assert response.status_code == 401
    assert services == []


def test_router_reads_only_profit_enabled_through_v2_feature_on() -> None:
    source = (APP / "api/v1/routers/profit.py").read_text(encoding="utf-8")
    assert "profit_enabled" not in source
    asked = [
        node.args[0].value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", None) == "v2_feature_on"
        and isinstance(node.args[0], ast.Constant)
    ]
    assert asked == ["PROFIT_ENABLED", "PROFIT_ENABLED"]
