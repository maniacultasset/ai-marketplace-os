"""[DB] W3 SPEND-08: `GET /analytics/ai-spend` under load and failure, against the contract, and
for every role (run in the W3 Docker batch).

- A third concurrent read of the brand is 429 `RATE_LIMITED` with `Retry-After`, before the
  admission or any read.
- A read that runs out of its 5 s budget (a statement timeout under `bounded()`) is 500
  `INTERNAL_ERROR` with no driver text; so is a breakdown that does not sum to the days
  (`SpendMismatchError`).
- The 200 body validates against the app's own OpenAPI `AiSpendOut` (the generated spec, not the
  committed openapi.json, which W3-CONTRACT-REGEN refreshes), with exactly its keys.
- Q27: owner, admin, operator and reviewer each read their own brand's figures (200).
The case matrix is `test_ai_spend_api.py`; isolation is
`tests/tenant_isolation/test_ai_spend_isolation.py`."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from .ai_spend_support import run
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world

__all__ = ["gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
URL = "/api/v1/analytics/ai-spend"
OWNER = "owner@acme.test"


def _early_today() -> datetime:
    now = datetime.now(UTC)
    return datetime.combine(now.date(), datetime.min.time(), tzinfo=UTC) + timedelta(seconds=1)


@pytest.fixture(autouse=True)
def spend_view_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("AI_SPEND_VIEW_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _hdrs(world: GenWorld, email: str = OWNER) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key", None)
    return out


def _no_leak(response: httpx.Response) -> None:
    for word in ("pg_sleep", "statement", "timeout", "agent_runs", "SELECT", "sum to"):
        assert word not in response.text, word


async def test_third_concurrent_read_is_429(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.repositories import rate_limits

    admitted: list[Any] = []

    async def full(*_: Any) -> None:
        return None  # both slots of the brand are taken

    async def spy(*args: Any, **kwargs: Any) -> None:
        admitted.append(args)

    monkeypatch.setattr(rate_limits, "inflight_acquire", full)
    monkeypatch.setattr("app.services.ai_spend.admit", spy)
    response = await api.get(URL, headers=_hdrs(gen_world))
    assert response.status_code == 429, response.text
    assert response.headers["Retry-After"] == "5"
    assert response.json()["error"]["type"] == "RATE_LIMITED"
    assert admitted == []


async def test_slow_read_is_500_with_no_driver_text(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.repositories import analytics

    monkeypatch.setattr(analytics, "REQUEST_BUDGET", "50ms")

    async def slow(self: Any, day: Any) -> Any:
        from sqlalchemy import text

        await self.db.execute(text("SELECT pg_sleep(1)"))

    monkeypatch.setattr("app.repositories.budget.BudgetRepository.health_scan_spend", slow)
    response = await api.get(URL, headers=_hdrs(gen_world))
    assert response.status_code == 500, response.text
    assert response.json()["error"]["type"] == "INTERNAL_ERROR"
    _no_leak(response)


async def test_breakdown_mismatch_is_500_with_no_detail(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import ai_spend

    def mismatch(_: Any) -> Any:
        raise ai_spend.SpendMismatchError("by_sku does not sum to the days")

    monkeypatch.setattr(ai_spend, "check_sums", mismatch)
    run(gen_world.conn, gen_world.tenant("acme"), "0.010000", _early_today())
    response = await api.get(URL, headers=_hdrs(gen_world))
    assert response.status_code == 500, response.text
    assert response.json()["error"]["type"] == "INTERNAL_ERROR"
    _no_leak(response)
    assert "by_sku" not in response.text


async def test_body_validates_against_the_apps_openapi(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    import jsonschema_rs
    from app.api.v1.schemas.analytics import AiSpendOut

    acme = gen_world.tenant("acme")
    at = _early_today()
    run(gen_world.conn, acme, "0.020000", at, feature="creation", marketplace="amazon", sku="K-1")
    run(gen_world.conn, acme, "0.001000", at)
    response = await api.get(URL, headers=_hdrs(gen_world))
    assert response.status_code == 200, response.text
    body = response.json()
    from app.main import create_app

    spec = create_app().openapi()  # the app's own spec: `/openapi.json` is not served everywhere
    op = spec["paths"][URL]["get"]
    ref = op["responses"]["200"]["content"]["application/json"]["schema"]
    assert ref == {"$ref": "#/components/schemas/AiSpendOut"}
    validator = jsonschema_rs.Draft202012Validator({**ref, "components": spec["components"]})
    errors = [str(e) for e in validator.iter_errors(body)]
    assert errors == []
    assert set(body) == set(spec["components"]["schemas"]["AiSpendOut"]["properties"])
    assert AiSpendOut.model_validate(body).by_sku.rows
    assert "501" in op["responses"] and "429" in op["responses"]
    assert "platform" not in json.dumps(sorted(body))  # no key names the platform


@pytest.mark.parametrize("role", ["owner", "admin", "operator", "reviewer"])
async def test_every_analytics_read_role_reads_its_own_brand(
    api: httpx.AsyncClient, gen_world: GenWorld, role: str
) -> None:
    """Q27: every `ANALYTICS_READ` role sees its own brand's USD figures, and only those."""
    run(gen_world.conn, gen_world.tenant("acme"), "0.040000", _early_today())
    run(gen_world.conn, gen_world.tenant("bharat"), "9.000000", _early_today())
    response = await api.get(URL, headers=_hdrs(gen_world, f"{role}@acme.test"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["brand"]["spent_usd"] == "0.040000"
    assert "9.000000" not in response.text
