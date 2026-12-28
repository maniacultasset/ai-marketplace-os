"""v2-4 PR-2 (V2-W2 design 4, 5.3, 6.4, 8): the monitoring pass on a fake unit of work.

- the gate stops it before any read; an inactive account stops it after one;
- an unchanged daily row gives no event, no Inbox write, no scan and no budget read
  (DOC 2.14: unchanged listings make no model call);
- a release-boundary pair (NULL-era row, then a train-era row with a new content digest) gives
  no monitor row and no scan;
- a drift on any content path opens one `CONTENT_DRIFT` row and asks one `monitor` scan of the
  SKU's latest snapshot with no user; it never writes `agent_runs`.
"""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from app.adapters.snapshots import SnapshotRead
from app.core.config import Settings
from app.repositories.listing_health import (
    LatestSnapshot,
    MonitoredSku,
    SnapshotEventRow,
    SnapshotSide,
)
from app.services import listing_snapshots
from app.workers import monitor_jobs
from app.workers.registry import JobContext
from mkos_schemas.enums import JobKind

TENANT, ACCOUNT, LISTING, JOB = (uuid.uuid4() for _ in range(4))
NOW = datetime(2026, 12, 23, 21, 0, tzinfo=UTC)
SKU = "SKU-1"
H1, H2 = "1" * 64, "2" * 64
MAP = {"title": H1, "bullets[0]": H1, "price": H1, "status": H1}


def _side(at: datetime, **kw: Any) -> SnapshotSide:
    base: dict[str, Any] = {
        "snapshot_id": uuid.uuid4(),
        "created_at": at,
        "fetched_at": at,
        "content_digest": b"c1",
        "field_digests": dict(MAP),
        "normalised_errors": (),
        "statuses": ("BUYABLE",),
        "suppressed": False,
        "price": "499.00",
    }
    return SnapshotSide(**{**base, **kw})


class _Repo:
    def __init__(self, world: _World) -> None:
        self.world = world

    def __getattr__(self, name: str) -> Any:
        async def call(*args: Any, **kw: Any) -> Any:
            self.world.calls.append(name)
            self.world.kwargs[name] = kw
            return self.world.answer(name, *args, **kw)

        return call


class _World:
    def __init__(self, rows: list[SnapshotEventRow], latest: SnapshotSide) -> None:
        self.rows, self.latest = rows, latest
        self.calls: list[str] = []
        self.kwargs: dict[str, dict[str, Any]] = {}
        self.upserts: list[Any] = []
        self.scans: list[Any] = []
        self.account_status = "active"
        self.open_rows: list[Any] = []
        self.baselines: dict[str, SnapshotSide] = {}
        self.closed: list[tuple[uuid.UUID, str]] = []
        self.texts: list[tuple[uuid.UUID, str]] = []
        self.seen: dict[str, datetime] = {}
        self.platform_committed = Decimal(0)
        self.pending: Any = None
        self.history: list[SnapshotSide] = []  # every stored row of the SKU, oldest first
        self.passes: list[datetime] = []  # the watermarks of the earlier passes

    def answer(self, name: str, *args: Any, **kw: Any) -> Any:
        answers: dict[str, Any] = {
            "db_now": NOW,
            "latest_monitor_watermark": NOW - timedelta(days=1),
            "latest_monitor_pending": self.pending,
            "changed_since": self.rows,
            "latest_suppressed": [],
            "published_skus": {SKU: LISTING},
            "monitored_latest": [MonitoredSku(SKU, LISTING, self.latest.created_at)],
            "publishes_between": set(),
            "latest_sides": {SKU: self.latest},
            "last_publish_at": {},
            "seen_at": self.seen,
            "open_for_source": self.open_rows,
            "drift_baselines": self.baselines,
            "scanned_snapshot_ids": set(),
            "health_scan_spend": Decimal("0"),
            "count_live": 0,
            "missing_facts_history": {
                SKU: [(s.created_at, s.missing_facts) for s in self.history if s.missing_facts]
            },
            "asin_history": {SKU: [(s.created_at, s.asin) for s in self.history]},
            "monitor_watermarks": self.passes,
            "scan_cap": Decimal("1.00"),
            "active_by_id": type(
                "A", (), {"id": ACCOUNT, "marketplace": "amazon", "status": self.account_status}
            )(),
        }
        if name == "upsert_open":
            self.upserts.append(args[0])
            return args[0], True
        if name == "close_open":
            self.closed.append((args[0], args[1]))
            return True
        if name == "set_open_message":
            self.texts.append((args[0], args[1]))
            return True
        return answers[name]


class _Uow:
    def __init__(self, world: _World) -> None:
        repo = _Repo(world)
        for name in (
            "job_runs",
            "listing_snapshots",
            "listing_items",
            "listing_issues",
            "health_scans",
            "budget",
            "marketplace_accounts",
        ):
            setattr(self, name, repo)


def _ctx() -> JobContext:
    return JobContext(
        job_run_id=JOB,
        tenant_id=TENANT,
        kind=JobKind.MONITOR_PASS,
        request_id="req",
        payload={"marketplace_account_id": str(ACCOUNT)},
    )


def _install(monkeypatch: pytest.MonkeyPatch, world: _World, *, monitoring: str = "on") -> None:
    settings = Settings(
        _env_file=None,
        app_env="local",
        monitoring_enabled=monitoring,
        listing_health_enabled="on",
    )
    monkeypatch.setattr(monitor_jobs, "get_settings", lambda: settings)

    @asynccontextmanager
    async def fake_uow(tenant_id: uuid.UUID) -> Any:
        assert tenant_id == TENANT
        yield _Uow(world)

    monkeypatch.setattr(monitor_jobs, "tenant_uow", fake_uow)

    async def fake_request_scans(uow: Any, targets: Any, **kw: Any) -> list[Any]:
        world.scans.append((targets, kw))
        return []

    monkeypatch.setattr(monitor_jobs, "request_scans", fake_request_scans)

    async def fake_platform(day: Any, reservation: Decimal) -> Decimal:
        world.calls.append("platform_scan_committed")
        return world.platform_committed

    monkeypatch.setattr(monitor_jobs, "platform_scan_committed", fake_platform)


def _row(previous: SnapshotSide | None, new: SnapshotSide) -> SnapshotEventRow:
    return SnapshotEventRow(ACCOUNT, SKU, LISTING, new, previous)


PREV = _side(NOW - timedelta(days=1, hours=1))


async def test_switch_off_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World([], PREV)
    _install(monkeypatch, world, monitoring="off")
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result == {"stopped": "switch_off"}
    assert world.calls == []


async def test_inactive_account_stops(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World([], PREV)
    world.account_status = "revoked"
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result == {"stopped": "account_inactive"}
    assert world.calls == ["active_by_id"]


async def test_an_unchanged_listing_makes_no_model_call(monkeypatch: pytest.MonkeyPatch) -> None:
    daily = _side(NOW - timedelta(hours=1))
    world = _World([_row(PREV, daily)], daily)
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None and outcome.result["events"] == {}
    assert world.upserts == [] and world.scans == []
    # no budget read and no reservation: nothing to re-score
    assert "health_scan_spend" not in world.calls and "scan_cap" not in world.calls
    assert outcome.result["rescans_enqueued"] == 0 and outcome.result["skus_stale"] == 0
    assert outcome.result["watermark"] == NOW.isoformat()


async def test_release_boundary_gives_no_monitor_row(monkeypatch: pytest.MonkeyPatch) -> None:
    null_era = _side(
        PREV.created_at, field_digests=None, normalised_errors=None, content_digest=b"old"
    )
    train = _side(NOW - timedelta(hours=1), content_digest=b"new")
    world = _World([_row(null_era, train)], train)
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None
    assert outcome.result["events"] == {"content_changed": 1}
    assert world.upserts == [] and world.scans == []


async def test_drift_opens_one_row_and_one_monitor_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    drifted = _side(
        NOW - timedelta(hours=1), content_digest=b"c2", field_digests={**MAP, "title": H2}
    )
    world = _World([_row(PREV, drifted)], drifted)
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None
    assert outcome.result["events"] == {"content_drift": 1}
    (row,) = world.upserts
    assert row.error_code == "CONTENT_DRIFT" and row.source == "monitor"
    assert row.auto_fixable is False and row.job_id == JOB
    ((targets, kw),) = world.scans
    assert [t.snapshot_id for t in targets] == [drifted.snapshot_id]
    assert kw["user_id"] is None and kw["system_reason"] == "monitor"
    assert outcome.result["rescans_enqueued"] == 1
    assert "insert" not in world.calls  # never an agent_runs write
    # only the monitor's own scans count as done: a manual scan's fresh read may have written the
    # drifted row first, and only a `monitor` scan raises a score drop
    assert world.kwargs["scanned_snapshot_ids"] == {"reason": "monitor"}


async def test_a_used_up_platform_share_skips_the_rescan(monkeypatch: pytest.MonkeyPatch) -> None:
    """The monitor never queues past its half of the platform scan budget (every tenant's
    spend, reservations and queued scans): the drift still opens, the rescan is skipped."""
    drifted = _side(
        NOW - timedelta(hours=1), content_digest=b"c2", field_digests={**MAP, "title": H2}
    )
    world = _World([_row(PREV, drifted)], drifted)
    _install(monkeypatch, world)
    world.platform_committed = (
        Settings(_env_file=None, app_env="local").health_scan_daily_budget_usd / 2
    )
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None
    assert len(world.upserts) == 1 and world.scans == []
    assert outcome.result["rescans_skipped"] == {"share": 1}
    assert "platform_scan_committed" in world.calls
    # the skipped pick is kept for the next pass, which offers it again
    (left,) = outcome.result["pending_rescans"]
    assert left["seller_sku"] == SKU and left["snapshot_id"] == str(drifted.snapshot_id)
    world2 = _World([], drifted)
    world2.pending = outcome.result["pending_rescans"]
    _install(monkeypatch, world2)
    again = await monitor_jobs.run_monitor_pass(_ctx())
    assert again.result is not None and again.result["rescans_enqueued"] == 1
    assert again.result["pending_rescans"] == []
    ((targets, _kw),) = world2.scans
    assert [t.snapshot_id for t in targets] == [drifted.snapshot_id]


async def test_drift_on_a_path_kuinn_never_wrote_still_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Design 5.3 (review P2): drift counts every `CONTENT_PATHS` key, not only the paths the
    listing's version wrote."""
    drifted = _side(
        NOW - timedelta(hours=1),
        content_digest=b"c2",
        field_digests={**MAP, "attributes.material": H2, "description": H2},
    )
    before = _side(PREV.created_at, field_digests={**MAP, "attributes.material": H1})
    world = _World([_row(before, drifted)], drifted)
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None
    assert outcome.result["events"] == {"content_drift": 1}
    (row,) = world.upserts
    assert row.error_code == "CONTENT_DRIFT" and row.field_path == "attributes"
    assert "get" not in world.calls  # no listing, version or template read


def test_window_bounds() -> None:
    after, until = monitor_jobs._window(None, NOW)
    assert until == NOW and after == NOW - timedelta(hours=26)
    after, _ = monitor_jobs._window(NOW - timedelta(hours=24), NOW)
    assert after == NOW - timedelta(hours=24, minutes=10)
    after, _ = monitor_jobs._window(NOW - timedelta(days=90), NOW)
    assert after == NOW - timedelta(days=30)


async def test_content_back_at_the_baseline_closes_the_drift_and_never_reraises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Design 5.4 rule 1: the drifted row, then a fresh row back at the baseline. The pair
    looks like a title change, but it is our content returning: no new drift, and the open
    alert closes on that fresh row."""
    baseline = _side(NOW - timedelta(days=3), content_digest=b"ours")
    drifted = _side(PREV.created_at, content_digest=b"theirs", field_digests={**MAP, "title": H2})
    back = _side(NOW - timedelta(hours=1), content_digest=b"ours")
    world = _World([_row(drifted, back)], back)
    alert = type(
        "R",
        (),
        {
            "id": uuid.uuid4(),
            "listing_id": LISTING,
            "error_code": "CONTENT_DRIFT",
            "dedupe_key": f"monitor|content.title|CONTENT_DRIFT|sku:{SKU}",
            "last_seen_at": NOW - timedelta(hours=2),
        },
    )()
    world.open_rows.append(alert)
    world.baselines[SKU] = baseline
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None
    assert outcome.result["events"] == {"content_changed": 1}
    assert world.upserts == [] and world.scans == []
    assert world.closed == [(alert.id, "revalidated_clean")]


async def test_an_overlap_row_the_last_pass_counted_is_not_raised_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The window reaches 10 minutes before the stored watermark (a late-committing row); a
    drift there that the previous pass already raised must not repeat (no `occurrences` bump,
    no `reraised` on an acknowledged alert). Guard-must-fail: pass `after` as the watermark."""
    watermark = NOW - timedelta(days=1)
    drifted = _side(
        watermark - timedelta(minutes=5), content_digest=b"c2", field_digests={**MAP, "title": H2}
    )
    world = _World([_row(PREV, drifted)], drifted)
    world.seen[f"monitor|content.title|CONTENT_DRIFT|sku:{SKU}"] = watermark + timedelta(seconds=1)
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None and outcome.result["events"] == {"content_drift": 1}
    assert world.upserts == []


async def test_an_open_alert_follows_the_stock_without_a_second_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V2 week 2 T43: no event between two reads that are both not buyable, yet the reason moved."""
    off = {"statuses": ("DISCOVERABLE",), "normalised_errors": ()}
    before = _side(NOW - timedelta(hours=20), stock=0, **off)
    after = _side(NOW - timedelta(hours=1), stock=5, **off)
    world = _World([_row(before, after)], after)
    world.open_rows = [
        SimpleNamespace(
            id=(alert := uuid.uuid4()),
            listing_id=LISTING,
            error_code="LISTING_NOT_BUYABLE",
            dedupe_key=f"monitor|listing|LISTING_NOT_BUYABLE|sku:{SKU}",
            last_seen_at=NOW - timedelta(hours=19),
            message="This listing is out of stock on Amazon.",
        )
    ]
    _install(monkeypatch, world)
    await monitor_jobs.run_monitor_pass(_ctx())
    ((issue_id, text),) = world.texts
    assert issue_id == alert and "had stock" in text
    assert world.upserts == [] and world.closed == [] and world.scans == []
    assert world.kwargs["latest_sides"]["stock_of"]([{"offerType": "STOCK", "quantity": 5}]) == 5


async def test_a_watched_read_opens_the_alert_and_starts_no_paid_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """V2 week 2 T40, the money guard: the listing is edited, refused or blocked, so a new score of
    the copy on Amazon is not asked for. The change is still told."""
    drifted = _side(
        NOW - timedelta(hours=1), content_digest=b"c2", field_digests={**MAP, "title": H2}
    )
    world = _World([replace(_row(PREV, drifted), origin="monitor")], drifted)
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None
    assert [r.error_code for r in world.upserts] == ["CONTENT_DRIFT"]
    assert world.scans == [] and outcome.result["rescans_enqueued"] == 0
    assert outcome.result["pending_rescans"] == []
    assert "health_scan_spend" not in world.calls  # nothing asked, nothing reserved


# ---- V2 week 2, T42: what Amazon stopped ----

STOPPED: dict[str, Any] = {
    "suppressed": True,
    "statuses": (),
    "enforced": {"buying_stopped": "Reason text"},
}


async def test_a_stopped_listing_gives_one_alert_and_no_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _side(NOW - timedelta(hours=1), **STOPPED)
    world = _World([_row(replace(PREV, enforced={}), now)], now)
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None
    (row,) = world.upserts
    assert row.error_code == "LISTING_NOT_BUYABLE" and row.message.endswith("Reason text")
    assert outcome.result["events"] == {"buyable_lost": 1, "enforced": 1}
    assert world.scans == []
    # every read of the pass loads the saved actions, through the registry
    issues = [{"enforcement_actions": ["LISTING_SUPPRESSED"], "message": "Why"}]
    for name in ("changed_since", "latest_sides"):
        assert world.kwargs[name]["enforced_of"](issues) == {"buying_stopped": "Why"}


async def test_old_rows_give_no_false_alert_after_release(monkeypatch: pytest.MonkeyPatch) -> None:
    acts = {"catalog_removed": "Why", "value_rejected": "Why"}
    now = _side(NOW - timedelta(hours=1), enforced=acts)
    world = _World([_row(replace(PREV, enforced=acts), now)], now)
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None and outcome.result["events"] == {}
    assert world.upserts == []


@pytest.mark.parametrize("owed", ["an_event", "a_leftover"])
async def test_a_scan_owed_from_before_the_edit_never_reads_a_watched_row(
    monkeypatch: pytest.MonkeyPatch, owed: str
) -> None:
    """The pick lands on the SKU's newest row; when a watched read stored that one, no paid scan."""
    drifted = _side(
        NOW - timedelta(hours=9), content_digest=b"c2", field_digests={**MAP, "title": H2}
    )
    watched = replace(drifted, snapshot_id=uuid.uuid4(), created_at=NOW - timedelta(hours=1))
    looked = replace(_row(drifted, watched), origin="monitor")
    world = _World([looked] if owed == "a_leftover" else [_row(PREV, drifted), looked], watched)
    if owed == "a_leftover":
        world.pending = [
            {
                "seller_sku": SKU,
                "snapshot_id": str(drifted.snapshot_id),
                "severity": "high",
                "kuinn": True,
            }
        ]
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None
    assert world.scans == [] and outcome.result["pending_rescans"] == []


# ---- V2 week 2, T52: Amazon shows the SKU under another product number (ASIN) ----

ASIN_KEY = f"monitor|asin|CONTENT_DRIFT|sku:{SKU}"
A1, B1, C1 = "B0AAAAAAAA", "B0BBBBBBBB", "B0CCCCCCCC"
Read = tuple[float, str | None]  # hours before NOW, the ASIN read


def _alert(field: str, raised_at: datetime, seen_at: datetime | None = None) -> Any:
    return SimpleNamespace(
        id=uuid.uuid4(),
        listing_id=LISTING,
        error_code="CONTENT_DRIFT",
        dedupe_key=f"monitor|{field}|CONTENT_DRIFT|sku:{SKU}",
        first_seen_at=raised_at,
        last_seen_at=seen_at or raised_at,
        message="",
    )


async def _asin_pass(
    monkeypatch: pytest.MonkeyPatch,
    *reads: Read,
    window: int = 1,
    alerts: tuple[Any, ...] = (),
    passes: tuple[float, ...] = (24,),
    baseline: str | None = A1,
    published: float | None = None,
) -> tuple[_World, dict[str, Any]]:
    """One pass over the SKU's stored `reads`, of which the last `window` are in its window. Every
    read has the same content; the drift baseline is always set, as on the live server."""
    sides = [_side(NOW - timedelta(hours=h), asin=asin) for h, asin in reads]
    rows = [_row(sides[i - 1], sides[i]) for i in range(len(sides) - window, len(sides)) if i > 0]
    world = _World(rows, sides[-1])
    world.history = sides
    world.passes = [NOW - timedelta(hours=h) for h in passes]
    world.open_rows = list(alerts)
    world.baselines = {SKU: _side(NOW - timedelta(days=30), asin=baseline)}
    if published is not None:
        at = NOW - timedelta(hours=published)
        answer = world.answer
        monkeypatch.setattr(
            world,
            "answer",
            lambda name, *a, **kw: (
                {LISTING: at}
                if name == "last_publish_at"
                else set(a[0]) if name == "publishes_between" else answer(name, *a, **kw)
            ),
        )
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None
    # never a paid step, whatever the reads say
    assert world.scans == [] and outcome.result["rescans_enqueued"] == 0
    assert outcome.result["pending_rescans"] == []
    return world, outcome.result


@pytest.mark.parametrize("published", [None, 2.0])
async def test_a_changed_asin_opens_one_alert_and_no_scan(
    monkeypatch: pytest.MonkeyPatch, published: float | None
) -> None:
    """Also after our own publish: Kuinn sends no ASIN, so the change is never ours."""
    world, result = await _asin_pass(monkeypatch, (25, A1), (1, B1), published=published)
    assert result["events"] == {"asin_changed": 1}
    (row,) = world.upserts
    assert (row.error_code, row.field_path, row.dedupe_key) == ("CONTENT_DRIFT", "asin", ASIN_KEY)
    assert (row.severity, row.auto_fixable, row.fix_action) == ("warning", False, None)
    assert "Check the listing on Amazon." in row.message
    assert A1 not in row.message and B1 not in row.message
    assert world.closed == []


async def test_a_changed_asin_stays_open_until_the_old_one_is_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alert = _alert("asin", NOW - timedelta(hours=24))
    first: tuple[Read, ...] = ((49, A1), (25, B1))
    world, result = await _asin_pass(monkeypatch, *first, (1, B1), alerts=(alert,))
    assert result["events"] == {} and world.closed == [] and world.upserts == []
    # an unknown one says nothing about the old one
    world, _ = await _asin_pass(monkeypatch, *first, (1, None), alerts=(alert,))
    assert world.closed == [] and world.upserts == []
    # our own publish proves nothing: the drift baseline moves, the ASIN is still the wrong one
    world, _ = await _asin_pass(
        monkeypatch, *first, (1, B1), alerts=(alert,), baseline=B1, published=2
    )
    assert world.closed == [] and world.upserts == []
    # a third one is one more change of the same alert
    world, _ = await _asin_pass(monkeypatch, *first, (1, C1), alerts=(alert,))
    assert world.closed == [] and [r.dedupe_key for r in world.upserts] == [ASIN_KEY]
    # back: closed, and the way back raises nothing, whatever the baseline holds
    for baseline in (A1, B1, None):
        world, result = await _asin_pass(
            monkeypatch, *first, (1, A1), alerts=(alert,), baseline=baseline
        )
        assert world.closed == [(alert.id, "revalidated_clean")] and world.upserts == []
        assert result["inbox_closed"] == 1 and result["inbox_opened"] == 0


async def test_the_asin_from_before_the_first_raise_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A to B raised it, B to C repeated it: B is no way back, A is."""
    alert = _alert("asin", NOW - timedelta(hours=48), NOW - timedelta(hours=24))
    reads: tuple[Read, ...] = ((73, A1), (49, B1), (25, C1))
    ask: dict[str, Any] = {"alerts": (alert,), "passes": (72, 48, 24)}
    world, _ = await _asin_pass(monkeypatch, *reads, (1, B1), **ask)
    assert world.closed == []
    world, _ = await _asin_pass(monkeypatch, *reads, (1, A1), **ask)
    assert world.closed == [(alert.id, "revalidated_clean")]


async def test_two_changes_before_one_pass_go_back_to_the_first_asin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # there and back before any pass saw it: nothing to tell
    world, result = await _asin_pass(monkeypatch, (25, A1), (5, B1), (1, A1), window=2)
    assert result["events"] == {"asin_changed": 2} and world.upserts == []
    # two new ones in one window are one alert, and only A closes it later
    world, _ = await _asin_pass(monkeypatch, (25, A1), (5, B1), (1, C1), window=2)
    assert [r.dedupe_key for r in world.upserts] == [ASIN_KEY]
    alert = _alert("asin", NOW - timedelta(hours=24))
    reads: tuple[Read, ...] = ((49, A1), (29, B1), (25, C1))
    for asin, closes in ((B1, 0), (A1, 1)):
        world, _ = await _asin_pass(
            monkeypatch, *reads, (1, asin), alerts=(alert,), passes=(48, 24)
        )
        assert len(world.closed) == closes
        # the first pass of an account has no pass before it
        world, _ = await _asin_pass(monkeypatch, *reads, (1, asin), alerts=(alert,), passes=(24,))
        assert len(world.closed) == closes


async def test_an_older_change_is_not_the_one_that_raised_the_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C, B and A came one after the other, then B again: that raise moved away from A, although
    the change to A lies only a little more than a day before it."""
    alert = _alert("asin", NOW - timedelta(hours=24))
    reads: tuple[Read, ...] = ((97, C1), (73, B1), (49.5, A1), (25, B1))
    ask: dict[str, Any] = {"alerts": (alert,), "passes": (72, 48, 24)}
    world, _ = await _asin_pass(monkeypatch, *reads, (1, B1), **ask)
    assert world.closed == []
    world, _ = await _asin_pass(monkeypatch, *reads, (1, A1), **ask)
    assert world.closed == [(alert.id, "revalidated_clean")]


async def test_an_unknown_asin_is_never_a_change(monkeypatch: pytest.MonkeyPatch) -> None:
    """Release and rollback guard: old rows without the value, new rows with it, the other way
    round, and an old baseline with another ASIN beside two equal reads."""
    for before, after, baseline in ((None, A1, B1), (A1, None, B1), (A1, A1, B1), (None, None, A1)):
        title = _alert("content.title", NOW - timedelta(hours=24))
        details = _alert("attributes", NOW - timedelta(hours=24))
        world, result = await _asin_pass(
            monkeypatch, (25, before), (1, after), alerts=(title, details), baseline=baseline
        )
        assert result["events"] == {} and world.upserts == []
        # an open title or details alert still closes at the baseline
        assert {i for i, _ in world.closed} == {title.id, details.id}
        assert "asin_history" not in world.calls  # and no extra read


async def test_a_title_alert_and_an_asin_alert_close_on_their_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    title = _alert("content.title", NOW - timedelta(hours=24))
    asin = _alert("asin", NOW - timedelta(hours=24))
    world, _ = await _asin_pass(monkeypatch, (49, A1), (25, B1), (1, B1), alerts=(title, asin))
    assert world.closed == [(title.id, "revalidated_clean")]
    # the baseline of the content is asked for the title alone
    world, _ = await _asin_pass(monkeypatch, (49, A1), (25, B1), (1, B1), alerts=(asin,))
    assert world.closed == []


# ---- V2 week 2, T51: a fact of the listing is no longer on Amazon ----

MAIN = "main_product_image_locator"
PHOTOS = [f"other_product_image_locator_{i}" for i in range(1, 9)]
BARCODE, EXEMPT = (
    "externally_assigned_product_identifier",
    "supplier_declared_has_product_identifier_exemption",
)
FULL = frozenset({"item_name", MAIN, *PHOTOS[:3], BARCODE, "fabric_type", "size", "color"})


def _stored(
    reads: list[tuple[float, frozenset[str]]], *, old: int, cut: tuple[int, ...]
) -> list[SnapshotSide]:
    """The rows the write rule stores for `reads` (hours before NOW, the attributes read); the
    first `old` rows are of an image without T51."""
    sides: list[SnapshotSide] = []
    latest: LatestSnapshot | None = None
    for i, (hours, names) in enumerate(reads):
        at = NOW - timedelta(hours=hours)
        attributes = {name: [{"value": name}] for name in sorted(names)}
        content = {"title": "Kurta"}
        read = SnapshotRead(
            seller_sku=SKU,
            asin=None,
            product_type=None,
            statuses=("BUYABLE",),
            suppressed=False,
            suppressed_signal=None,
            attributes=attributes,
            issues=[],
            offers=[],
            price=None,
            content=content,
            digest_basis={"content": content, "attributes": attributes},
            truncated=("attributes",) if i in cut else (),
        )
        row = listing_snapshots._row(
            read, LISTING, latest, account_id=ACCOUNT, marketplace="amazon", origin="x", now=at
        )
        noted = {} if i < old else (row["changes"] or {}).get("missing_facts", {})
        sides.append(
            _side(
                at,
                content_digest=row["content_digest"],
                field_digests=row["field_digests"],
                missing_facts=noted,
            )
        )
        latest = LatestSnapshot(
            id=uuid.uuid4(),
            seller_sku=SKU,
            content_digest=row["content_digest"],
            statuses=("BUYABLE",),
            suppressed=False,
            issue_codes=frozenset(),
            price=None,
            fetched_at=at,
            content=content,
            attributes=attributes,
            listing_id=LISTING,
            missing_facts=noted,
        )
    return sides


async def _facts_pass(
    monkeypatch: pytest.MonkeyPatch,
    *reads: tuple[float, frozenset[str]],
    window: int = 1,
    alerts: tuple[Any, ...] = (),
    passes: tuple[float, ...] = (24, 48, 72, 96),
    old: int = 0,
    cut: tuple[int, ...] = (),
    published: float | None = None,
    baseline: int = 0,
) -> tuple[_World, dict[str, Any]]:
    """One pass over the rows of `reads`, the last `window` of them new. The drift baseline is
    row `baseline`, always set, as on the live server."""
    sides = _stored(list(reads), old=old, cut=cut)
    first = len(sides) - window
    rows = [_row(sides[i - 1] if i else None, sides[i]) for i in range(first, len(sides))]
    world = _World(rows, sides[-1])
    world.history = sides
    world.passes = [NOW - timedelta(hours=h) for h in passes]
    world.open_rows = list(alerts)
    world.baselines = {SKU: sides[baseline]}
    answer = world.answer

    def answers(name: str, *args: Any, **kw: Any) -> Any:
        if published is not None:
            at = NOW - timedelta(hours=published)
            if name == "last_publish_at":
                return {LISTING: at}
            if name == "publishes_between":
                return {pair for pair in args[0] if pair[1] < at <= pair[2]}
        return answer(name, *args, **kw)

    monkeypatch.setattr(world, "answer", answers)
    _install(monkeypatch, world)
    outcome = await monitor_jobs.run_monitor_pass(_ctx())
    assert outcome.result is not None
    assert world.scans == [] and outcome.result["rescans_enqueued"] == 0
    assert outcome.result["pending_rescans"] == []
    return world, outcome.result


LOSSES = [
    ({MAIN}, "images[0]", "main photo"),
    ({PHOTOS[1]}, "images", "fewer extra photos"),
    ({BARCODE}, "facts.identifier", "barcode"),
    ({"fabric_type"}, "attributes.fabric_type", "fabric"),
    ({"size"}, "attributes.size", "size"),
    ({"color"}, "attributes.color", "colour"),
]


@pytest.mark.parametrize(("lost", "field", "words"), LOSSES)
async def test_a_lost_fact_opens_one_alert_and_keeps_it(
    monkeypatch: pytest.MonkeyPatch, lost: set[str], field: str, words: str
) -> None:
    gone = FULL - lost
    # the first read without it: one odd read may be Amazon's own, so nothing is said yet
    world, result = await _facts_pass(monkeypatch, (49, FULL), (1, gone))
    assert result["events"] == {"content_changed": 1} and world.upserts == []
    # the second one, a day later
    world, result = await _facts_pass(monkeypatch, (49, FULL), (25, gone), (1, gone))
    assert result["events"] == {"fact_lost": 1}
    (row,) = world.upserts
    assert (row.error_code, row.field_path, row.severity) == ("CONTENT_DRIFT", field, "warning")
    assert row.dedupe_key == f"monitor|{field}|CONTENT_DRIFT|sku:{SKU}"
    assert words in row.message and "Check it in your Amazon seller account." in row.message
    assert row.auto_fixable is False and world.closed == []
    # the content baseline ignores an attribute that left, and our own send proves nothing
    alert = _alert(field, NOW - timedelta(hours=24))
    reads = ((73, FULL), (49, gone), (25, gone))
    for more in ({}, {"published": 2.0, "baseline": 3}):
        world, result = await _facts_pass(
            monkeypatch, *reads, (1, gone), alerts=(alert,), **more  # type: ignore[arg-type]
        )
        assert result["events"] == {} and world.upserts == [] and world.closed == []
    # back on a fresh read
    world, _ = await _facts_pass(monkeypatch, *reads, (1, FULL), alerts=(alert,))
    assert world.closed == [(alert.id, "revalidated_clean")] and world.upserts == []


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (FULL, FULL | {"material"}),
        (FULL, (FULL - {"fabric_type"}) | {"material"}),
        (FULL, (FULL - {"size"}) | {"apparel_size"}),
        (FULL, (FULL - {"color"}) | {"color_name"}),
        (FULL, (FULL - {BARCODE}) | {EXEMPT}),
        (FULL, (FULL - {PHOTOS[1]}) | {PHOTOS[5]}),
        (FULL, frozenset()),  # a read with no attributes at all is unknown
        (FULL - {MAIN}, FULL - {MAIN}),
    ],
)
async def test_a_fact_that_is_still_there_in_another_form_is_not_lost(
    monkeypatch: pytest.MonkeyPatch, before: frozenset[str], after: frozenset[str]
) -> None:
    world, result = await _facts_pass(monkeypatch, (49, before), (25, after), (1, after), window=2)
    assert "fact_lost" not in result["events"] and world.upserts == []


async def test_a_fact_missing_before_the_release_raises_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Release and rollback guard: lost long ago, or one read before the release; rows of an older
    image carry no note. An open title alert still closes as today."""
    bare = FULL - {"fabric_type", MAIN}
    title = _alert("content.title", NOW - timedelta(hours=24))
    for reads, old in (
        (((73, FULL), (49, bare), (25, bare), (1, bare)), 3),
        (((49, FULL), (25, bare), (1, bare)), 2),
        (((49, FULL), (25, bare), (1, bare)), 3),
    ):
        world, result = await _facts_pass(monkeypatch, *reads, old=old, alerts=(title,))
        assert result["events"] == {} and world.upserts == []
        assert world.closed == [(title.id, "revalidated_clean")]


async def test_our_own_send_that_leaves_a_fact_out_stays_on_the_timeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gone = FULL - {"fabric_type"}
    # sent just before the first read without it, and long before it (Amazon shows a send late)
    for published in (26.0, 90.0):
        world, result = await _facts_pass(
            monkeypatch, (49, FULL), (25, gone), (1, gone), window=2, published=published
        )
        assert "fact_lost" not in result["events"] and world.upserts == []
        assert sum(result["events"].values()) == 1  # the day it left is on the timeline
    # an older send does not explain it
    world, _ = await _facts_pass(
        monkeypatch, (49, FULL), (25, gone), (1, gone), window=2, published=200.0
    )
    assert len(world.upserts) == 1


async def test_a_cut_or_empty_read_neither_starts_nor_ends_a_loss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gone = FULL - {"fabric_type"}
    # a read too large to store whole drops its largest attributes, every day again
    world, _ = await _facts_pass(
        monkeypatch, (73, FULL), (49, gone), (25, gone), (1, gone), window=3, cut=(1, 2, 3)
    )
    assert world.upserts == []
    # an unknown read between two known ones: the loss waits, it is not forgotten
    world, _ = await _facts_pass(
        monkeypatch, (73, FULL), (49, gone), (25, frozenset()), (1, gone), window=2
    )
    assert [r.field_path for r in world.upserts] == ["attributes.fabric_type"]
    alert = _alert("attributes.fabric_type", NOW - timedelta(hours=24))
    world, _ = await _facts_pass(
        monkeypatch, (73, FULL), (49, gone), (25, gone), (1, frozenset()), alerts=(alert,)
    )
    assert world.closed == []


async def test_two_reads_within_a_day_are_not_two_days(monkeypatch: pytest.MonkeyPatch) -> None:
    gone = FULL - {"color"}
    world, _ = await _facts_pass(monkeypatch, (30, FULL), (6, gone), (5, gone), window=2)
    assert world.upserts == []
    world, _ = await _facts_pass(monkeypatch, (54, FULL), (26, gone), (25, gone), (1, gone))
    assert [r.field_path for r in world.upserts] == ["attributes.color"]
    # back before the second day: nothing was said and nothing is said
    world, _ = await _facts_pass(
        monkeypatch, (73, FULL), (49, gone), (25, FULL), (1, gone), window=3
    )
    assert world.upserts == []
    # lost and back within one window
    world, _ = await _facts_pass(
        monkeypatch, (73, FULL), (49, gone), (25, gone), (1, FULL), window=3
    )
    assert world.upserts == []


async def test_the_extra_photos_are_back_at_the_count_from_before_the_alert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three became two (the alert), then one: two is no way back, three is, on any slot. A newer
    content baseline with fewer photos is no way back either."""
    two, one = FULL - {PHOTOS[0]}, FULL - {PHOTOS[0], PHOTOS[1]}
    alert = _alert("images", NOW - timedelta(hours=72), NOW - timedelta(hours=24))
    reads = ((121, FULL), (97, two), (73, two), (49, one), (25, one))
    moved = (FULL - {PHOTOS[0]}) | {PHOTOS[7]}
    for names, closes in ((one, 0), (two, 0), (moved, 1), (FULL, 1)):
        world, _ = await _facts_pass(
            monkeypatch, *reads, (1, names), alerts=(alert,), baseline=3, published=60.0
        )
        assert len(world.closed) == closes, names
    # the second loss repeats the same alert
    alert = _alert("images", NOW - timedelta(hours=48))
    world, _ = await _facts_pass(
        monkeypatch, (97, FULL), (73, two), (49, two), (25, one), (1, one), alerts=(alert,)
    )
    assert [r.field_path for r in world.upserts] == ["images"] and world.closed == []


async def test_two_lost_facts_are_two_alerts_that_close_on_their_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gone = FULL - {MAIN, "size"}
    world, _ = await _facts_pass(monkeypatch, (49, FULL), (25, gone), (1, gone))
    assert [r.field_path for r in world.upserts] == ["attributes.size", "images[0]"]
    main, size, details = (
        _alert(field, NOW - timedelta(hours=24))
        for field in ("images[0]", "attributes.size", "attributes")
    )
    world, _ = await _facts_pass(
        monkeypatch,
        (73, FULL),
        (49, gone),
        (25, gone),
        (1, gone | {"size"}),
        alerts=(main, size, details),
    )
    assert {i for i, _ in world.closed} == {size.id, details.id}
