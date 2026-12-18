"""W3 SPEND-06: `GET /analytics/ai-spend` (`analytics_ai_spend`) over the router, no database.

- The switch is the service's first step (`v2_feature_on("AI_SPEND_VIEW_ENABLED", tenant)`).
  Closed (unset, `off`, `false`, `OFF`, `pilot` without the caller's tenant), the real
  `get_ai_spend` raises `AiSpendOff` and the route answers 501 `NOT_IMPLEMENTED`; no slot, no
  admission and no unit of work is touched (tripwires).
- Open, the range rules of the real service answer 422 at the parameter at fault before any
  read, the new 90-day one included (a start 90 or more days back reaches the job purge).
- The service's errors map as the other analytics reads: busy 429 with `Retry-After`, budget 500
  with no driver text, and a breakdown that does not sum (`SpendMismatchError`) 500.
- Every role holds `ANALYTICS_READ` (Q27), so each one reads; no token is 401.

The real reads are the [DB] files: `tests/integration/test_ai_spend_api.py` (case matrix),
`test_ai_spend_api_limits.py`, `test_ai_spend_parity.py` and
`tests/tenant_isolation/test_ai_spend_isolation.py`."""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from app.api.v1 import deps
from app.api.v1.examples import SUCCESS_EXAMPLES
from app.api.v1.routers.tenants import capabilities_out
from app.api.v1.surface import OPS
from app.core.config import Settings, get_settings
from app.core.rbac import Principal
from app.repositories.retention import JOB_DAYS
from app.services import ai_spend
from app.services.analytics import AnalyticsBudgetError, AnalyticsBusyError, AnalyticsRangeError
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import BEARER, PREFIX
from tests.support.fake_auth import FAKE_TENANT, FAKE_USER

APP = Path(__file__).resolve().parents[2] / "app"
URL = f"{PREFIX}/analytics/ai-spend"
OTHER = "7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70"
FULL_WIDTH_YEAR = "".join(chr(0xFF10 + d) for d in (2, 0, 2, 6)) + "-01-01"  # 2026, full-width
NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)
TODAY = NOW.date()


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


@pytest.fixture
def no_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Tripwires on every step after the range: the slot, the admission and the unit of work."""
    touched: list[str] = []

    def trip(name: str) -> Callable[..., Any]:
        def fake(*_: Any, **__: Any) -> Any:
            touched.append(name)
            raise AssertionError(f"{name} reached")

        return fake

    monkeypatch.setattr(ai_spend, "inflight", trip("inflight"))
    monkeypatch.setattr(ai_spend, "admit", trip("admit"))
    monkeypatch.setattr(ai_spend, "tenant_uow", trip("tenant_uow"))
    monkeypatch.setattr(ai_spend, "utc_now", lambda: NOW)
    return touched


@pytest.fixture
def reached(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The slot answers busy (429), so a 429 proves the range passed and the read was reached."""
    seen: list[str] = []

    def busy(tenant: Any) -> Any:
        seen.append("inflight")
        raise AnalyticsBusyError(f"an:{tenant}")

    monkeypatch.setattr(ai_spend, "inflight", busy)
    monkeypatch.setattr(ai_spend, "utc_now", lambda: NOW)
    return seen


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """The service replaced by one that answers the committed example."""
    seen: list[tuple[Any, ...]] = []

    async def fake(tenant: Any, user: Any, from_: Any, to: Any) -> dict[str, Any]:
        seen.append((tenant, user, from_, to))
        return dict(SUCCESS_EXAMPLES["analytics_ai_spend"])

    monkeypatch.setattr(ai_spend, "get_ai_spend", fake)
    return seen


def _raising(exc: Exception) -> Callable[..., Any]:
    async def fake(*_: Any) -> Any:
        raise exc

    return fake


def _501(response: Any) -> None:
    assert response.status_code == 501, response.text
    error = response.json()["error"]
    assert error["type"] == ErrorCode.NOT_IMPLEMENTED.value
    assert "analytics_ai_spend" in error["message"]


def _422_at(response: Any, field: str) -> None:
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["type"] == ErrorCode.VALIDATION_FAILED.value
    assert any(d["loc"] == ["query", field] for d in error["details"]), error


def test_the_op_row() -> None:
    op = OPS["analytics_ai_spend"]
    assert (op.method, op.path, op.status) == ("GET", "/analytics/ai-spend", 200)
    assert op.query == ("from", "to") and op.owner_step == "v2-8"
    assert set(op.extra_codes) == {501}


def test_off_by_default_reads_nothing(
    client: Callable[..., TestClient], no_reads: list[str]
) -> None:
    _501(client().get(URL, headers=BEARER))
    assert no_reads == []


@pytest.mark.parametrize("value", ["off", "false", "OFF", "pilot"])
def test_closed_values_never_open_it(
    client: Callable[..., TestClient], no_reads: list[str], value: str
) -> None:
    _501(client(AI_SPEND_VIEW_ENABLED=value).get(URL, headers=BEARER))
    assert no_reads == []


def test_pilot_without_the_callers_tenant(
    client: Callable[..., TestClient], no_reads: list[str]
) -> None:
    app = client(AI_SPEND_VIEW_ENABLED="pilot", V2_PILOT_TENANT_IDS=OTHER)
    _501(app.get(URL, headers=BEARER))
    assert no_reads == [] and str(FAKE_TENANT) != OTHER


def test_off_wins_over_a_bad_range(client: Callable[..., TestClient], no_reads: list[str]) -> None:
    """The switch is the first step: a range the view would refuse is still 501 while off."""
    _501(client().get(URL, headers=BEARER, params={"to": "2999-01-01"}))
    assert no_reads == []


@pytest.mark.parametrize(
    "env",
    [
        {"AI_SPEND_VIEW_ENABLED": "on"},
        {"AI_SPEND_VIEW_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": f"{OTHER},{FAKE_TENANT}"},
    ],
)
def test_open_reads_the_callers_own_spend(
    client: Callable[..., TestClient], served: list[Any], env: dict[str, str]
) -> None:
    response = client(**env).get(URL, headers=BEARER, params={"from": "2026-12-01"})
    assert response.status_code == 200, response.text
    assert response.json() == SUCCESS_EXAMPLES["analytics_ai_spend"]
    assert served == [(FAKE_TENANT, FAKE_USER, date(2026, 12, 1), None)]


@pytest.mark.parametrize("value", ["off", "on", "pilot"])
def test_capability_and_route_agree(
    client: Callable[..., TestClient], reached: list[str], value: str
) -> None:
    """The capability flag and the real service read the same switch the same way: shown, the
    read is reached (the busy slot answers 429); not shown, 501 and nothing is reached."""
    app = client(AI_SPEND_VIEW_ENABLED=value, V2_PILOT_TENANT_IDS=str(FAKE_TENANT))
    shown = capabilities_out(FAKE_TENANT).ai_spend_view_enabled
    assert shown is (value != "off")
    response = app.get(URL, headers=BEARER)
    if shown:
        assert response.status_code == 429 and reached == ["inflight"]
    else:
        _501(response)
        assert reached == []


def test_401_without_a_token(client: Callable[..., TestClient], no_reads: list[str]) -> None:
    assert client(AI_SPEND_VIEW_ENABLED="on").get(URL).status_code == 401
    assert client().get(URL).status_code == 401
    assert no_reads == []


@pytest.mark.parametrize("role", ["owner", "admin", "operator", "reviewer"])
def test_every_role_reads(client: Callable[..., TestClient], served: list[Any], role: str) -> None:
    async def principal() -> Principal:
        return Principal(FAKE_USER, FAKE_TENANT, role, f"{role}@fabrica.example", "jti")  # type: ignore[arg-type]

    app = client(AI_SPEND_VIEW_ENABLED="on")
    app.app.dependency_overrides[deps.get_current_principal] = principal  # type: ignore[attr-defined]
    assert app.get(URL, headers=BEARER).status_code == 200


@pytest.mark.parametrize(
    "query",
    [
        {"from": "2026-13-01"},
        {"from": "1700000000"},
        {"from": ""},
        {"from": FULL_WIDTH_YEAR},
        {"to": "yesterday"},
    ],
)
def test_bad_dates_are_422_before_the_service(
    client: Callable[..., TestClient], served: list[Any], query: dict[str, str]
) -> None:
    response = client(AI_SPEND_VIEW_ENABLED="on").get(URL, headers=BEARER, params=query)
    _422_at(response, next(iter(query)))
    assert served == []


def _iso(days_back: int) -> str:
    return (TODAY - timedelta(days=days_back)).isoformat()


@pytest.mark.parametrize(
    ("query", "field"),
    [
        ({"to": "2999-01-01"}, "to"),  # after today
        ({"from": _iso(3), "to": _iso(5)}, "from"),  # from after to
        ({"from": _iso(31), "to": _iso(0)}, "to"),  # 32 days
        ({"from": _iso(JOB_DAYS), "to": _iso(JOB_DAYS - 30)}, "from"),  # reaches the job purge
        ({"from": _iso(JOB_DAYS + 5), "to": _iso(JOB_DAYS)}, "from"),
        ({"to": _iso(JOB_DAYS - 6)}, "to"),  # the default 7 days then start 90 back
    ],
)
def test_the_services_range_rules_are_422_at_the_field(
    client: Callable[..., TestClient], no_reads: list[str], query: dict[str, str], field: str
) -> None:
    response = client(AI_SPEND_VIEW_ENABLED="on").get(URL, headers=BEARER, params=query)
    _422_at(response, field)
    assert no_reads == []


def test_a_start_89_days_back_passes_the_range(
    client: Callable[..., TestClient], reached: list[str]
) -> None:
    """One day inside the purge rule, the range is accepted and the read is reached."""
    query = {"from": _iso(JOB_DAYS - 1), "to": _iso(JOB_DAYS - 31)}
    response = client(AI_SPEND_VIEW_ENABLED="on").get(URL, headers=BEARER, params=query)
    assert response.status_code == 429, response.text
    assert reached == ["inflight"]


def test_range_error_is_422_at_its_field(
    client: Callable[..., TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ai_spend, "get_ai_spend", _raising(AnalyticsRangeError("to", "at most 31 days"))
    )
    _422_at(client(AI_SPEND_VIEW_ENABLED="on").get(URL, headers=BEARER), "to")


def test_off_raised_by_the_service_is_501(
    client: Callable[..., TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        ai_spend, "get_ai_spend", _raising(ai_spend.AiSpendOff(ai_spend.AiSpendOff.MESSAGE))
    )
    _501(client(AI_SPEND_VIEW_ENABLED="on").get(URL, headers=BEARER))


def test_busy_is_429_with_retry_after(
    client: Callable[..., TestClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ai_spend, "get_ai_spend", _raising(AnalyticsBusyError("an:x")))
    response = client(AI_SPEND_VIEW_ENABLED="on").get(URL, headers=BEARER)
    assert response.status_code == 429 and response.headers["Retry-After"] == "5"
    assert response.json()["error"]["type"] == ErrorCode.RATE_LIMITED.value


@pytest.mark.parametrize(
    "exc",
    [
        AnalyticsBudgetError("SELECT secret FROM agent_runs"),
        ai_spend.SpendMismatchError("by_sku does not sum to the days"),
    ],
    ids=["budget", "mismatch"],
)
def test_budget_and_mismatch_are_500_with_no_detail(
    client: Callable[..., TestClient], monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    monkeypatch.setattr(ai_spend, "get_ai_spend", _raising(exc))
    response = client(AI_SPEND_VIEW_ENABLED="on").get(URL, headers=BEARER)
    assert response.status_code == 500
    assert response.json()["error"]["type"] == ErrorCode.INTERNAL_ERROR.value
    for leak in ("SELECT", "agent_runs", "by_sku", "sum"):
        assert leak not in response.text


def test_the_switch_is_read_only_through_v2_feature_on() -> None:
    for rel in ("api/v1/routers/analytics.py", "services/ai_spend.py"):
        source = (APP / rel).read_text(encoding="utf-8")
        assert "ai_spend_view_enabled" not in source, rel
    tree = ast.parse((APP / "api/v1/routers/analytics.py").read_text(encoding="utf-8"))
    imported = {n.module or "" for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not any(m.startswith(("sqlalchemy", "app.db", "app.workers")) for m in imported)


def test_the_published_example_copies_no_cap_default() -> None:
    """SPEND-A1: the published example invents its caps. Neither cap equals a USD budget default
    of the settings (the brand's drafting cap, the platform or tenant scan cap), and each block
    still reads remaining = cap - used."""
    defaults = {
        Decimal(str(field.default))
        for name, field in Settings.model_fields.items()
        if name.endswith("_usd") and isinstance(field.default, int | float | Decimal)
    }
    assert defaults, "no USD budget default found"
    example = SUCCESS_EXAMPLES["analytics_ai_spend"]
    for block in ("brand", "scans"):
        row = example[block]
        cap, used = Decimal(row["cap_usd"]), Decimal(row["used_usd"])
        assert cap not in defaults, (block, cap)
        assert Decimal(row["remaining_usd"]) == cap - used, block
    assert Decimal(example["total"]["used_usd"]) == Decimal(example["brand"]["used_usd"]) + Decimal(
        example["scans"]["used_usd"]
    )
