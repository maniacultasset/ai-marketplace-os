"""v2-4 PR-2: `schedule_monitor_pass` queues one `monitor_pass` per account a day, only for the
tenants monitoring is on for (both switches); a switched-off tenant gets nothing."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, ClassVar

import pytest
from app.core.config import Settings
from app.repositories import listing_health
from app.workers import periodic
from app.workers.monitor_jobs import monitor_job_key
from mkos_schemas.enums import JobKind

PILOT, OTHER = uuid.uuid4(), uuid.uuid4()
A1, A2 = uuid.uuid4(), uuid.uuid4()
NOW = datetime(2026, 12, 23, 21, 0, tzinfo=UTC)


class _Jobs:
    made: ClassVar[list[Any]] = []
    reads: ClassVar[int] = 0

    def __init__(self, session: Any, tenant_id: uuid.UUID) -> None:
        self.tenant_id = tenant_id

    async def enqueue(self, spec: Any) -> Any:
        _Jobs.made.append((self.tenant_id, spec))
        return type("E", (), {"created": True})()


def _install(monkeypatch: pytest.MonkeyPatch, monitoring: str) -> None:
    settings = Settings(
        _env_file=None,
        app_env="local",
        monitoring_enabled=monitoring,
        listing_health_enabled="on",
        v2_pilot_tenant_ids={PILOT},
    )
    monkeypatch.setattr(periodic, "get_settings", lambda: settings)

    @asynccontextmanager
    async def scope(*_: Any, **__: Any) -> Any:
        yield None

    async def targets(session: Any, marketplaces: Any) -> list[tuple[uuid.UUID, uuid.UUID]]:
        _Jobs.reads += 1
        return [(PILOT, A1), (OTHER, A2)]

    monkeypatch.setattr(periodic, "platform_scope", scope)
    monkeypatch.setattr(periodic, "unit_of_work", scope)
    monkeypatch.setattr(listing_health, "monitor_targets", targets)
    monkeypatch.setattr(periodic, "JobRunRepository", _Jobs)
    _Jobs.made = []
    _Jobs.reads = 0


async def test_switch_off_queues_nothing_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, "off")
    assert await periodic.schedule_monitor_pass(NOW) == 0
    assert _Jobs.made == [] and _Jobs.reads == 0  # no cross-tenant read while it is off


async def test_pilot_queues_one_keyed_pass_for_the_pilot_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install(monkeypatch, "pilot")
    assert await periodic.schedule_monitor_pass(NOW) == 1
    ((tenant, spec),) = _Jobs.made
    assert tenant == PILOT and spec.kind is JobKind.MONITOR_PASS
    assert spec.entity_type == "monitor_pass" and spec.entity_id == A1
    assert spec.created_by is None
    assert spec.payload == {"marketplace_account_id": str(A1)}
    assert spec.job_key == monitor_job_key(A1, "2026-12-23")


def test_the_periodic_runs_daily() -> None:
    cron, _fn, _ctx = periodic.PERIODIC["schedule_monitor_pass"]
    assert cron == "0 21 * * *"


def test_monitoring_possible() -> None:
    from app.services.monitoring.gate import monitoring_possible

    def settings(monitoring: str, health: str, pilots: set[uuid.UUID]) -> Settings:
        return Settings(
            _env_file=None,
            app_env="local",
            monitoring_enabled=monitoring,
            listing_health_enabled=health,
            v2_pilot_tenant_ids=pilots,
        )

    assert monitoring_possible(settings("on", "on", set()))
    assert monitoring_possible(settings("pilot", "on", {PILOT}))
    assert monitoring_possible(settings("on", "pilot", {PILOT}))
    assert not monitoring_possible(settings("pilot", "on", set()))  # no pilot tenant
    assert not monitoring_possible(settings("off", "on", {PILOT}))
    assert not monitoring_possible(settings("on", "off", {PILOT}))
