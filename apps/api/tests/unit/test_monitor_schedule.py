"""v2-4 PR-2: `schedule_monitor_pass` queues one `monitor_pass` per account a day, only for the
tenants monitoring is on for (both switches); a switched-off tenant gets nothing."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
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


# ---- V2 week 2, T40: the sweep that gives a watched listing its missing slot ----


class _WatchedListings:
    found: ClassVar[list[tuple[uuid.UUID, uuid.UUID]]] = []
    asked: ClassVar[list[dict[str, Any]]] = []
    slots: ClassVar[dict[uuid.UUID, Any]] = {}
    locked: ClassVar[set[uuid.UUID]] = set()
    broken: ClassVar[set[uuid.UUID]] = set()

    def __init__(self, session: Any, tenant_id: uuid.UUID) -> None:
        self.tenant_id = tenant_id

    async def lock_watched_without_slot(self, listing_id: uuid.UUID) -> Any:
        if listing_id in self.broken:
            raise RuntimeError("one bad listing")
        return None if listing_id in self.locked else object()

    async def set_columns(self, listing_id: uuid.UUID, **values: Any) -> bool:
        assert set(values) == {"next_sync_at"}
        self.slots[listing_id] = values["next_sync_at"].offset
        return True


def _install_sweep(
    monkeypatch: pytest.MonkeyPatch, health: str, found: list[tuple[uuid.UUID, uuid.UUID]]
) -> None:
    from app.repositories import listings

    _install(monkeypatch, "on")
    settings = Settings(
        _env_file=None,
        app_env="local",
        listing_health_enabled=health,
        v2_pilot_tenant_ids={PILOT},
    )
    monkeypatch.setattr(periodic, "get_settings", lambda: settings)

    async def without_slot(session: Any, **kw: Any) -> list[tuple[uuid.UUID, uuid.UUID]]:
        _WatchedListings.asked.append(kw)
        return found

    monkeypatch.setattr(listings, "watched_without_slot", without_slot, raising=False)
    monkeypatch.setattr(listings, "ListingRepository", _WatchedListings)
    _WatchedListings.asked, _WatchedListings.slots = [], {}
    _WatchedListings.locked, _WatchedListings.broken = set(), set()


async def test_the_sweep_spreads_the_missing_slots_over_the_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = [(PILOT, uuid.uuid4()) for _ in range(20)]
    _install_sweep(monkeypatch, "on", found)
    _WatchedListings.locked = {found[0][1]}  # another transaction holds it, or it has a slot now
    _WatchedListings.broken = {found[1][1]}  # one that fails never stops the others
    assert await periodic.fill_watch_slots() == 18
    slots = list(_WatchedListings.slots.values())
    assert len(slots) == 18 and all(timedelta(0) <= s < timedelta(hours=24) for s in slots)
    assert max(slots) - min(slots) > timedelta(hours=1)
    (asked,) = _WatchedListings.asked
    assert asked["limit"] == periodic.WATCH_BATCH and asked["tenants"] is None


async def test_the_sweep_asks_only_for_the_brands_that_are_watched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_sweep(monkeypatch, "pilot", [])
    await periodic.fill_watch_slots()
    assert [a["tenants"] for a in _WatchedListings.asked] == [frozenset({PILOT})]
    _install_sweep(monkeypatch, "off", [])
    assert await periodic.fill_watch_slots() == 0
    assert _WatchedListings.asked == []  # off everywhere: no cross-tenant read


async def test_a_broken_sweep_never_stops_the_scheduler(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.repositories import listings

    _install_sweep(monkeypatch, "on", [])
    calls: list[str] = []

    async def broken() -> int:
        calls.append("sweep")
        raise RuntimeError("the sweep failed")

    async def none_due(session: Any, **kw: Any) -> list[Any]:
        calls.append("due")
        return []

    monkeypatch.setattr(periodic, "fill_watch_slots", broken)
    monkeypatch.setattr(listings, "due_for_sync", none_due)
    assert await periodic.schedule_status_sync() == 0
    assert calls == ["due", "sweep"]
