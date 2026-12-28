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
from app.repositories.listing_issues import PAGE_LIMIT_MAX
from app.services import monitoring_alerts
from app.services.monitoring.inbox import gone_text
from app.services.monitoring_alerts import _is_alert, alert_out

T = datetime(2026, 12, 23, 21, 0, tzinfo=UTC)


def _row(**kw: Any) -> Any:
    base: dict[str, Any] = {
        "id": uuid.uuid4(),
        "listing_id": uuid.uuid4(),
        "marketplace": "amazon",
        "source": "monitor",
        "error_code": "LISTING_SUPPRESSED",
        "error_class": "compliance_error",
        "marketplace_code": None,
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


def _price(**kw: Any) -> Any:
    base = {
        "source": "amazon_adapter",
        "error_code": "VALUE_NOT_ALLOWED",
        "error_class": "invalid_value",
        "field_path": "facts.selling_price",
        "dedupe_key": "amazon_adapter|facts.selling_price|VALUE_NOT_ALLOWED|1",
    }
    return _row(**{**base, **kw})


def test_an_alert_names_its_kind() -> None:
    """V2 week 2 T45: a marketplace row and a monitor row."""
    assert MonitoringAlertOut.model_validate(alert_out(_price())).kind == "price"
    assert MonitoringAlertOut.model_validate(alert_out(_row())).kind == "hidden"


class _Alerts:
    """`alerts_page` over a fixed list, newest first; it counts its queries."""

    def __init__(self, rows: list[Any]) -> None:
        self.rows = rows
        self.asked: list[dict[str, Any]] = []

    async def alerts_page(self, *, after: Any, limit: int, **kw: Any) -> Any:
        assert 1 <= limit <= PAGE_LIMIT_MAX  # the real one refuses more
        self.asked.append(kw)
        left = [r for r in self.rows if after is None or (r.created_at, r.id) < after]
        if kw.get("sources") is not None:
            left = [r for r in left if r.source in kw["sources"]]
        return left[:limit], len(left) > limit


async def _listed(
    monkeypatch: pytest.MonkeyPatch, rows: list[Any], *, kind: str | None, limit: int, after: Any
) -> tuple[list[dict[str, Any]], Any, _Alerts]:
    repo = _Alerts(rows)

    @asynccontextmanager
    async def uow(*args: Any, **kw: Any) -> Any:
        yield SimpleNamespace(listing_issues=repo)

    monkeypatch.setattr(monitoring_alerts, "tenant_uow", uow)
    principal: Any = SimpleNamespace(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())
    got, cursor = await monitoring_alerts.list_alerts(
        principal, listing_id=None, open_only=True, kind=kind, after=after, limit=limit
    )
    return got, cursor, repo


def _mixed(count: int, every: int) -> list[Any]:
    """`count` marketplace rows, newest first; each `every`th one is about the price."""
    return [
        (
            _price(created_at=T - timedelta(minutes=i))
            if i % every == 0
            else _price(created_at=T - timedelta(minutes=i), field_path="attributes.color")
        )
        for i in range(count)
    ]


async def test_the_kind_filter_walks_every_alert_of_the_kind_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _mixed(950, 9)
    want = [r.id for r in rows if r.field_path == "facts.selling_price"]
    seen: list[uuid.UUID] = []
    after = None
    for _ in range(100):
        got, after, repo = await _listed(monkeypatch, rows, kind="price", limit=20, after=after)
        assert len(got) <= 20 and {g["kind"] for g in got} <= {"price"}
        assert len(repo.asked) <= monitoring_alerts.KIND_READS
        seen += [g["id"] for g in got]
        if after is None:
            break
    assert after is None and seen == want


async def test_a_rare_kind_ends_a_page_early_and_the_cursor_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The number of reads is fixed, so a page can be short, even empty, with more to come."""
    rows = [*_mixed(1500, 5000)[1:], _price(created_at=T - timedelta(days=9))]
    got, after, repo = await _listed(monkeypatch, rows, kind="price", limit=20, after=None)
    assert got == [] and after is not None and len(repo.asked) == monitoring_alerts.KIND_READS
    got, after, _repo = await _listed(monkeypatch, rows, kind="price", limit=20, after=after)
    assert [g["id"] for g in got] == [rows[-1].id] and after is None


async def test_the_kind_filter_finds_the_alerts_of_the_daily_look(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every kind finds exactly the rows that show it, behind more marketplace rows than one page
    may read."""
    before = [_price(created_at=T + timedelta(minutes=i)) for i in range(1, 1100)]
    drop = {"error_code": "LISTING_NOT_BUYABLE", "severity": "warning"}
    rows = [
        *before[::-1],
        _row(),
        _row(**drop, message="Buyers cannot buy this listing on Amazon right now."),
        _row(**drop, message=gone_text()),
        _row(error_code="CONTENT_DRIFT", field_path="asin"),
        _row(error_code="HEALTH_SCORE_DROP"),
        _row(error_code="VALUE_NOT_ALLOWED", field_path="attributes"),
        _price(error_code="MARKETPLACE_UNKNOWN_ERROR", error_class="unknown", field_path="x"),
    ]
    for i, row in enumerate(rows[len(before) :]):
        row.created_at = T - timedelta(minutes=i)
    for kind in ("hidden", "not_for_sale", "gone", "changed", "score"):
        got, after, _repo = await _listed(monkeypatch, rows, kind=kind, limit=20, after=None)
        assert [g["kind"] for g in got] == [kind] and after is None
    found: list[str] = []
    after = None
    for _ in range(9):  # `other` can be a marketplace row or one of ours
        got, after, _repo = await _listed(monkeypatch, rows, kind="other", limit=20, after=after)
        found += [g["source"] for g in got]
        if after is None:
            break
    assert after is None and found == ["monitor", "amazon_adapter"]


async def test_an_unknown_kind_finds_nothing_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    got, after, repo = await _listed(monkeypatch, _mixed(9, 2), kind="new", limit=20, after=None)
    assert (got, after, repo.asked) == ([], None, [])


async def test_no_filter_is_one_read_with_the_monitor_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [_row(created_at=T), *_mixed(3, 2)[1:]]
    got, after, repo = await _listed(monkeypatch, rows, kind=None, limit=2, after=None)
    assert [g["kind"] for g in got] == ["hidden", "wrong_value"] and len(repo.asked) == 1
    assert after == (rows[1].created_at, rows[1].id)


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
