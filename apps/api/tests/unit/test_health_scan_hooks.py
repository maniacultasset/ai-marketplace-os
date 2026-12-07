"""v2-3 T13 (AC4): the `health_scan` hooks. A scan job that ended without its row (reaped,
cancelled, timed out, crashed) gets one terminal `failed` row with `job_run_id` = the job, in a
savepoint; a gone target leaves no row and the hook does not raise; a row already there is left
alone; a requeue is refused. Registered in `job_hooks`."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from app.repositories.jobs import NotEligibleError
from app.services import health_scan_hooks as hooks
from app.services.job_hooks import REQUEUE_HOOKS, TERMINAL_HOOKS
from mkos_schemas.enums import JobKind
from sqlalchemy.exc import IntegrityError

TENANT = uuid.uuid4()


@dataclass
class _Job:
    status: str = "failed"
    entity_type: str = "health_scan"
    entity_id: uuid.UUID = field(default_factory=uuid.uuid4)
    id: uuid.UUID = field(default_factory=uuid.uuid4)
    tenant_id: uuid.UUID = TENANT
    listing_id: uuid.UUID | None = None
    payload_json: dict[str, Any] = field(default_factory=dict)


class _Scans:
    def __init__(self, *, row: Any = None, refuse: bool = False) -> None:
        self.row = row
        self.refuse = refuse
        self.inserted: list[tuple[uuid.UUID, dict[str, Any]]] = []

    async def get(self, scan_id: uuid.UUID) -> Any:
        return self.row

    async def add_finished(self, scan_id: uuid.UUID, **kw: Any) -> uuid.UUID:
        if self.refuse:
            raise IntegrityError("insert", {}, Exception("fk_health_scans_snapshot_id"))
        self.inserted.append((scan_id, kw))
        return scan_id

    async def update_one(self, *a: Any, **k: Any) -> None:
        raise AssertionError("a scan row is never updated")


class _Session:
    def __init__(self) -> None:
        self.savepoints = 0

    @asynccontextmanager
    async def begin_nested(self) -> Any:
        self.savepoints += 1
        yield self


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> _Scans:
    holder = _Scans()
    monkeypatch.setattr(
        hooks, "repositories_on", lambda session, tenant: type("U", (), {"health_scans": holder})()
    )
    return holder


def _snapshot_job(**over: Any) -> _Job:
    job = _Job(**over)
    if not job.payload_json:
        job.payload_json = {
            "scan_id": str(job.entity_id),
            "snapshot_id": str(uuid.uuid4()),
            "reason": "manual",
        }
    return job


@pytest.mark.parametrize("status", ["failed", "cancelled", "dead_letter"])
async def test_ended_without_row_writes_one_failed_row(scans: _Scans, status: str) -> None:
    job = _snapshot_job(status=status)
    session = _Session()
    await hooks.on_scan_terminal(session, job, None)  # type: ignore[arg-type]
    assert len(scans.inserted) == 1
    scan_id, kw = scans.inserted[0]
    assert scan_id == job.entity_id
    assert kw["status"] == "failed" and kw["job_run_id"] == job.id
    assert kw["snapshot_id"] == uuid.UUID(job.payload_json["snapshot_id"])
    assert kw["listing_id"] is None and kw["listing_version_id"] is None
    assert session.savepoints == 1


async def test_draft_scan_takes_its_listing_from_the_job(scans: _Scans) -> None:
    listing, version = uuid.uuid4(), uuid.uuid4()
    job = _Job(listing_id=listing)
    job.payload_json = {"scan_id": str(job.entity_id), "listing_version_id": str(version),
                        "reason": "bulk"}  # fmt: skip
    await hooks.on_scan_terminal(_Session(), job, None)  # type: ignore[arg-type]
    ((_, kw),) = scans.inserted
    assert (kw["listing_id"], kw["listing_version_id"], kw["reason"]) == (listing, version, "bulk")


async def test_row_already_there_is_left_alone(scans: _Scans) -> None:
    scans.row = object()
    await hooks.on_scan_terminal(_Session(), _snapshot_job(), None)  # type: ignore[arg-type]
    assert scans.inserted == []


async def test_target_gone_leaves_no_row_and_does_not_raise(
    scans: _Scans, caplog: pytest.LogCaptureFixture
) -> None:
    scans.refuse = True
    session = _Session()
    job = _snapshot_job()
    assert await hooks.record_failed(session, job) is False  # type: ignore[arg-type]
    await hooks.on_scan_terminal(session, job, None)  # type: ignore[arg-type]
    assert scans.inserted == [] and session.savepoints == 2


@pytest.mark.parametrize("status", ["succeeded", "partial", "queued", "running"])
async def test_other_statuses_write_nothing(scans: _Scans, status: str) -> None:
    await hooks.on_scan_terminal(_Session(), _snapshot_job(status=status), None)  # type: ignore[arg-type]
    assert scans.inserted == []


async def test_other_entity_or_bad_payload_writes_nothing(scans: _Scans) -> None:
    await hooks.on_scan_terminal(  # a v2-5 verify scan owns its own row
        _Session(), _snapshot_job(entity_type="optimization_version"), None  # type: ignore[arg-type]
    )
    bad = _Job(payload_json={"scan_id": "x", "reason": "manual"})
    await hooks.on_scan_terminal(_Session(), bad, None)  # type: ignore[arg-type]
    assert scans.inserted == []


async def test_requeue_refused() -> None:
    with pytest.raises(NotEligibleError):
        await hooks.on_scan_requeue(None, _snapshot_job(), _snapshot_job())  # type: ignore[arg-type]


def test_registered() -> None:
    assert TERMINAL_HOOKS[JobKind.HEALTH_SCAN] is hooks.on_scan_terminal
    assert REQUEUE_HOOKS[JobKind.HEALTH_SCAN] is hooks.on_scan_requeue
