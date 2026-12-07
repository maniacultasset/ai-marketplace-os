"""v2-0 (AC15, AC16; M1-02): attacks on the Listing Health switch, its pilot scope and the one
flag-gated read, from the tester.

- The tenant capability and `GET /listing-health/scans/{scan_id}` agree for every switch value and
  pilot list: a tenant that sees the capability reaches the read, and one that does not gets 501.
  (v2-3 retired "a second read is the same report": the fixture read is gone.)
- The role check runs before the switch: a caller without `TENANT_READ` gets 403 even while the
  switch is off, so the 501 never answers for a role that may not read.
- The pilot list matches a tenant whatever UUID spelling the operator typed, never decodes a JSON
  list, and `on` ignores it while `off` ignores it too.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from app.api.v1 import deps
from app.api.v1.routers.tenants import capabilities_out
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.rbac import Principal
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import BEARER, PREFIX
from tests.support.fake_auth import FAKE_TENANT, FAKE_USER
from tests.unit.test_config import abort, boot

URL = f"{PREFIX}/listing-health/scans/0b1c2d3e-0000-4000-8000-00000000c002"
OTHER = uuid.UUID("7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70")
BASE = {"APP_ENV": "local", "APP_ROLE": "shell"}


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


@pytest.mark.parametrize("value", ["off", "false", "pilot", "on", "true", " PILOT "])
@pytest.mark.parametrize("pilots", ["", "self", "other", "both"])
def test_capability_and_read_agree(
    client: Callable[..., TestClient],
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    pilots: str,
) -> None:
    """v2-3: the read is real now (`health_scan_requests.get`, faked here: this file reads no
    table); the switch decides only whether it is reached."""
    from app.services import health_scan_requests

    async def read(principal: Any, scan_id: uuid.UUID) -> dict[str, Any]:
        return {"id": str(scan_id), "status": "queued", "reason": "manual",
                "created_at": "2026-12-06T00:00:00Z"}  # fmt: skip

    monkeypatch.setattr(health_scan_requests, "get", read)
    ids = {
        "": "",
        "self": str(FAKE_TENANT),
        "other": str(OTHER),
        "both": f"{OTHER},{FAKE_TENANT}",
    }[pilots]
    app_client = client(LISTING_HEALTH_ENABLED=value, V2_PILOT_TENANT_IDS=ids)
    shown = capabilities_out(FAKE_TENANT).listing_health_enabled
    response = app_client.get(URL, headers=BEARER)
    assert response.status_code == (200 if shown else 501), response.text
    expected = value.strip().lower() in {"on", "true"} or (
        value.strip().lower() == "pilot" and pilots in {"self", "both"}
    )
    assert shown is expected


@pytest.mark.parametrize("value", ["off", "pilot", "on"])
def test_role_check_runs_before_the_switch(client: Callable[..., TestClient], value: str) -> None:
    async def no_role() -> Principal:
        return Principal(FAKE_USER, FAKE_TENANT, "ghost", "ghost@fabrica.example", "jti")  # type: ignore[arg-type]

    app_client = client(LISTING_HEALTH_ENABLED=value, V2_PILOT_TENANT_IDS=str(FAKE_TENANT))
    app_client.app.dependency_overrides[deps.get_current_principal] = no_role  # type: ignore[attr-defined]
    response = app_client.get(URL, headers=BEARER)
    assert response.status_code == 403
    assert response.json()["error"]["type"] == ErrorCode.PERMISSION_DENIED.value


@pytest.mark.parametrize(
    "spelling",
    [
        str(FAKE_TENANT).upper(),
        "{" + str(FAKE_TENANT) + "}",
        str(FAKE_TENANT).replace("-", ""),
        f"urn:uuid:{FAKE_TENANT}",
    ],
)
def test_pilot_id_spellings_match_the_tenant(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    # Settings normalises every spelling `uuid.UUID` reads; deploy.sh admits only lower-case
    # hyphenated ids, so prod can never carry the others.
    loaded = boot(monkeypatch, **BASE, LISTING_HEALTH_ENABLED="pilot", V2_PILOT_TENANT_IDS=spelling)
    assert v2_feature_on("LISTING_HEALTH_ENABLED", FAKE_TENANT, loaded) is True
    assert v2_feature_on("LISTING_HEALTH_ENABLED", OTHER, loaded) is False


@pytest.mark.parametrize(
    "raw", [f'["{FAKE_TENANT}"]', f"{FAKE_TENANT} {OTHER}", f"'{FAKE_TENANT}'"]
)
def test_pilot_list_is_never_decoded_as_json_or_split_on_spaces(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    message = abort(monkeypatch, **BASE, V2_PILOT_TENANT_IDS=raw)
    assert "v2_pilot_tenant_ids" in message.lower()


def test_on_ignores_the_list_and_off_ignores_it_too(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    on = boot(monkeypatch, **BASE, LISTING_HEALTH_ENABLED="on", V2_PILOT_TENANT_IDS=str(OTHER))
    assert v2_feature_on("LISTING_HEALTH_ENABLED", FAKE_TENANT, on) is True
    off = boot(monkeypatch, **BASE, LISTING_HEALTH_ENABLED="off", V2_PILOT_TENANT_IDS=str(OTHER))
    assert v2_feature_on("LISTING_HEALTH_ENABLED", OTHER, off) is False
