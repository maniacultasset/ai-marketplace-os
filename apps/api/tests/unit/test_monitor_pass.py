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
from app.core.config import Settings
from app.repositories.listing_health import MonitoredSku, SnapshotEventRow, SnapshotSide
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
