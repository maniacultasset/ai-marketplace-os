"""`LISTING_HEALTH_FIXES_ENABLED`: the fixes switch, on top of Listing Health and the engine's
`propose_fix` (the engine 0.11.0 pin safeguard).

- the single fix (`accept_fix`) and the bulk fix (`accept_fixes`) read it for the caller's tenant
  (`v2_feature_on`, its pilot scope) before the engine lookup: off, or `pilot` without the
  tenant, is the 409 "Fixes are not available yet." with no engine lookup, no admission and no
  generate lock (the single fix still reads the scan first, so a foreign scan is a 404);
- the fix check job reads it for the job's tenant before it loads, reserves or calls a model, so
  a fix queued before the switch went off fails closed; the apply job never reads it
  (`test_health_fix_apply.py`).

Proved over HTTP and the database in `tests/integration/test_health_fix_api.py` and
`test_health_fix_bulk_api.py`. Guard-must-fail: drop the switch from `fixes_available` and the
off rows here reach the engine lookup and the admission.
"""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.config import get_settings
from app.services import health_fix_requests as fixes
from app.workers import health_fix_job as job
from app.workers.errors import JobFailed
from app.workers.registry import JobContext
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

PILOT = uuid.UUID("6a0f1e2d-3c4b-4a59-8e7f-1a2b3c4d5e6f")
OTHER = uuid.UUID("7b1f2e3d-4c5b-4a6a-9f80-2b3c4d5e6f70")

# (value, tenant, open): off for all, pilot only for the pilot tenant, on for all
CASES = [
    ("off", PILOT, False),
    ("pilot", OTHER, False),
    ("pilot", PILOT, True),
    ("on", OTHER, True),
]


def _settings(monkeypatch: pytest.MonkeyPatch, module: Any, fixes_value: str) -> Any:
    settings = get_settings().model_copy(
        update={
            "listing_health_enabled": "on",
            "listing_health_fixes_enabled": fixes_value,
            "v2_pilot_tenant_ids": frozenset({PILOT}),
        }
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    return settings


def _principal(tenant: uuid.UUID) -> Any:
    return SimpleNamespace(tenant_id=tenant, user_id=uuid.uuid4())


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The engine lookup, admission, the idempotency wrapper and `request_fix(es)` as spies: each
    records that it ran; the handler gets a unit of work whose generate lock and scan read are
    recorded too."""
    import app.services.budget as budget
    import app.services.idempotency as idempotency

    used: list[str] = []

    async def lookup() -> bool:
        used.append("lookup")
        return True

    async def admit(*_a: Any, **_k: Any) -> None:
        used.append("admit")

    def refuse(*_a: Any, **_k: Any) -> None:
        used.append("refuse")

    class _Jobs:
        async def lock_generate_enqueue(self) -> None:
            used.append("lock")

    uow = SimpleNamespace(job_runs=_Jobs())

    async def visible(_uow: Any, scan_id: uuid.UUID) -> Any:
        used.append("scan")
        return SimpleNamespace(id=scan_id)

    async def request_fix(*_a: Any, available: bool, **_k: Any) -> Any:
        used.append(f"request_fix:{available}")
        return {"fix": None, "questions": [], "skipped": []}, None

    async def request_fixes(*_a: Any, available: bool, **_k: Any) -> Any:
        used.append(f"request_fixes:{available}")
        return {"data": []}, []

    async def wrapper(*args: Any) -> Any:
        return await args[-1](object())

    async def no_replay(*_a: Any, **_k: Any) -> None:
        return None

    async def stale(*_a: Any) -> frozenset[uuid.UUID]:
        used.append("stale")
        return frozenset()

    monkeypatch.setattr(fixes, "stale_scans", stale)
    monkeypatch.setattr(fixes, "fix_engine_available", lookup)
    monkeypatch.setattr(budget, "admit", admit)
    monkeypatch.setattr(budget, "refuse", refuse)
    monkeypatch.setattr(idempotency, "idempotent", wrapper)
    monkeypatch.setattr(fixes, "repositories_on", lambda *_a: uow)
    monkeypatch.setattr(fixes, "_visible_scan", visible)
    monkeypatch.setattr(fixes, "request_fix", request_fix)
    monkeypatch.setattr(fixes, "request_fixes", request_fixes)
    monkeypatch.setattr(fixes, "_peek", no_replay)
    return {"used": used, "monkeypatch": monkeypatch}


@pytest.mark.parametrize(("value", "tenant", "is_open"), CASES)
async def test_the_single_fix_follows_the_switch(
    world: dict[str, Any], value: str, tenant: uuid.UUID, is_open: bool
) -> None:
    _settings(world["monkeypatch"], fixes, value)
    if is_open:
        await fixes.accept_fix(_principal(tenant), "k", "/p", uuid.uuid4(), None)
        assert world["used"] == ["lookup", "admit", "stale", "refuse", "lock", "request_fix:True"]
        return
    with pytest.raises(fixes.FixesUnavailableError) as caught:
        await fixes.accept_fix(_principal(tenant), "k", "/p", uuid.uuid4(), None)
    assert caught.value.code is ErrorCode.NOT_IMPLEMENTED
    assert caught.value.message == "Fixes are not available yet."
    # the scan read only (its 404 first); no engine lookup, admission, lock or request
    assert world["used"] == ["scan"]


@pytest.mark.parametrize(("value", "tenant", "is_open"), CASES)
async def test_the_bulk_fix_follows_the_switch(
    world: dict[str, Any], value: str, tenant: uuid.UUID, is_open: bool
) -> None:
    _settings(world["monkeypatch"], fixes, value)
    items = [fixes.FixItemIn(uuid.uuid4())]
    if is_open:
        await fixes.accept_fixes(_principal(tenant), "k", "/p", items)
        assert world["used"] == ["lookup", "admit", "refuse", "stale", "lock", "request_fixes:True"]
        return
    with pytest.raises(fixes.FixesUnavailableError):
        await fixes.accept_fixes(_principal(tenant), "k", "/p", items)
    assert world["used"] == []


@pytest.mark.parametrize(("value", "tenant", "is_open"), CASES)
def test_fixes_switch_on_reads_the_pilot_scope(
    monkeypatch: pytest.MonkeyPatch, value: str, tenant: uuid.UUID, is_open: bool
) -> None:
    _settings(monkeypatch, fixes, value)
    assert fixes.fixes_switch_on(tenant) is is_open


def _ctx(tenant: uuid.UUID) -> JobContext:
    payload = {
        "mode": "health_fix",
        "listing_id": str(uuid.uuid4()),
        "fix_id": str(uuid.uuid4()),
        "scan_id": str(uuid.uuid4()),
        "base_version_id": str(uuid.uuid4()),
        "issue_keys": ["t03:title_missing_fit"],
        "target_fields": ["content.title"],
    }
    return JobContext(uuid.uuid4(), tenant, JobKind.LISTING_GENERATE, "req-fix", payload)


class _LoadedError(Exception):
    """The check job got past its switches to the load."""


@pytest.mark.parametrize(("value", "tenant", "is_open"), CASES)
async def test_the_check_job_follows_the_switch(
    monkeypatch: pytest.MonkeyPatch, value: str, tenant: uuid.UUID, is_open: bool
) -> None:
    """A queued fix fails closed when the switch is off for its tenant: before the load, any
    reservation or model call."""
    _settings(monkeypatch, job, value)

    async def load(*_a: Any) -> Any:
        raise _LoadedError

    async def no_reserve(*_a: Any) -> None:
        raise AssertionError("reserved for a switched-off fix")

    monkeypatch.setattr(job, "_load", load)
    monkeypatch.setattr(job, "_reserve", no_reserve)
    if is_open:
        with pytest.raises(_LoadedError):
            await job.run_health_fix(_ctx(tenant))
        return
    with pytest.raises(JobFailed) as caught:
        await job.run_health_fix(_ctx(tenant))
    assert caught.value.report.error_code == ErrorCode.GENERATION_FAILED
    assert [e.message for e in caught.value.report.errors] == [job.UNAVAILABLE]
    assert caught.value.zero_reservation is True


def test_the_check_job_reads_both_switches_for_its_tenant() -> None:
    source = inspect.getsource(job.run_health_fix)
    assert "v2_feature_on(FLAG, ctx.tenant_id" in source
    assert "FIXES_FLAG, ctx.tenant_id" in source
    assert job.FIXES_FLAG == fixes.FIXES_SWITCH == "LISTING_HEALTH_FIXES_ENABLED"
