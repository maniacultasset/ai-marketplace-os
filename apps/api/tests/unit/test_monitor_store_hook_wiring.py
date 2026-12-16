"""V2-W2 design 6.5: the score-drop store hook is wired into both report writers and is passed
by the scan worker only while monitoring is on for the tenant (both switches).

- `store_report` calls `on_stored(uow, scan_id)` once, after the scan row, its results and its
  issues are written, in the same unit of work; not when the row was already there (a replay);
- `copy_reused` passes the hook through to `store_report`;
- `health_jobs._store_hook` is `on_scan_stored` only with `MONITORING_ENABLED` and
  `LISTING_HEALTH_ENABLED` on, else None (the writers then behave as before).

The SAVEPOINT that keeps the scan when the hook's write is refused is
`test_monitor_score_drop_hook.py` (fake) and `test_monitor_pass_db.py` (database).
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.config import Settings
from app.services.listing_health import report_fields as rf
from app.services.listing_health import store
from app.services.listing_health.findings import FindingSet
from app.services.monitoring.score_drop import on_scan_stored
from app.workers import health_jobs
from app.workers.registry import JobContext
from mkos_schemas.enums import JobKind
from mkos_schemas.health import HealthReport

FIXTURES = Path(__file__).resolve().parents[4] / "packages" / "schemas" / "fixtures"
TENANT = uuid.uuid4()


def _report() -> HealthReport:
    raw = json.loads((FIXTURES / "HealthReport.json").read_text(encoding="utf-8"))
    return HealthReport.model_validate(raw)


@dataclass
class _Scans:
    existing: Any = None
    log: list[str] = field(default_factory=list)

    async def get(self, _scan_id: uuid.UUID) -> Any:
        return self.existing

    async def add_finished(self, scan_id: uuid.UUID, **_columns: Any) -> uuid.UUID:
        self.log.append("scan")
        return scan_id


@dataclass
class _Rows:
    name: str
    log: list[str]

    async def add_many(self, _rows: list[Any]) -> None:
        self.log.append(self.name)


class _Uow:
    def __init__(self, existing: Any = None) -> None:
        self.log: list[str] = []
        self.health_scans = _Scans(existing, self.log)
        self.health_check_results = _Rows("results", self.log)
        self.health_issues = _Rows("issues", self.log)


def _target() -> store.ScanTarget:
    return store.ScanTarget(
        scan_id=uuid.uuid4(), job_id=uuid.uuid4(), reason="monitor", snapshot_id=uuid.uuid4()
    )


def _hook(calls: list[tuple[Any, uuid.UUID]]) -> Any:
    async def hook(uow: Any, scan_id: uuid.UUID) -> None:
        uow.log.append("hook")
        calls.append((uow, scan_id))

    return hook


async def test_store_report_runs_the_hook_after_its_rows_in_the_same_uow() -> None:
    uow, target = _Uow(), _target()
    calls: list[tuple[Any, uuid.UUID]] = []
    written = await store.store_report(
        uow,  # type: ignore[arg-type]
        target,
        _report(),
        digest=b"\x00" * 32,
        cost_usd=Decimal("0"),
        found=FindingSet(findings=()),
        mirror=None,
        on_stored=_hook(calls),
    )
    assert written is True
    assert calls == [(uow, target.scan_id)]
    assert uow.log == ["scan", "results", "issues", "hook"]


async def test_a_replayed_store_runs_no_hook() -> None:
    uow = _Uow(existing=object())
    calls: list[tuple[Any, uuid.UUID]] = []
    written = await store.store_report(
        uow,  # type: ignore[arg-type]
        _target(),
        _report(),
        digest=b"\x00" * 32,
        cost_usd=Decimal("0"),
        found=FindingSet(findings=()),
        mirror=None,
        on_stored=_hook(calls),
    )
    assert written is False and calls == []


async def test_copy_reused_passes_the_hook_through() -> None:
    report = _report()
    source = SimpleNamespace(
        id=uuid.uuid4(),
        report=rf.stored_report(report),
        input_digest=b"\x01" * 32,
        category_pack_version=None,
    )
    uow, target = _Uow(), _target()
    calls: list[tuple[Any, uuid.UUID]] = []
    await store.copy_reused(
        uow,  # type: ignore[arg-type]
        target,
        source,  # type: ignore[arg-type]
        found=FindingSet(findings=()),
        mirror=None,
        on_stored=_hook(calls),
    )
    assert calls == [(uow, target.scan_id)] and uow.log[-1] == "hook"


def _ctx() -> JobContext:
    return JobContext(
        job_run_id=uuid.uuid4(),
        tenant_id=TENANT,
        kind=JobKind.HEALTH_SCAN,
        request_id="req",
        payload={},
    )


@pytest.mark.parametrize(
    ("monitoring", "health", "wired"),
    [("off", "off", False), ("off", "on", False), ("on", "off", False), ("on", "on", True)],
)
def test_the_worker_passes_the_hook_only_while_monitoring_is_on(
    monitoring: str, health: str, wired: bool
) -> None:
    settings = Settings(
        _env_file=None,
        app_env="local",
        monitoring_enabled=monitoring,
        listing_health_enabled=health,
    )
    got = health_jobs._store_hook(_ctx(), settings)
    assert (got is on_scan_stored) is wired
    if not wired:
        assert got is None
