"""P0-3: where the scan body runs the fresh read (`scan_refresh`), with the unit of work faked.

- Listing Health off: no plan, no read (the switch comes first, as before).
- On: the plan is asked inside the first short transaction; the read runs with no transaction
  open; the scan then loads the row the refresh named, and its terminal row carries that id.
- A fix's verify scan (payload `fix_id`), a draft scan, and any scan while
  `health_scan_fresh_read_enabled` is off never plan a read.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.core.config import get_settings
from app.services.listing_health.findings import Missing
from app.workers import health_jobs, scan_refresh
from app.workers.errors import JobFailed
from mkos_schemas.codes import ErrorCode

from .test_v2_job_bodies import JOB, TENANT, _ctx, _job, _NoWrite, _Scans, _World

NEW_ROW = UUID("66666666-6666-4666-8666-666666666666")


class _Tracked(_World):
    """`_World` that says whether a unit of work is open."""

    open: int = 0

    @asynccontextmanager
    async def uow(self, tenant_id: UUID) -> AsyncIterator[Any]:
        assert tenant_id == TENANT
        job = self.job

        async def get_by_id(job_id: UUID) -> Any:
            assert job_id == JOB
            return job

        self.open += 1
        try:
            yield SimpleNamespace(
                job_runs=SimpleNamespace(get_by_id=get_by_id), health_scans=_NoWrite(self.scans)
            )
        finally:
            self.open -= 1


@pytest.fixture
def tracked(monkeypatch: pytest.MonkeyPatch) -> _Tracked:
    w = _Tracked(scans=_Scans(), job=None)
    monkeypatch.setattr(health_jobs, "tenant_uow", w.uow)
    return w


def _calls(monkeypatch: pytest.MonkeyPatch, world: _Tracked, *, on: bool) -> dict[str, Any]:
    seen: dict[str, Any] = {"plans": [], "reads": [], "loaded": []}
    monkeypatch.setattr(health_jobs, "v2_feature_on", lambda *_a, **_k: on)

    async def plan(uow: Any, snapshot: UUID, *, reason: str) -> Any:
        assert world.open == 1  # inside the first short transaction
        seen["plans"].append((snapshot, reason))
        return scan_refresh.RefreshPlan(snapshot, uuid4(), uuid4(), "amazon", "SKU-1")

    async def refresh(tenant: UUID, scan_id: UUID, p: Any) -> Any:
        assert world.open == 0  # the marketplace read holds no transaction
        seen["reads"].append(p.snapshot_id)
        return scan_refresh.Refreshed(
            NEW_ROW, "read", "inserted", content_unchanged=False, approval="open"
        )

    async def inputs(uow: Any, snapshot: UUID, *, missing: Any, approval: Any) -> None:
        seen["loaded"].append(snapshot)
        seen["missing"], seen["approval"] = missing, approval
        return None  # the row is gone: NOT_FOUND, with the target's terminal row

    seen["missing"] = seen["approval"] = None
    monkeypatch.setattr(health_jobs, "plan_refresh", plan)
    monkeypatch.setattr(health_jobs, "refresh_snapshot", refresh)
    monkeypatch.setattr(health_jobs, "snapshot_scan_inputs", inputs)
    return seen


async def test_switch_off_plans_no_read(tracked: _Tracked, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _calls(monkeypatch, tracked, on=False)
    scan_id, snapshot = uuid4(), uuid4()
    tracked.job = _job(scan_id, listing_id=None)
    await health_jobs.run_health_scan(
        _ctx({"scan_id": str(scan_id), "snapshot_id": str(snapshot), "reason": "manual"})
    )
    assert seen == {"plans": [], "reads": [], "loaded": [], "missing": None, "approval": None}


async def test_on_reads_outside_a_transaction_then_scans_the_named_row(
    tracked: _Tracked, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _calls(monkeypatch, tracked, on=True)
    scan_id, snapshot = uuid4(), uuid4()
    tracked.job = _job(scan_id, listing_id=None)
    with pytest.raises(JobFailed) as failed:
        await health_jobs.run_health_scan(
            _ctx({"scan_id": str(scan_id), "snapshot_id": str(snapshot), "reason": "manual"})
        )
    assert seen == {
        "plans": [(snapshot, "manual")],
        "reads": [snapshot],
        "loaded": [NEW_ROW],
        "missing": None,
        "approval": "open",
    }
    assert failed.value.persist is not None
    await tracked.persist(SimpleNamespace(persist=failed.value.persist))
    assert tracked.scans.added[scan_id]["snapshot_id"] == NEW_ROW


async def test_the_fresh_read_setting_off_plans_no_read(
    tracked: _Tracked, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _calls(monkeypatch, tracked, on=True)
    off = get_settings().model_copy(update={"health_scan_fresh_read_enabled": False})
    monkeypatch.setattr(health_jobs, "get_settings", lambda: off)
    scan_id, snapshot = uuid4(), uuid4()
    tracked.job = _job(scan_id, listing_id=None)
    with pytest.raises(JobFailed):
        await health_jobs.run_health_scan(
            _ctx({"scan_id": str(scan_id), "snapshot_id": str(snapshot), "reason": "manual"})
        )
    assert seen["plans"] == [] and seen["reads"] == [] and seen["loaded"] == [snapshot]


async def test_a_fix_verify_scan_plans_no_read(
    tracked: _Tracked, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _calls(monkeypatch, tracked, on=True)
    scan_id, snapshot = uuid4(), uuid4()
    tracked.job = _job(scan_id, listing_id=None)
    payload = {
        "scan_id": str(scan_id),
        "snapshot_id": str(snapshot),
        "reason": "manual",
        "fix_id": str(uuid4()),
    }
    with pytest.raises(JobFailed):
        await health_jobs._run_health_scan(_ctx(payload))
    assert seen["plans"] == [] and seen["loaded"] == [snapshot]


async def test_a_draft_scan_plans_no_read(
    tracked: _Tracked, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _calls(monkeypatch, tracked, on=True)

    async def draft(uow: Any, listing: UUID, version: UUID) -> None:
        return None

    monkeypatch.setattr(health_jobs, "draft_scan_inputs", draft)
    scan_id = uuid4()
    tracked.job = _job(scan_id)
    with pytest.raises(JobFailed):
        await health_jobs.run_health_scan(
            _ctx({"scan_id": str(scan_id), "listing_version_id": str(uuid4()), "reason": "manual"})
        )
    assert seen == {"plans": [], "reads": [], "loaded": [], "missing": None, "approval": None}


@pytest.mark.parametrize(
    ("outcome", "missing"),
    [("unavailable", None), ("not_found", None), ("not_found", Missing(datetime.now(UTC)))],
)
async def test_a_read_that_keeps_the_stored_row_scans_it(
    tracked: _Tracked, monkeypatch: pytest.MonkeyPatch, outcome: Any, missing: Any
) -> None:
    seen = _calls(monkeypatch, tracked, on=True)

    async def kept(tenant: UUID, scan_id: UUID, p: Any) -> Any:
        return scan_refresh.Refreshed(
            p.snapshot_id, outcome, "none", error_code=ErrorCode.RATE_LIMITED, missing=missing
        )

    monkeypatch.setattr(health_jobs, "refresh_snapshot", kept)
    scan_id, snapshot = uuid4(), uuid4()
    tracked.job = _job(scan_id, listing_id=None)
    with pytest.raises(JobFailed):
        await health_jobs.run_health_scan(
            _ctx({"scan_id": str(scan_id), "snapshot_id": str(snapshot), "reason": "bulk"})
        )
    assert seen["loaded"] == [snapshot]
