"""W4-P1 PROFIT-05, W4-P3: the profit fee-table update answers 501 `NOT_IMPLEMENTED` whatever
`PROFIT_ENABLED` says (a stub until PROFIT-B5), after the body check: a bad body is still 422. The
role check before the 501 is in test_v2_stub_roles.py. The calculate and the list are built (tier
A) and follow the switch: test_profit_gate.py."""

from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest
from app.api.v1.surface import OPS
from app.core.config import get_settings
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import V2_STUB_OPS, invalid_request, valid_request
from tests.support.fake_auth import FAKE_TENANT

PROFIT_OPS = sorted(o for o in OPS if o.startswith("profit_"))
STUBS = ["profit_fee_tables_update"]
OTHER = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"
VALUES: dict[str, dict[str, str]] = {
    "unset": {},
    "off": {"PROFIT_ENABLED": "off"},
    "pilot_other": {"PROFIT_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": OTHER},
    "pilot_listed": {"PROFIT_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": str(FAKE_TENANT)},
    "on": {"PROFIT_ENABLED": "on"},
}


@pytest.fixture
def client(
    make_app: Callable[[], FastAPI], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., TestClient]]:
    def factory(**env: str) -> TestClient:
        for key in ("PROFIT_ENABLED", "V2_PILOT_TENANT_IDS"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        return TestClient(make_app(), raise_server_exceptions=False)

    yield factory
    get_settings.cache_clear()


def test_only_the_update_is_still_a_stub() -> None:
    assert set(PROFIT_OPS) == {
        "profit_calculate",
        "profit_fee_tables_list",
        "profit_fee_tables_update",
    }
    assert set(PROFIT_OPS) & V2_STUB_OPS == set(STUBS)


@pytest.mark.parametrize("env", list(VALUES.values()), ids=list(VALUES))
@pytest.mark.parametrize("op_id", STUBS)
def test_501_whatever_the_switch(
    client: Callable[..., TestClient], env: dict[str, str], op_id: str
) -> None:
    response = valid_request(OPS[op_id]).send(client(**env))
    assert response.status_code == 501, response.text
    error = response.json()["error"]
    assert error["type"] == ErrorCode.NOT_IMPLEMENTED.value
    assert op_id in error["message"]


@pytest.mark.parametrize("op_id", ["profit_calculate", "profit_fee_tables_update"])
def test_a_bad_body_is_422_before_the_501(client: Callable[..., TestClient], op_id: str) -> None:
    response = invalid_request(OPS[op_id]).send(client(PROFIT_ENABLED="on"))
    assert response.status_code == 422, response.text


def test_calculate_refuses_a_float_price(client: Callable[..., TestClient]) -> None:
    call = valid_request(OPS["profit_calculate"])
    assert call.json is not None
    call.json = {**call.json, "price_paise": 499.5}
    assert call.send(client(PROFIT_ENABLED="on")).status_code == 422


def test_update_needs_if_match(client: Callable[..., TestClient]) -> None:
    call = valid_request(OPS["profit_fee_tables_update"])
    call.headers.pop("If-Match")
    assert call.send(client(PROFIT_ENABLED="on")).status_code == 422  # a required header
