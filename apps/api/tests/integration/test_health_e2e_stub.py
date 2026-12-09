"""v2-3 T30 (AC17, scan legs; trimmed): end to end on the pipeline stub. `POST
/listing-health/scans` for a live snapshot, the worker runs the job, `GET
/listing-health/scans/{id}` returns the stub's report (no `agent_runs`) and history lists it; a
second request within 24 h is reused (cost 0, no seam call); `[hard-gate]` gives band `critical`
and its Critical T06 issue in the Inbox as an `UNSUPPORTED_CLAIM` error. The draft legs (the
manual-scan draft's echoed C03, a listing scanned through the API) are in
`test_health_draft_scan_db.py`; the gate-draft leg is M5-01's."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from app.workers import health_seam

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .health_support import live_snapshot, seed_defs
from .review_support import run_job

__all__ = ["gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

URL = "/api/v1/listing-health/scans"


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _read(world: GenWorld) -> dict[str, str]:
    out = world.headers("owner@acme.test")
    out.pop("Idempotency-Key", None)
    return out


async def _scan(api: httpx.AsyncClient, world: GenWorld, snapshot: uuid.UUID) -> dict[str, Any]:
    created = await api.post(
        URL,
        json={"targets": [{"snapshot_id": str(snapshot)}]},
        headers=world.headers("owner@acme.test"),
    )
    assert created.status_code == 202, created.text
    scan = created.json()["data"][0]
    job = world.scalar(
        "SELECT id FROM job_runs WHERE entity_id = %s AND kind = 'health_scan'", [scan["id"]]
    )
    await run_job(job)
    got = await api.get(f"{URL}/{scan['id']}", headers=_read(world))
    assert got.status_code == 200, got.text
    body: dict[str, Any] = got.json()
    return body


async def test_scan_through_the_api_and_the_worker(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    category = seed_defs(gen_world.conn)
    _listing, snapshot = live_snapshot(gen_world.conn, gen_world.tenant("acme"), category=category)
    first = await _scan(api, gen_world, snapshot)
    assert first["status"] == "succeeded" and first["report"] is not None
    assert "agent_runs" not in first["report"]
    assert first["report"]["listing_ref"]["snapshot_id"] == str(snapshot)
    history = await api.get(URL, params={"snapshot_id": str(snapshot)}, headers=_read(gen_world))
    assert [d["id"] for d in history.json()["data"]] == [first["id"]]
    calls: list[Any] = []

    async def no_seam(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        raise AssertionError("a reused scan calls no engine")

    monkeypatch.setattr(health_seam, "call_evaluate_listing", no_seam)
    second = await _scan(api, gen_world, snapshot)
    assert second["status"] == "succeeded" and second["id"] != first["id"] and calls == []
    cost = gen_world.scalar("SELECT cost_usd FROM health_scans WHERE id = %s", [second["id"]])
    assert cost == 0


@pytest.mark.stub_only
async def test_hard_gate_through_the_api_mirrors_to_the_inbox(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    category = seed_defs(gen_world.conn)
    listing, snapshot = live_snapshot(gen_world.conn, gen_world.tenant("acme"), category=category,
                                      title="Kurta [hard-gate]")  # fmt: skip
    body = await _scan(api, gen_world, snapshot)
    assert body["band"] == "critical" and body["hard_gates"] == ["T06"]
    issues = await api.get(
        "/api/v1/issues", params={"listing_id": str(listing)}, headers=_read(gen_world)
    )
    rows = [r for r in issues.json()["data"] if r["source"] == "health"]
    assert [(r["severity"], r["error_code"]) for r in rows] == [("error", "UNSUPPORTED_CLAIM")]
