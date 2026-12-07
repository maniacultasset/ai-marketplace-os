"""v2-0 T25a (AC16; CODE-PLAN B11 option a): `GET /listing-health/scans/{scan_id}` over HTTP with
real auth. The fixture report while Listing Health is on for the caller's tenant; 501 while off.
No table is read, so another tenant gets the same fixture (nothing of any tenant is in it), and
the pilot scope is per tenant. v2-3 replaces the handler with the real read (M4-02)."""

from __future__ import annotations

import types
from collections.abc import Iterator

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .jobs_support import bad_token

__all__ = ["gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
SCAN = "0b1c2d3e-0000-4000-8000-00000000c001"
URL = f"/api/v1/listing-health/scans/{SCAN}"


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _hdrs(world: GenWorld, email: str) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key", None)
    return out


def _pilot(monkeypatch: pytest.MonkeyPatch, *tenants: object) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "pilot")
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", ",".join(str(t) for t in tenants))
    get_settings.cache_clear()


@pytest.mark.endpoint("listing_health_scans_get", case="success")
@pytest.mark.parametrize(
    "email", ["owner@acme.test", "operator@acme.test", "reviewer@acme.test", "admin@acme.test"]
)
async def test_every_role_reads_the_fixture(
    api: httpx.AsyncClient, gen_world: GenWorld, email: str
) -> None:
    response = await api.get(URL, headers=_hdrs(gen_world, email))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == SCAN and body["status"] == "succeeded"
    assert "agent_runs" not in body["report"]


@pytest.mark.endpoint("listing_health_scans_get", case="validation")
async def test_bad_scan_id_is_422(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await api.get(
        "/api/v1/listing-health/scans/not-a-uuid", headers=_hdrs(gen_world, "owner@acme.test")
    )
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"


@pytest.mark.endpoint("listing_health_scans_get", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    assert (await api.get(URL)).status_code == 401


@pytest.mark.endpoint("listing_health_scans_get", case="invalid_token", variant="expired")
@pytest.mark.endpoint("listing_health_scans_get", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("listing_health_scans_get", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    shim = types.SimpleNamespace(world=gen_world, tenant=gen_world.tenant)
    headers = bad_token(shim, variant)  # type: ignore[arg-type]
    assert (await api.get(URL, headers=headers)).status_code == 401


@pytest.mark.endpoint("listing_health_scans_get", case="wrong_tenant")
async def test_pilot_is_per_tenant(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tenant A on the pilot list reads the fixture; tenant B, off the list, gets 501 and never
    sees A's pilot. With both on, B gets the same fixture: it holds nothing of either tenant."""
    _pilot(monkeypatch, gen_world.tenant("acme"))
    acme = await api.get(URL, headers=_hdrs(gen_world, "owner@acme.test"))
    bharat = await api.get(URL, headers=_hdrs(gen_world, "owner@bharat.test"))
    assert acme.status_code == 200, acme.text
    assert bharat.status_code == 501
    assert bharat.json()["error"]["type"] == "NOT_IMPLEMENTED"
    _pilot(monkeypatch, gen_world.tenant("acme"), gen_world.tenant("bharat"))
    again = await api.get(URL, headers=_hdrs(gen_world, "owner@bharat.test"))
    assert again.status_code == 200
    assert again.json() == acme.json()


async def test_off_is_501(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "off")
    get_settings.cache_clear()
    response = await api.get(URL, headers=_hdrs(gen_world, "owner@acme.test"))
    assert response.status_code == 501
    assert response.json()["error"]["type"] == "NOT_IMPLEMENTED"
