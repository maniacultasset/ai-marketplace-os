"""V2 (v2-0 CODE-PLAN T19, B2; v2-3 T18): the bodies of `health_scan` and `monitor_pass`, with the
unit of work faked. With Listing Health off for the job's tenant (the default) the scan body only
reads in its own unit of work and succeeds with a `persist` that inserts its one `unavailable` row
through `add_finished` (in the wrapper's fenced terminal transaction); it never calls the
pipeline, never reserves budget, and never updates a row; a bad payload fails the job, never
retried; a replay returns the same outcome. v2-3 replaced the v2-0 "no seam" pin: the body now
reaches the pipeline only through `health_seam` (the switch-on paths are
`tests/integration/test_health_scan_job.py`)."""

from __future__ import annotations

import ast
import inspect
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.workers import health_jobs, registry
from app.workers.errors import JobFailed
from app.workers.registry import JobContext
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

TENANT = UUID("22222222-2222-2222-2222-222222222222")
JOB = UUID("33333333-3333-3333-3333-333333333333")
LISTING = UUID("44444444-4444-4444-4444-444444444444")


@dataclass
class _Scans:
    added: dict[UUID, dict[str, Any]] = field(default_factory=dict)

    async def add_finished(self, scan_id: UUID, **kw: Any) -> UUID:
        self.added.setdefault(scan_id, kw)  # ON CONFLICT (id) DO NOTHING
        return scan_id

    async def get(self, scan_id: UUID) -> Any:
        return self.added.get(scan_id)

    def __getattr__(self, name: str) -> Any:  # any other call (an update) is a bug
        raise AssertionError(f"the v2-0 scan body called health_scans.{name}")


class _NoWrite:
    """The body's own unit of work: any scan call there but the replay read writes outside the
    fenced terminal transaction (v2-0c round 1, R1-2)."""

    def __init__(self, scans: _Scans) -> None:
        self._scans = scans

    async def get(self, scan_id: UUID) -> Any:
        return SimpleNamespace(status="unavailable") if scan_id in self._scans.added else None

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the scan body called health_scans.{name} outside persist")


@dataclass
class _World:
    scans: _Scans
    job: Any

    async def persist(self, outcome: Any) -> None:
        """Run the outcome's `persist` as the wrapper's terminal transaction does."""
        if outcome.persist is None:  # a replay: the row is already the outcome
            return

        @asynccontextmanager
        async def savepoint() -> AsyncIterator[None]:
            yield

        session = SimpleNamespace(begin_nested=savepoint)
        await outcome.persist(SimpleNamespace(health_scans=self.scans, session=session))

    @asynccontextmanager
    async def uow(self, tenant_id: UUID) -> AsyncIterator[Any]:
        assert tenant_id == TENANT
        job = self.job

        async def get_by_id(job_id: UUID) -> Any:
            assert job_id == JOB
            return job

        yield SimpleNamespace(
            job_runs=SimpleNamespace(get_by_id=get_by_id), health_scans=_NoWrite(self.scans)
        )


def _job(scan_id: UUID, **kw: Any) -> Any:
    return SimpleNamespace(
        **{
            "entity_type": "health_scan",
            "entity_id": scan_id,
            "listing_id": LISTING,
            "started_at": None,
            **kw,
        }
    )


def _ctx(payload: dict[str, Any], attempt: int = 1) -> JobContext:
    return JobContext(
        job_run_id=JOB,
        tenant_id=TENANT,
        kind=JobKind.HEALTH_SCAN,
        request_id="req-v2-0",
        payload=payload,
        attempt=attempt,
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World(scans=_Scans(), job=None)
    monkeypatch.setattr(health_jobs, "tenant_uow", w.uow)

    async def no_budget(*_args: Any, **_kw: Any) -> Any:
        raise AssertionError("the v2-0 scan body reserved budget")

    from app.workers import budget

    monkeypatch.setattr(budget, "reserve", no_budget)
    return w


async def test_draft_scan_inserts_one_unavailable_row(world: _World) -> None:
    scan_id, version = uuid4(), uuid4()
    world.job = _job(scan_id)
    payload = {"scan_id": str(scan_id), "listing_version_id": str(version), "reason": "manual"}
    outcome = await health_jobs.run_health_scan(_ctx(payload))
    assert (outcome.status, outcome.result) == (
        "succeeded",
        {"status": "unavailable", "scan_id": str(scan_id)},
    )
    assert outcome.zero_reservation and outcome.persist is not None
    assert world.scans.added == {}  # the body itself writes nothing (R1-2)
    await world.persist(outcome)
    assert world.scans.added == {
        scan_id: {
            "reason": "manual",
            "status": "unavailable",
            "listing_id": LISTING,
            "listing_version_id": version,
            "snapshot_id": None,
            "job_run_id": JOB,
        }
    }
    # a replay (attempt 2) writes nothing new and returns the same outcome
    again = await health_jobs.run_health_scan(_ctx(payload, attempt=2))
    await world.persist(again)
    assert again.result == outcome.result and len(world.scans.added) == 1


async def test_snapshot_scan_names_no_listing(world: _World) -> None:
    scan_id, snapshot = uuid4(), uuid4()
    world.job = _job(scan_id, listing_id=None)
    outcome = await health_jobs.run_health_scan(
        _ctx({"scan_id": str(scan_id), "snapshot_id": str(snapshot), "reason": "monitor"})
    )
    await world.persist(outcome)
    added = world.scans.added[scan_id]
    assert (added["listing_id"], added["snapshot_id"], added["listing_version_id"]) == (
        None,
        snapshot,
        None,
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"listing_version_id": str(uuid4()), "reason": "manual"},  # no scan id
        {"scan_id": None, "listing_version_id": str(uuid4()), "reason": "manual"},
        {"scan_id": "not-a-uuid", "listing_version_id": str(uuid4()), "reason": "manual"},
        {"scan_id": "SCAN", "reason": "manual"},  # neither target
        {
            "scan_id": "SCAN",
            "listing_version_id": str(uuid4()),
            "snapshot_id": str(uuid4()),
            "reason": "manual",
        },  # both
        {"scan_id": "SCAN", "listing_version_id": "x", "reason": "manual"},
        {"scan_id": "SCAN", "snapshot_id": str(uuid4()), "reason": "nightly"},
        {"scan_id": "SCAN", "snapshot_id": str(uuid4())},
    ],
)
async def test_bad_payload_fails_without_a_retry(world: _World, payload: dict[str, Any]) -> None:
    scan_id = uuid4()
    world.job = _job(scan_id)
    body = {k: (str(scan_id) if v == "SCAN" else v) for k, v in payload.items()}
    with pytest.raises(JobFailed) as failed:
        await health_jobs.run_health_scan(_ctx(body))
    assert failed.value.report.error_code is ErrorCode.INTERNAL_ERROR
    assert world.scans.added == {}


@pytest.mark.parametrize(
    "job",
    [
        None,
        {"entity_id": uuid4()},  # the payload's scan id is not the job's entity
        {"entity_type": "listing"},
        {"listing_id": None},  # a draft scan job without its listing
    ],
)
async def test_scan_id_must_be_the_jobs_entity(world: _World, job: dict[str, Any] | None) -> None:
    scan_id = uuid4()
    world.job = None if job is None else _job(scan_id, **job)
    with pytest.raises(JobFailed):
        await health_jobs.run_health_scan(
            _ctx({"scan_id": str(scan_id), "listing_version_id": str(uuid4()), "reason": "manual"})
        )
    assert world.scans.added == {}


async def test_monitor_pass_is_unavailable_and_writes_nothing(world: _World) -> None:
    outcome = await health_jobs.run_monitor_pass(_ctx({}))
    assert (outcome.status, outcome.result) == ("succeeded", {"status": "unavailable"})
    assert world.scans.added == {}


def test_body_reaches_the_pipeline_only_through_the_seam() -> None:
    """v2-3 T18 (replaces v2-0's "never reach the pipeline or the budget" pin): the scan body
    calls the engine only through `health_seam`, never `mkos_pipeline` itself."""
    tree = ast.parse(Path(inspect.getfile(health_jobs)).read_text(encoding="utf-8"))
    modules = {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)} | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert not any(m.startswith("mkos_pipeline") for m in modules), modules
    assert "app.workers" in modules  # `from app.workers import health_seam`


def test_both_kinds_are_registered() -> None:
    from app.workers.tasks import register_bodies

    saved = dict(registry.REGISTRY)
    try:
        registry.REGISTRY.clear()
        register_bodies()
        assert registry.body_for(JobKind.HEALTH_SCAN) is health_jobs.run_health_scan
        assert registry.body_for(JobKind.MONITOR_PASS) is health_jobs.run_monitor_pass
    finally:
        registry.REGISTRY.clear()
        registry.REGISTRY.update(saved)
