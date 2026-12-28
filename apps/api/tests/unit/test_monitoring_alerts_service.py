"""v2-4 PR-3: the alert body (`alert_out`) and the alert rule of the read service."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from types import SimpleNamespace
from typing import Any

import pytest
from app.api.v1.schemas.monitoring import MonitoringAlertOut, MonitoringEventOut
from app.repositories.listing_health import SnapshotEventRow, SnapshotSide
from app.services import monitoring_alerts
from app.services.monitoring_alerts import _is_alert, alert_out

T = datetime(2026, 12, 23, 21, 0, tzinfo=UTC)


def _row(**kw: Any) -> Any:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "listing_id": uuid.uuid4(),
        "marketplace": "amazon",
        "source": "monitor",
        "error_code": "LISTING_SUPPRESSED",
        "severity": "error",
        "field_path": "listing",
        "dedupe_key": "monitor|listing|LISTING_SUPPRESSED|sku:a|b",
        "message": "Amazon is hiding this listing from search.",
        "occurrences": 2,
        "first_seen_at": T,
        "last_seen_at": T,
        "status": "open",
        "acknowledged_at": None,
        "acknowledged_by_user_id": None,
        "resolution": None,
        "resolved_at": None,
        "created_at": T,
    }
    return SimpleNamespace(**{**base, **kw})


def test_alert_out_validates_and_derives_the_lifecycle() -> None:
    user = uuid.uuid4()
    acked = _row(acknowledged_at=T, acknowledged_by_user_id=user)
    out = MonitoringAlertOut.model_validate(alert_out(acked))
    assert out.lifecycle == "acknowledged" and out.reraised is False
    assert out.seller_sku == "a|b" and out.acknowledged_by == user
    again = alert_out(_row(acknowledged_at=T, last_seen_at=T + timedelta(minutes=1)))
    assert again["lifecycle"] == "open" and again["reraised"] is True
    adapter = _row(source="amazon_adapter", acknowledged_at=T, last_seen_at=T + timedelta(days=1))
    assert alert_out(adapter)["lifecycle"] == "acknowledged"  # a sync repeat, not a re-raise
    assert alert_out(adapter)["reraised"] is False
    closed = alert_out(_row(status="resolved", resolution="marketplace_cleared", resolved_at=T))
    assert closed["lifecycle"] == "resolved"


def test_only_ackable_sources_are_alerts() -> None:
    assert _is_alert(_row(source="monitor"))
    assert _is_alert(_row(source="amazon_adapter"))
    assert not _is_alert(_row(source="health"))
    assert not _is_alert(_row(source="rules_engine"))
    assert not _is_alert(None)
    # a dry run's adapter row is a pre-check finding, never a live alert
    preview = _row(source="amazon_adapter", dedupe_key="amazon_adapter|x|CODE|1|preview")
    assert not _is_alert(preview)


def test_the_preview_suffix_matches_the_dry_run_key() -> None:
    from app.services.issues import PREVIEW_SUFFIX
    from app.services.monitoring_alerts import PREVIEW_SUFFIX as ALERTS_SUFFIX

    assert ALERTS_SUFFIX == PREVIEW_SUFFIX


async def test_the_timeline_tells_a_stop_from_a_hidden_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V2 week 2 T42: the timeline reads the stored issues, as the pass does."""
    asked: dict[str, Any] = {}

    def side(at: datetime, **kw: Any) -> SnapshotSide:
        base: dict[str, Any] = {"field_digests": {}, "normalised_errors": (), "price": None}
        return SnapshotSide(uuid.uuid4(), at, at, b"c", **{**base, **kw})

    class _Repo:
        async def get(self, listing_id: uuid.UUID) -> Any:
            return SimpleNamespace(marketplace="amazon")

        async def pairs_for_listing(self, listing_id: uuid.UUID, **kw: Any) -> Any:
            asked.update(kw)
            read = kw["enforced_of"]
            live = side(T, statuses=("BUYABLE",), suppressed=False, enforced=read([]))
            now = side(
                T + timedelta(days=1),
                statuses=(),
                suppressed=True,
                enforced=read([{"enforcement_actions": ["LISTING_SUPPRESSED"]}]),
            )
            return [SnapshotEventRow(uuid.uuid4(), "S", listing_id, now, live)], False

        def __getattr__(self, name: str) -> Any:
            async def nothing(*args: Any, **kw: Any) -> Any:
                return {} if name in ("last_publish_at", "drift_baselines") else []

            return nothing

    repo = _Repo()

    @asynccontextmanager
    async def uow(*args: Any, **kw: Any) -> Any:
        yield SimpleNamespace(
            listings=repo, listing_snapshots=repo, job_runs=repo, health_scans=repo
        )

    monkeypatch.setattr(monitoring_alerts, "tenant_uow", uow)
    principal: Any = SimpleNamespace(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())
    events, _next = await monitoring_alerts.timeline(principal, uuid.uuid4(), before=None, limit=5)
    assert sorted(e["kind"] for e in events) == ["buyable_lost", "enforced"]
    assert [e["detail"] for e in events if e["kind"] == "enforced"] == [
        {"action": "buying_stopped"}
    ]


async def test_the_timeline_tells_an_asin_change_as_the_pass_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V2 week 2 T52: a known ASIN that became another one, never an unknown one, and not hidden
    by a baseline with the same content."""
    day = timedelta(days=1)
    asins = ["B0A", None, "B0A", "B0B", "B0B"]
    sides = [
        SnapshotSide(
            uuid.uuid4(), T + i * day, T + i * day, b"c", {}, (), ("BUYABLE",), False, None, asin=a
        )
        for i, a in enumerate(asins)
    ]
    account = uuid.uuid4()

    class _Repo:
        async def get(self, listing_id: uuid.UUID) -> Any:
            return SimpleNamespace(marketplace="amazon")

        async def pairs_for_listing(self, listing_id: uuid.UUID, **kw: Any) -> Any:
            rows = [
                SnapshotEventRow(account, "S", listing_id, new, old) for old, new in pairwise(sides)
            ]
            return rows[::-1], False

        async def drift_baselines(self, *args: Any, **kw: Any) -> Any:
            return {"S": sides[0]}

        def __getattr__(self, name: str) -> Any:
            async def nothing(*args: Any, **kw: Any) -> Any:
                return {} if name == "last_publish_at" else []

            return nothing

    repo = _Repo()

    @asynccontextmanager
    async def uow(*args: Any, **kw: Any) -> Any:
        yield SimpleNamespace(
            listings=repo, listing_snapshots=repo, job_runs=repo, health_scans=repo
        )

    monkeypatch.setattr(monitoring_alerts, "tenant_uow", uow)
    principal: Any = SimpleNamespace(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())
    events, _next = await monitoring_alerts.timeline(principal, uuid.uuid4(), before=None, limit=9)
    (event,) = [MonitoringEventOut.model_validate(e) for e in events]
    assert (event.kind, event.severity) == ("asin_changed", "high")
    assert event.occurred_at == sides[3].created_at
    assert event.detail == {"from": "B0A", "to": "B0B"}


async def test_the_timeline_tells_a_lost_fact_as_the_pass_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V2 week 2 T51: on the read that proves it, and not when our own send explains it."""
    account, day = uuid.uuid4(), timedelta(days=1)
    first = T + day
    note = {"had": 1, "since": first.isoformat()}
    whole = {"title": "1", "attributes.size": "1"}
    sides = [
        SnapshotSide(
            uuid.uuid4(),
            T + i * day,
            T + i * day,
            b"c%d" % min(i, 1),
            whole if i == 0 else {"title": "1"},
            (),
            ("BUYABLE",),
            False,
            None,
            missing_facts={} if i == 0 else {"size": {**note, "confirmed": i == 2}},
        )
        for i in range(3)
    ]
    sent: list[datetime] = []

    class _Repo:
        async def get(self, listing_id: uuid.UUID) -> Any:
            return SimpleNamespace(marketplace="amazon")

        async def pairs_for_listing(self, listing_id: uuid.UUID, **kw: Any) -> Any:
            rows = [
                SnapshotEventRow(account, "S", listing_id, new, old) for old, new in pairwise(sides)
            ]
            return rows[::-1], False

        async def drift_baselines(self, *args: Any, **kw: Any) -> Any:
            return {"S": sides[0]}

        async def publishes_between(self, pairs: Any) -> Any:
            return {p for p in pairs if any(p[1] < at <= p[2] for at in sent)}

        def __getattr__(self, name: str) -> Any:
            async def nothing(*args: Any, **kw: Any) -> Any:
                return {} if name == "last_publish_at" else []

            return nothing

    repo = _Repo()

    @asynccontextmanager
    async def uow(*args: Any, **kw: Any) -> Any:
        yield SimpleNamespace(
            listings=repo, listing_snapshots=repo, job_runs=repo, health_scans=repo
        )

    monkeypatch.setattr(monitoring_alerts, "tenant_uow", uow)
    principal: Any = SimpleNamespace(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())
    listing = uuid.uuid4()
    events, _next = await monitoring_alerts.timeline(principal, listing, before=None, limit=9)
    lost, left = [MonitoringEventOut.model_validate(e) for e in events]
    assert (lost.kind, lost.severity, lost.detail) == ("fact_lost", "high", {"fact": "size"})
    assert lost.occurred_at == sides[2].created_at
    assert (left.kind, left.occurred_at) == ("content_changed", first)
    sent.append(first - timedelta(hours=60))
    events, _next = await monitoring_alerts.timeline(principal, listing, before=None, limit=9)
    assert [e["kind"] for e in events] == ["content_changed"]
