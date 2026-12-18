"""[DB] W3 SPEND-06: the endpoint case matrix of `GET /analytics/ai-spend` (`analytics_ai_spend`)
over HTTP, run in the W3 Docker batch.

Cases: success (the caller's brand, decision 18(a): brand = drafting only, scans its own day,
total = brand + scans), validation (bad dates and the range rules, the 90-day purge rule
included, each 422 at its parameter), wrong_tenant, missing_auth, invalid_token (3 variants),
plus the switch: off is 501 `NOT_IMPLEMENTED`, pilot answers only the listed tenant. The 429,
500, openapi and role legs are `test_ai_spend_api_limits.py` (SPEND-08); figures against the
repository reads are `test_ai_spend_parity.py` (SPEND-07)."""

from __future__ import annotations

import json
import types
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from .ai_spend_support import generate_job, run, scan_job
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .jobs_support import bad_token

__all__ = ["gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
URL = "/api/v1/analytics/ai-spend"
FULL_WIDTH_YEAR = "".join(chr(0xFF10 + d) for d in (2, 0, 2, 6)) + "-01-01"  # 2026, full-width
JOB_DAYS = 90  # retention.JOB_DAYS, restated so a change there shows here


def _early_today() -> datetime:
    now = datetime.now(UTC)
    return datetime.combine(now.date(), datetime.min.time(), tzinfo=UTC) + timedelta(seconds=1)


def _iso(days_back: int) -> str:
    return (datetime.now(UTC).date() - timedelta(days=days_back)).isoformat()


@pytest.fixture(autouse=True)
def spend_view_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("AI_SPEND_VIEW_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _switch(monkeypatch: pytest.MonkeyPatch, value: str, pilots: str = "") -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("AI_SPEND_VIEW_ENABLED", value)
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", pilots)
    get_settings.cache_clear()


def _hdrs(world: GenWorld, email: str) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key", None)
    return out


def _bad(world: GenWorld, variant: str) -> dict[str, str]:
    shim = types.SimpleNamespace(world=world, tenant=world.tenant)
    return bad_token(shim, variant)  # type: ignore[arg-type]


@pytest.mark.endpoint("analytics_ai_spend", case="success")
async def test_spend_of_the_callers_brand(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    conn, acme = gen_world.conn, gen_world.tenant("acme")
    at = _early_today()
    scan = scan_job(conn, acme, at=at)
    gen = generate_job(conn, acme, at=at)
    run(conn, acme, "0.010000", at, job=scan, agent="health", feature="health_scan")
    run(conn, acme, "0.200000", at, job=gen, feature="creation", marketplace="amazon", sku="K-1")
    response = await api.get(URL, headers=_hdrs(gen_world, "owner@acme.test"))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["brand"]["spent_usd"] == "0.200000"  # drafting only: the scan is not in it
    assert body["scans"]["used_usd"] == "0.010000" and body["scans"]["spent_usd"] is None
    assert body["total"]["used_usd"] == "0.210000"
    assert len(body["days"]) == 7 and body["days"][-1] == {
        "day": at.date().isoformat(),
        "drafting_spent_usd": "0.200000",
        "scan_spent_usd": "0.010000",
    }
    assert {a["agent_name"] for a in body["by_agent"]} == {"content", "health"}
    assert {f["feature"] for f in body["by_feature"]} == {"creation", "health_scan"}
    assert body["next_generation"] == "allowed"


@pytest.mark.endpoint("analytics_ai_spend", case="validation")
@pytest.mark.parametrize(
    ("params", "at"),
    [
        ({"from": "2026-13-01"}, "from"),
        ({"from": "1700000000"}, "from"),
        ({"from": ""}, "from"),
        ({"from": FULL_WIDTH_YEAR}, "from"),
        ({"from": _iso(31), "to": _iso(0)}, "to"),  # 32 days
        ({"from": _iso(2), "to": _iso(4)}, "from"),  # from after to
        ({"to": "2999-01-01"}, "to"),  # after today
        # the 90-day job purge: a start 90 or more days back is refused at the field given
        ({"from": _iso(JOB_DAYS), "to": _iso(JOB_DAYS - 30)}, "from"),
        ({"to": _iso(JOB_DAYS - 6)}, "to"),  # the default 7 days then start 90 back
    ],
)
async def test_bad_range_is_422_at_the_parameter(
    api: httpx.AsyncClient, gen_world: GenWorld, params: dict[str, str], at: str
) -> None:
    response = await api.get(URL, headers=_hdrs(gen_world, "owner@acme.test"), params=params)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["type"] == "VALIDATION_FAILED"
    assert any(d["loc"] == ["query", at] for d in error["details"]), json.dumps(error)


async def test_a_start_89_days_back_is_answered(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    params = {"from": _iso(JOB_DAYS - 1), "to": _iso(JOB_DAYS - 31)}
    response = await api.get(URL, headers=_hdrs(gen_world, "owner@acme.test"), params=params)
    assert response.status_code == 200, response.text
    assert len(response.json()["days"]) == 31


@pytest.mark.endpoint("analytics_ai_spend", case="wrong_tenant")
async def test_another_brands_spend_never_shows(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    run(gen_world.conn, gen_world.tenant("bharat"), "3.000000", _early_today(), sku="B-ONLY")
    mine = await api.get(URL, headers=_hdrs(gen_world, "owner@acme.test"))
    theirs = await api.get(URL, headers=_hdrs(gen_world, "owner@bharat.test"))
    assert theirs.json()["brand"]["spent_usd"] == "3.000000"
    assert mine.json()["brand"]["spent_usd"] == "0.000000"
    assert "3.000000" not in mine.text and "B-ONLY" not in mine.text


@pytest.mark.endpoint("analytics_ai_spend", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    assert (await api.get(URL)).status_code == 401


@pytest.mark.endpoint("analytics_ai_spend", case="invalid_token", variant="expired")
@pytest.mark.endpoint("analytics_ai_spend", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("analytics_ai_spend", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    assert (await api.get(URL, headers=_bad(gen_world, variant))).status_code == 401


@pytest.mark.parametrize("value", ["off", "false", "OFF", "pilot"])
async def test_switch_closed_is_501(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _switch(monkeypatch, value)
    response = await api.get(URL, headers=_hdrs(gen_world, "owner@acme.test"))
    assert response.status_code == 501, response.text
    error = response.json()["error"]
    assert error["type"] == "NOT_IMPLEMENTED" and "analytics_ai_spend" in error["message"]
    taken = gen_world.scalar(
        "SELECT count(*) FROM rate_limit_counters WHERE bucket_key = %s",
        [f"an:{gen_world.tenant('acme')}"],
    )
    assert taken == 0  # no analytics slot while off


async def test_switch_off_wins_over_a_bad_range(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch(monkeypatch, "off")
    response = await api.get(
        URL, headers=_hdrs(gen_world, "owner@acme.test"), params={"to": "2999-01-01"}
    )
    assert response.status_code == 501


async def test_pilot_answers_only_the_listed_tenant(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch(monkeypatch, "pilot", str(gen_world.tenant("acme")))
    listed = await api.get(URL, headers=_hdrs(gen_world, "owner@acme.test"))
    unlisted = await api.get(URL, headers=_hdrs(gen_world, "owner@bharat.test"))
    assert (listed.status_code, unlisted.status_code) == (200, 501)
