"""P0-3 (M2-02 done-when): the fresh read before a scan of a published Kuinn listing.

- The snapshot reader view exposes `read_snapshot` alone, never raises for a marketplace failure,
  and maps the open's refusals (inactive account, no scan lane, anything else).
- `plan_refresh` reads a published Kuinn listing's row only, and only for `manual` and `bulk`.
- `refresh_snapshot` reads through the real Amazon adapter over the in-process fake SP-API,
  records the read with origin `scan_refresh`, names the row the scan evaluates, and writes one
  `health_scan.snapshot_read` line with ids only. A failed read or write keeps the stored row.
"""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections.abc import AsyncIterator, MutableMapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from app.adapters.base import (
    AuthExpired,
    MarketplaceDisabled,
    MarketplaceUnavailable,
    RateLimited,
    SnapshotResult,
)
from app.adapters.fake import FakeAdapter
from app.core.config import Settings
from app.repositories.listing_health import LatestSnapshot
from app.services import listing_snapshots
from app.services.listing_snapshots import RecordCounts
from app.services.status_sync import ItemRead, sync_decision
from app.workers import scan_refresh, snapshot_reader
from app.workers.health_jobs import SEAM_GRACE_S
from app.workers.policy import POLICIES
from app.workers.readers import AccountInactive, ReadFailed
from app.workers.snapshot_reader import (
    SnapshotReaderView,
    SnapshotUnsupported,
    open_snapshot_reader,
    set_snapshot_reader_factory,
)
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind
from mkos_schemas.errors import ErrorReport
from sqlalchemy.exc import IntegrityError
from structlog.testing import capture_logs
from tests.adapters.amazon_support import FakeTokens, FixedRng, amazon_adapter, amazon_family
from tests.support.fake_marketplace import build_fake, listed_asin

from .test_amazon_adapter import _five

TENANT = uuid.UUID("11111111-1111-4111-8111-111111111111")
ACCOUNT = uuid.UUID("22222222-2222-4222-8222-222222222222")
LISTING = uuid.UUID("33333333-3333-4333-8333-333333333333")
STORED = uuid.UUID("44444444-4444-4444-8444-444444444444")
SCAN = uuid.UUID("55555555-5555-4555-8555-555555555555")
NEW_ROW = uuid.UUID("66666666-6666-4666-8666-666666666666")
LOG_KEYS = {
    "event",
    "log_level",
    "scan_id",
    "listing_id",
    "requested_snapshot_id",
    "snapshot_id",
    "outcome",
    "write",
    "content_unchanged",
    "missing",
    "error_code",
}


@pytest.fixture(autouse=True)
def _restore_factory() -> Any:
    yield
    set_snapshot_reader_factory(None)


# ---- the view ----


def test_view_exposes_read_snapshot_alone() -> None:
    view = SnapshotReaderView(FakeAdapter("amazon"))
    public = {name for name in dir(view) if not name.startswith("_")}
    assert public == {"read_snapshot", "aclose"}
    for name in ("get_listing", "create_listing", "update_listing", "publish_listing", "validate"):
        assert not hasattr(type(view), name), name
        with pytest.raises(AttributeError):
            getattr(view, name)
    with pytest.raises(AttributeError):
        view.extra = 1  # type: ignore[attr-defined]


async def test_view_maps_an_escaped_adapter_error_to_unavailable() -> None:
    fake = FakeAdapter("amazon")

    async def throttled(*_a: object, **_k: object) -> SnapshotResult:
        raise RateLimited(ErrorReport(status="failed", error_code="RATE_LIMITED"))

    fake.read_snapshot = throttled  # type: ignore[method-assign]
    got = await SnapshotReaderView(fake).read_snapshot("SKU-1")
    assert got.outcome == "unavailable" and got.error_code == "RATE_LIMITED"


@pytest.mark.parametrize(
    ("raised", "expected"),
    [
        (AuthExpired(ErrorReport(status="failed")), AccountInactive),
        (MarketplaceDisabled(ErrorReport(status="failed")), SnapshotUnsupported),
        (MarketplaceUnavailable(ErrorReport(status="failed")), ReadFailed),
        (LookupError("gone"), ReadFailed),
    ],
)
async def test_open_maps_refusals(raised: Exception, expected: type[Exception]) -> None:
    async def factory(_t: uuid.UUID, _a: uuid.UUID) -> Any:
        raise raised

    set_snapshot_reader_factory(factory)
    with pytest.raises(expected):
        await open_snapshot_reader(TENANT, ACCOUNT)


async def test_default_factory_opens_the_scan_lane(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.workers.adapters as adapters

    seen: dict[str, Any] = {}

    async def fake_open(tenant: uuid.UUID, account: uuid.UUID, **kw: Any) -> Any:
        seen.update(kw, tenant=tenant, account=account)
        return FakeAdapter("amazon")

    monkeypatch.setattr(adapters, "open_adapter", fake_open)
    view = await open_snapshot_reader(TENANT, ACCOUNT)
    assert isinstance(view, SnapshotReaderView)
    assert seen["lane"] == "scan" and seen["account"] == ACCOUNT


# ---- plan_refresh ----


@dataclass
class _Repo:
    rows: dict[uuid.UUID, Any] = field(default_factory=dict)

    async def get(self, key: uuid.UUID) -> Any:
        return self.rows.get(key)


def _plan_uow(*, status: str = "published", listing_id: Any = LISTING, **over: Any) -> Any:
    row = SimpleNamespace(
        id=STORED,
        listing_id=listing_id,
        marketplace_account_id=ACCOUNT,
        marketplace="amazon",
        seller_sku=over.get("sku", "SKU-1"),
        statuses=over.get("statuses", []),
    )
    listing = SimpleNamespace(
        id=LISTING,
        status=status,
        status_reason=over.get("status_reason"),
        marketplace_state=over.get("marketplace_state", "live"),
        live_confirmed_at=over.get("live_confirmed_at"),
        paused_at=over.get("paused_at"),
        archived_at=over.get("archived_at"),
    )
    items: list[Any] = over.get("items", [_item("SKU-1", "standalone")])

    async def for_listing(listing_id: uuid.UUID) -> list[Any]:
        assert listing_id == LISTING
        return items

    return SimpleNamespace(
        listing_snapshots=_Repo({STORED: row}),
        listings=_Repo({LISTING: listing}),
        listing_items=SimpleNamespace(for_listing=for_listing),
    )


def _item(sku: str, role: str = "child", *, live: bool = False) -> Any:
    return SimpleNamespace(
        seller_sku=sku,
        item_role=role,
        live_confirmed_at=datetime.now(UTC) if live else None,
    )


async def test_plan_reads_the_rows_own_sku_on_its_account() -> None:
    plan = await scan_refresh.plan_refresh(_plan_uow(), STORED, reason="manual")
    assert plan == scan_refresh.RefreshPlan(STORED, LISTING, ACCOUNT, "amazon", "SKU-1")
    assert await scan_refresh.plan_refresh(_plan_uow(), STORED, reason="bulk") == plan


@pytest.mark.parametrize("reason", ["fix_verify", "monitor", "creation_gate"])
async def test_plan_keeps_todays_path_for_other_reasons(reason: str) -> None:
    assert await scan_refresh.plan_refresh(_plan_uow(), STORED, reason=reason) is None


@pytest.mark.parametrize(
    "uow",
    [
        _plan_uow(listing_id=None),  # an imported row
        _plan_uow(status="draft"),
        _plan_uow(status="failed"),
        _plan_uow(status="publishing"),
        _plan_uow(paused_at=datetime.now(UTC)),
        _plan_uow(archived_at=datetime.now(UTC)),
    ],
)
async def test_plan_keeps_todays_path_unless_published(uow: Any) -> None:
    assert await scan_refresh.plan_refresh(uow, STORED, reason="manual") is None


REMOVED: dict[str, Any] = {
    "status": "blocked",
    "status_reason": "marketplace_action_required",
    "marketplace_state": "removed",
}


async def test_plan_reads_a_listing_blocked_because_the_marketplace_removed_it() -> None:
    plan = await scan_refresh.plan_refresh(_plan_uow(**REMOVED), STORED, reason="manual")
    assert plan is not None and plan.seller_sku == "SKU-1"
    for over in ({"marketplace_state": "inactive"}, {"paused_at": datetime.now(UTC)}):
        uow = _plan_uow(**{**REMOVED, **over})
        assert await scan_refresh.plan_refresh(uow, STORED, reason="manual") is None


async def test_plan_knows_the_family_of_the_rows_sku() -> None:
    family = [_item("P", "parent"), _item("M", live=True), _item("L"), _item("S")]
    plan = await scan_refresh.plan_refresh(
        _plan_uow(sku="M", items=family), STORED, reason="manual"
    )
    assert plan is not None
    assert (plan.was_live, plan.size_was_live, plan.other_sizes) == (True, True, ("L", "S"))
    assert not plan.is_parent
    # the parent's own row: the sizes decide, and the parent is never named as a size
    plan = await scan_refresh.plan_refresh(
        _plan_uow(sku="P", items=family, statuses=["BUYABLE"]), STORED, reason="manual"
    )
    assert plan is not None
    assert (plan.was_live, plan.size_was_live, plan.other_sizes) == (True, False, ("M", "L", "S"))
    assert plan.is_parent


@pytest.mark.parametrize("sku", ["P", "M"])
async def test_a_parent_alone_does_not_make_a_listing_live(sku: str) -> None:
    """The sizes are still in process, as the status sync reads them: nothing is gone yet."""
    family = [_item("P", "parent", live=True), _item("M"), _item("L")]
    statuses = ["BUYABLE"] if sku == "P" else []
    uow = _plan_uow(sku=sku, items=family, statuses=statuses)
    plan = await scan_refresh.plan_refresh(uow, STORED, reason="manual")
    assert plan is not None and not plan.was_live


@pytest.mark.parametrize(
    "over",
    [
        {"statuses": ["BUYABLE"]},
        {"live_confirmed_at": datetime.now(UTC)},
        {"items": [_item("SKU-1", "standalone", live=True)]},
    ],
)
async def test_plan_knows_a_listing_that_was_live(over: dict[str, Any]) -> None:
    plan = await scan_refresh.plan_refresh(_plan_uow(**over), STORED, reason="manual")
    assert plan is not None and plan.was_live


async def test_plan_of_a_missing_row_is_none() -> None:
    assert await scan_refresh.plan_refresh(_plan_uow(), uuid.uuid4(), reason="manual") is None


# ---- refresh_snapshot ----


class _Snapshots:
    """`latest_for_skus` answers `before` on the first call and `after` on the second."""

    def __init__(self, before: LatestSnapshot | None, after: LatestSnapshot | None) -> None:
        self.answers = [before, after]

    async def latest_for_skus(
        self, account_id: uuid.UUID, skus: Sequence[str], *, price_of: Any
    ) -> dict[str, LatestSnapshot]:
        assert account_id == ACCOUNT
        one = self.answers.pop(0)
        return {} if one is None else {skus[0]: one}


def _latest(row_id: uuid.UUID, digest: bytes, sku: str) -> LatestSnapshot:
    return LatestSnapshot(
        id=row_id,
        seller_sku=sku,
        content_digest=digest,
        statuses=("BUYABLE", "DISCOVERABLE"),
        suppressed=False,
        issue_codes=frozenset(),
        price=None,
        fetched_at=datetime.now(UTC) - timedelta(hours=1),
        content={},
        attributes={},
    )


async def _live_amazon(*front: httpx.Response) -> tuple[str, Any]:
    """A listing stored on the fake SP-API; the reader factory serves its adapter."""
    app = build_fake()
    adapter = amazon_adapter(app, rng=FixedRng(0.25), tokens=FakeTokens(app))
    sent = _five()
    await adapter.create_listing(sent)

    async def factory(_t: uuid.UUID, _a: uuid.UUID) -> Any:
        return adapter

    set_snapshot_reader_factory(factory)
    return sent.seller_sku, adapter


def _install(
    monkeypatch: pytest.MonkeyPatch,
    snapshots: _Snapshots,
    counts: RecordCounts | Exception,
) -> list[dict[str, Any]]:
    recorded: list[dict[str, Any]] = []

    @asynccontextmanager
    async def uow(_tenant: uuid.UUID) -> AsyncIterator[Any]:
        yield SimpleNamespace(listing_snapshots=snapshots)

    async def record(_uow: Any, **kw: Any) -> RecordCounts:
        recorded.append(kw)
        if isinstance(counts, Exception):
            raise counts
        return counts

    monkeypatch.setattr(scan_refresh, "tenant_uow", uow)
    monkeypatch.setattr(listing_snapshots, "record", record)
    return recorded


def _plan(sku: str) -> scan_refresh.RefreshPlan:
    return scan_refresh.RefreshPlan(STORED, LISTING, ACCOUNT, "amazon", sku)


def _line(logs: Sequence[MutableMapping[str, Any]]) -> MutableMapping[str, Any]:
    (line,) = [e for e in logs if e["event"] == "health_scan.snapshot_read"]
    assert set(line) == LOG_KEYS  # ids and outcome only: no SKU, title or marketplace text
    return line


async def test_a_changed_listing_is_inserted_and_scanned(monkeypatch: pytest.MonkeyPatch) -> None:
    sku, _ = await _live_amazon()
    snapshots = _Snapshots(_latest(STORED, b"\x00" * 32, sku), _latest(NEW_ROW, b"\x01" * 32, sku))
    recorded = _install(monkeypatch, snapshots, RecordCounts(inserted=1))
    with capture_logs() as logs:
        got = await scan_refresh.refresh_snapshot(TENANT, SCAN, _plan(sku))
    assert got == scan_refresh.Refreshed(
        NEW_ROW, "read", "inserted", content_unchanged=False, approval="open"
    )
    (call,) = recorded
    assert call["origin"] == "scan_refresh" and call["account_id"] == ACCOUNT
    ((snapshot, listing_id),) = call["items"]
    assert snapshot.seller_sku == sku and listing_id == LISTING
    line = _line(logs)
    assert (line["outcome"], line["write"], line["content_unchanged"]) == (
        "read",
        "inserted",
        False,
    )
    assert (line["requested_snapshot_id"], line["snapshot_id"]) == (str(STORED), str(NEW_ROW))
    assert sku not in repr(line)


async def test_an_unchanged_listing_is_skipped_and_reuses_the_stored_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sku, adapter = await _live_amazon()
    live = await adapter.read_snapshot(sku)
    digest = listing_snapshots.content_digest(live.snapshot)
    stored = _latest(STORED, digest, sku)
    _install(monkeypatch, _Snapshots(stored, stored), RecordCounts(skipped=1))
    with capture_logs() as logs:
        got = await scan_refresh.refresh_snapshot(TENANT, SCAN, _plan(sku))
    assert got == scan_refresh.Refreshed(
        STORED, "read", "skipped", content_unchanged=True, approval="open"
    )
    line = _line(logs)
    assert (line["write"], line["content_unchanged"], line["snapshot_id"]) == (
        "skipped",
        True,
        str(STORED),
    )


async def test_an_unchanged_listing_past_the_heartbeat_scans_the_fresh_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D5 writes a heartbeat row once the newest row is older than 24 h; the scan evaluates it.
    The earlier, identical row is over 24 h old, so its C01 and C02 would read as stale right
    after a good read."""
    sku, adapter = await _live_amazon()
    live = await adapter.read_snapshot(sku)
    assert live.snapshot is not None
    old = dataclasses.replace(
        _latest(STORED, listing_snapshots.content_digest(live.snapshot), sku),
        statuses=tuple(live.snapshot.statuses),
        suppressed=live.snapshot.suppressed,
        issue_codes=frozenset(
            str(i["code"]) for i in live.snapshot.issues if i.get("code") is not None
        ),
        price=live.snapshot.price,
        fetched_at=datetime.now(UTC) - listing_snapshots.REFRESH_AFTER - timedelta(hours=1),
    )
    assert listing_snapshots.should_insert(live.snapshot, old, datetime.now(UTC))  # age only
    heartbeat = dataclasses.replace(old, id=NEW_ROW, fetched_at=datetime.now(UTC))
    _install(monkeypatch, _Snapshots(old, heartbeat), RecordCounts(inserted=1))
    with capture_logs() as logs:
        got = await scan_refresh.refresh_snapshot(TENANT, SCAN, _plan(sku))
    assert got == scan_refresh.Refreshed(
        NEW_ROW, "read", "inserted", content_unchanged=True, approval="open"
    )
    line = _line(logs)
    assert (line["write"], line["snapshot_id"]) == ("inserted", str(NEW_ROW))


async def test_first_row_of_a_sku_has_no_digest_to_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    sku, _ = await _live_amazon()
    _install(monkeypatch, _Snapshots(None, _latest(NEW_ROW, b"\x01" * 32, sku)),
             RecordCounts(inserted=1))  # fmt: skip
    got = await scan_refresh.refresh_snapshot(TENANT, SCAN, _plan(sku))
    assert got == scan_refresh.Refreshed(
        NEW_ROW, "read", "inserted", content_unchanged=None, approval="open"
    )


async def test_a_sku_the_marketplace_lost_keeps_the_stored_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _live_amazon()
    recorded = _install(monkeypatch, _Snapshots(None, None), RecordCounts())
    with capture_logs() as logs:
        got = await scan_refresh.refresh_snapshot(TENANT, SCAN, _plan("NO-SUCH-SKU"))
    assert got == scan_refresh.Refreshed(STORED, "not_found", "none")
    assert recorded == []
    assert _line(logs)["outcome"] == "not_found"


SIZES: dict[str, Any] = {"other_sizes": ("L", "S")}
PARENT_ROW: dict[str, Any] = {"other_sizes": ("L", "S"), "size_was_live": False}


@pytest.mark.parametrize(
    ("over", "found", "missing", "reads"),
    [
        # one item: not found is the listing gone
        ({}, {}, "listing", ["M"]),
        # no size is there
        (SIZES, {}, "listing", ["M", "L", "S"]),
        # one size is there: the listing is, and the missing size is named
        (SIZES, {"L": "read"}, "size", ["M", "L"]),
        (SIZES, {"S": "read"}, "size", ["M", "L", "S"]),
        # ... unless it was never live itself, or is the parent or no longer one of the listing's
        (PARENT_ROW, {"L": "read"}, None, ["M", "L"]),
        (PARENT_ROW, {"S": "read"}, None, ["M", "L", "S"]),
        (PARENT_ROW, {}, "listing", ["M", "L", "S"]),
        # a failed read never reads as gone
        (SIZES, {"L": "unavailable"}, None, ["M", "L"]),
        (SIZES, {"S": "unsupported"}, None, ["M", "L", "S"]),
        # never live: still in process, not gone
        ({"was_live": False}, {}, None, ["M"]),
        ({"was_live": False, **SIZES}, {}, None, ["M"]),
    ],
)
async def test_what_a_not_found_read_means(
    monkeypatch: pytest.MonkeyPatch,
    over: dict[str, Any],
    found: dict[str, Any],
    missing: str | None,
    reads: list[str],
) -> None:
    asked: list[str] = []

    class Reads:
        async def read_snapshot(self, sku: str, *, listing_id: uuid.UUID | None = None) -> Any:
            assert listing_id == LISTING
            asked.append(sku)
            outcome = found.get(sku, "not_found")
            snapshot: Any = object() if outcome == "read" else None
            return SnapshotResult(outcome, snapshot=snapshot)

        async def aclose(self) -> None:
            asked.append("closed")

    async def factory(_t: uuid.UUID, _a: uuid.UUID) -> Any:
        return Reads()

    set_snapshot_reader_factory(factory)
    recorded = _install(monkeypatch, _Snapshots(None, None), RecordCounts())
    plan = dataclasses.replace(_plan("M"), **{"was_live": True, "size_was_live": True, **over})
    before = datetime.now(UTC)
    with capture_logs() as logs:
        got = await scan_refresh.refresh_snapshot(TENANT, SCAN, plan)
    assert asked == [*reads, "closed"] and recorded == []
    assert (got.snapshot_id, got.outcome, got.write) == (STORED, "not_found", "none")
    assert _line(logs)["missing"] == missing
    if missing is None:
        assert got.missing is None
    else:
        assert got.missing is not None
        assert before <= got.missing.at <= datetime.now(UTC)
        assert got.missing.seller_sku == ("M" if missing == "size" else None)


async def test_reading_a_big_family_that_is_gone_ends_undecided_not_as_a_failed_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scan lane reads one SKU a second, so a family of hundreds would outlast the job."""
    asked: list[str] = []

    class Reads:
        async def read_snapshot(self, sku: str, *, listing_id: uuid.UUID | None = None) -> Any:
            asked.append(sku)
            if sku != "M":
                await asyncio.sleep(0.02)
            return SnapshotResult("not_found")

        async def aclose(self) -> None:
            asked.append("closed")

    async def factory(_t: uuid.UUID, _a: uuid.UUID) -> Any:
        return Reads()

    set_snapshot_reader_factory(factory)
    _install(monkeypatch, _Snapshots(None, None), RecordCounts())
    monkeypatch.setattr(scan_refresh, "FAMILY_READ_BUDGET_S", 0.1)
    sizes = tuple(f"S{n}" for n in range(200))
    plan = dataclasses.replace(_plan("M"), was_live=True, size_was_live=True, other_sizes=sizes)
    with capture_logs() as logs:
        got = await scan_refresh.refresh_snapshot(TENANT, SCAN, plan)
    assert (got.snapshot_id, got.outcome, got.missing) == (STORED, "not_found", None)
    assert _line(logs)["missing"] is None
    assert len(asked) < 50 and asked[-1] == "closed"


def test_the_family_read_budget_leaves_room_for_the_check_itself() -> None:
    longest = Settings.model_fields["health_scan_timeout_seconds"].metadata
    slowest = max(m.le for m in longest if hasattr(m, "le"))
    job = POLICIES[JobKind.HEALTH_SCAN].timeout_s
    assert scan_refresh.FAMILY_READ_BUDGET_S + slowest + SEAM_GRACE_S < job


@pytest.mark.parametrize(
    ("scanned", "there"),
    [
        ("P", set()),
        ("P", {"S"}),
        ("P", {"M", "S"}),
        ("M", set()),
        ("M", {"P"}),
        ("M", {"S"}),
        ("M", {"P", "S"}),
    ],
)
async def test_a_scan_and_the_status_sync_agree_on_a_gone_listing(
    monkeypatch: pytest.MonkeyPatch, scanned: str, there: set[str]
) -> None:
    """From the same reads of a live family: whichever SKU's row is scanned, a SKU not found means
    the listing is gone exactly when the sync says `removed`."""
    roles = {"P": "parent", "M": "child", "S": "child"}

    class Reads:
        async def read_snapshot(self, sku: str, *, listing_id: uuid.UUID | None = None) -> Any:
            snapshot: Any = object()
            return (
                SnapshotResult("read", snapshot=snapshot)
                if sku in there
                else SnapshotResult("not_found")
            )

        async def aclose(self) -> None:
            return None

    async def factory(_t: uuid.UUID, _a: uuid.UUID) -> Any:
        return Reads()

    set_snapshot_reader_factory(factory)
    _install(monkeypatch, _Snapshots(None, None), RecordCounts())
    items = [_item(sku, role, live=True) for sku, role in roles.items()]
    uow = _plan_uow(sku=scanned, items=items, statuses=["BUYABLE"])
    plan = await scan_refresh.plan_refresh(uow, STORED, reason="manual")
    assert plan is not None
    got = await scan_refresh.refresh_snapshot(TENANT, SCAN, plan)
    synced = sync_decision(
        status="published",
        reason=None,
        current_state="live",
        poll_count=0,
        reads=[
            ItemRead(sku, "live" if sku in there else None, parent=role == "parent")
            for sku, role in roles.items()
        ],
        previous=dict.fromkeys(roles, "live"),
        submission_open=False,
    )
    gone = got.missing is not None and got.missing.seller_sku is None
    assert gone == (synced.marketplace_state == "removed")
    # a size is named as missing, a parent never is
    if got.missing is not None and not gone:
        assert got.missing.seller_sku == scanned != "P"


async def test_a_read_that_breaks_among_the_sizes_never_reads_as_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Reads:
        async def read_snapshot(self, sku: str, *, listing_id: uuid.UUID | None = None) -> Any:
            if sku == "M":
                return SnapshotResult("not_found")
            raise RuntimeError("unseal")

        async def aclose(self) -> None:
            return None

    async def factory(_t: uuid.UUID, _a: uuid.UUID) -> Any:
        return Reads()

    set_snapshot_reader_factory(factory)
    _install(monkeypatch, _Snapshots(None, None), RecordCounts())
    plan = dataclasses.replace(_plan("M"), was_live=True, **SIZES)
    got = await scan_refresh.refresh_snapshot(TENANT, SCAN, plan)
    assert (got.outcome, got.missing) == ("unavailable", None)


async def test_a_throttled_read_keeps_the_stored_row(monkeypatch: pytest.MonkeyPatch) -> None:
    sku, adapter = await _live_amazon()

    async def throttled(*_a: object, **_k: object) -> SnapshotResult:
        return SnapshotResult("unavailable", error_code=ErrorCode.RATE_LIMITED)

    adapter.read_snapshot = throttled
    recorded = _install(monkeypatch, _Snapshots(None, None), RecordCounts())
    with capture_logs() as logs:
        got = await scan_refresh.refresh_snapshot(TENANT, SCAN, _plan(sku))
    assert got == scan_refresh.Refreshed(
        STORED, "unavailable", "none", error_code=ErrorCode.RATE_LIMITED
    )
    assert recorded == []
    line = _line(logs)
    assert (line["outcome"], line["error_code"]) == ("unavailable", "RATE_LIMITED")


@pytest.mark.parametrize(
    ("raised", "outcome", "code"),
    [
        (AuthExpired(ErrorReport(status="failed")), "unavailable", "AUTH_EXPIRED"),
        (MarketplaceDisabled(ErrorReport(status="failed")), "unsupported", None),
        (MarketplaceUnavailable(ErrorReport(status="failed")), "unavailable",
         "MARKETPLACE_UNAVAILABLE"),
    ],
)  # fmt: skip
async def test_an_account_that_will_not_open_keeps_the_stored_row(
    monkeypatch: pytest.MonkeyPatch, raised: Exception, outcome: str, code: str | None
) -> None:
    async def factory(_t: uuid.UUID, _a: uuid.UUID) -> Any:
        raise raised

    set_snapshot_reader_factory(factory)
    recorded = _install(monkeypatch, _Snapshots(None, None), RecordCounts())
    with capture_logs() as logs:
        got = await scan_refresh.refresh_snapshot(TENANT, SCAN, _plan("SKU-1"))
    assert got == scan_refresh.Refreshed(STORED, outcome, "none", error_code=code)  # type: ignore[arg-type]
    assert recorded == []
    assert _line(logs)["outcome"] == outcome


async def test_a_failed_write_keeps_the_stored_row(monkeypatch: pytest.MonkeyPatch) -> None:
    sku, _ = await _live_amazon()
    _install(monkeypatch, _Snapshots(None, None), RecordCounts(failed=1))
    got = await scan_refresh.refresh_snapshot(TENANT, SCAN, _plan(sku))
    assert (got.snapshot_id, got.write) == (STORED, "failed")


async def test_a_raised_write_error_keeps_the_stored_row(monkeypatch: pytest.MonkeyPatch) -> None:
    sku, _ = await _live_amazon()
    _install(monkeypatch, _Snapshots(None, None), IntegrityError("x", {}, Exception("check")))
    with capture_logs() as logs:
        got = await scan_refresh.refresh_snapshot(TENANT, SCAN, _plan(sku))
    assert (got.snapshot_id, got.outcome, got.write) == (STORED, "read", "failed")
    assert _line(logs)["write"] == "failed"


async def test_the_read_counts_only_scan_lane_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prod opens the adapter on the scan lane, whose limiter refuses any operation outside
    `SCAN_RATES`: the read must use only those, or every scan read would be refused."""
    from app.workers.outbound_limiter import scan_rates
    from tests.adapters.amazon_support import CountingLimiter

    app = build_fake()
    limiter = CountingLimiter()
    adapter = amazon_adapter(app, rng=FixedRng(0.25), tokens=FakeTokens(app), limiter=limiter)
    sent = _five()
    await adapter.create_listing(sent)
    limiter.calls.clear()
    got = await SnapshotReaderView(adapter).read_snapshot(sent.seller_sku)
    assert got.outcome == "read"
    assert limiter.calls and set(limiter.calls) <= set(scan_rates("amazon"))


async def test_an_unexpected_read_error_keeps_the_stored_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sku, adapter = await _live_amazon()

    async def broken(*_a: object, **_k: object) -> SnapshotResult:
        raise RuntimeError("unseal")

    adapter.read_snapshot = broken
    recorded = _install(monkeypatch, _Snapshots(None, None), RecordCounts())
    with capture_logs() as logs:
        got = await scan_refresh.refresh_snapshot(TENANT, SCAN, _plan(sku))
    assert (got.snapshot_id, got.outcome, got.write) == (STORED, "unavailable", "none")
    assert recorded == []
    assert _line(logs)["error_code"] == "INTERNAL_ERROR"


# ---- C04: the category and brand approval read with the listing ----

RESTRICTIONS = "/listings/2021-08-01/restrictions"


def _asked(app: Any) -> list[str]:
    """The ASINs the fake was asked the restrictions of."""
    return [
        httpx.QueryParams(c["query"])["asin"]
        for c in app.state.fake.calls
        if c["path"] == RESTRICTIONS
    ]


async def _amazon(sent: Any, **over: Any) -> tuple[Any, Any]:
    app = build_fake()
    adapter = amazon_adapter(app, rng=FixedRng(0.25), tokens=FakeTokens(app), **over)
    await adapter.create_listing(sent)
    app.state.fake.calls.clear()
    return app, adapter


def _own_asin(app: Any, sku: str) -> str:
    (key,) = [k for k in app.state.fake.spapi_items if k[1] == sku]
    return listed_asin(*key)


@pytest.mark.parametrize(
    ("scenario", "approval"),
    [
        (None, "open"),
        ("brand_restricted", "approval_required"),
        ("not_eligible", "not_eligible"),
        ("asin_not_found", "unknown"),
        ("no_code", "unknown"),
        ("unreadable", "unknown"),
        ("denied", "unknown"),
        ("refused", "unknown"),
        ("restrictions_5xx", "unknown"),
    ],
)
async def test_a_live_read_carries_the_listings_approval(
    scenario: str | None, approval: str
) -> None:
    """Only Amazon's empty list is `open`; an error or an unclear answer is `unknown`, and it
    never costs the scan the listing it did read."""
    sent = _five()
    app, adapter = await _amazon(sent)
    asin = _own_asin(app, sent.seller_sku)
    if scenario is not None:
        app.state.fake.spapi_restrictions[asin] = scenario
    got = await SnapshotReaderView(adapter).read_snapshot(sent.seller_sku)
    assert (got.outcome, got.approval) == ("read", approval)
    assert set(_asked(app)) == {asin}
    assert {c["method"] for c in app.state.fake.calls} == {"GET"}


@pytest.mark.parametrize("mode", ["no_asin", "gone"])
async def test_no_asin_or_no_listing_asks_nothing(mode: str) -> None:
    sent = _five()
    app, adapter = await _amazon(sent)
    app.state.fake.spapi_get[sent.seller_sku] = mode
    got = await SnapshotReaderView(adapter).read_snapshot(sent.seller_sku)
    assert got.approval == ("unknown" if mode == "no_asin" else None) and _asked(app) == []


async def test_a_listing_that_is_not_new_is_not_judged_on_the_new_condition() -> None:
    sent = _five()
    app, adapter = await _amazon(sent)
    (stored,) = app.state.fake.spapi_items.values()
    stored["attributes"]["condition_type"] = [{"value": "used_good"}]
    got = await SnapshotReaderView(adapter).read_snapshot(sent.seller_sku)
    assert (got.outcome, got.approval) == ("read", "unknown") and _asked(app) == []


async def test_the_scan_lanes_own_limiter_lets_the_approval_read_through() -> None:
    """Prod's limiter refuses an operation outside `SCAN_RATES`; the adapter would swallow that
    refusal, and C04 would never be measured."""
    from app.workers.outbound_limiter import PgOutboundLimiter, scan_rates

    async def first_call(_key: str, _window: Any) -> int:
        return 1

    sent = _five()
    app, _writer = await _amazon(sent)
    limiter = PgOutboundLimiter(
        "amazon", ACCOUNT, rates=scan_rates("amazon"), lane="scan", increment=first_call
    )
    adapter = amazon_adapter(app, rng=FixedRng(0.25), tokens=FakeTokens(app), limiter=limiter)
    got = await SnapshotReaderView(adapter).read_snapshot(sent.seller_sku)
    assert (got.outcome, got.approval) == ("read", "open")


async def test_a_slow_approval_read_is_given_up(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.adapters.amazon import constants

    sent = _five()
    _app, adapter = await _amazon(sent)

    async def slow(_asin: str) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(constants, "APPROVAL_READ_BUDGET_S", 0.01)
    monkeypatch.setattr(adapter._client, "get_restrictions", slow)
    got = await SnapshotReaderView(adapter).read_snapshot(sent.seller_sku)
    assert (got.outcome, got.approval) == ("read", "unknown")


async def test_the_status_syncs_own_read_asks_nothing() -> None:
    sent = _five()
    app, adapter = await _amazon(sent)
    await adapter.get_listing(sent.seller_sku, with_snapshot=True)
    assert _asked(app) == []


@pytest.mark.parametrize("size_read", ["ok", "gone", "raises"])
async def test_a_parents_approval_is_its_first_sizes(
    monkeypatch: pytest.MonkeyPatch, size_read: str
) -> None:
    sent = amazon_family()
    app, adapter = await _amazon(sent)
    parent, first, *rest = (u.seller_sku for u in sent.units())
    app.state.fake.spapi_restrictions[_own_asin(app, first)] = "brand_restricted"
    if size_read == "gone":
        app.state.fake.spapi_get[first] = "gone"
    read = adapter.read_snapshot

    async def reading(sku: str, **kw: Any) -> Any:
        if sku == first and size_read == "raises":
            raise RuntimeError("unseal")
        return await read(sku, **kw)

    monkeypatch.setattr(adapter, "read_snapshot", reading)

    async def factory(_t: uuid.UUID, _a: uuid.UUID) -> Any:
        return adapter

    set_snapshot_reader_factory(factory)
    row = _latest(NEW_ROW, b"\x01" * 32, parent)
    _install(monkeypatch, _Snapshots(None, row), RecordCounts(inserted=1))
    plan = dataclasses.replace(_plan(parent), other_sizes=(first, *rest), is_parent=True)
    got = await scan_refresh.refresh_snapshot(TENANT, SCAN, plan)
    # the parent's own good read stands whatever the size's read does
    assert (got.snapshot_id, got.outcome, got.write) == (NEW_ROW, "read", "inserted")
    assert got.approval == ("approval_required" if size_read == "ok" else "unknown")
    assert _own_asin(app, parent) not in _asked(app)


async def test_a_failed_write_carries_no_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    sku, _ = await _live_amazon()
    _install(monkeypatch, _Snapshots(None, None), RecordCounts(failed=1))
    got = await scan_refresh.refresh_snapshot(TENANT, SCAN, _plan(sku))
    assert got.write == "failed" and got.approval is None


def test_the_refresh_never_imports_a_mutating_adapter() -> None:
    """The view module is the only door (the import-linter contract also pins it)."""
    import ast
    from pathlib import Path

    tree = ast.parse(Path(scan_refresh.__file__).read_text())
    names = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert "app.workers.adapters" not in names
    assert not any(str(n).startswith("app.adapters.amazon") for n in names)
    assert snapshot_reader.__name__ in names
