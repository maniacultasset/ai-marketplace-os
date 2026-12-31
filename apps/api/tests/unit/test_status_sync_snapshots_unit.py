"""v2-1 T19 (AC7; B7, D5): the status sync writes listing snapshots, only for a tenant the one
switch is on for, and a snapshot failure never changes the sync.

The real job body runs over the in-process fake SP-API through the real reader view and Amazon
adapter; only the database is faked (the step-1 read, `apply_sync`, the persist unit of work).

Proof 1: with `LISTING_HEALTH_ENABLED` off, or `pilot` without this tenant, the Amazon request is
today's byte for byte (the fake's recorded query), the reads handed to `apply_sync` carry no
snapshot, the result is `{"skus": n}`, and the snapshot writer is never called.
Proof 2: a snapshot write that fails with a database or value error (inside its savepoint) is
logged and swallowed: `apply_sync` has already run, the job outcome is the same, and the V1
writes were flushed before the savepoint opened. A broken tenant guard still fails the job.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.core.config import get_settings
from app.db.guard import CrossTenantQueryError
from app.services import listing_snapshots
from app.workers import status_sync as worker
from app.workers.errors import RetryableJobError
from app.workers.readers import ReaderView, ReadFailed
from app.workers.registry import JobContext
from mkos_schemas.enums import JobKind
from sqlalchemy.exc import DataError, OperationalError
from tests.adapters.amazon_support import SELLER, amazon_adapter
from tests.support.fake_marketplace import build_fake

TENANT = uuid.UUID("00000000-0000-4000-8000-00000000aa01")
OTHER = uuid.UUID("00000000-0000-4000-8000-00000000aa02")
LISTING = uuid.UUID("00000000-0000-4000-8000-00000000bb01")
ACCOUNT = uuid.UUID("00000000-0000-4000-8000-00000000cc01")
V1_QUERY = "marketplaceIds=A21TJRUUN4KGV&includedData=summaries%2Cattributes%2Cissues"
SNAPSHOT_QUERY = V1_QUERY + "%2Coffers%2CfulfillmentAvailability"


# ---- the faked database ----


@dataclass
class _Listing:
    id: uuid.UUID = LISTING
    status: str = "published"
    status_reason: str | None = None
    current_version_id: Any = None
    last_published_at: Any = None
    live_confirmed_at: Any = None
    next_sync_at: Any = None
    paused_at: Any = None
    archived_at: Any = None
    marketplace_account_id: uuid.UUID | None = ACCOUNT
    marketplace: str = "amazon"


@dataclass
class _Item:
    seller_sku: str
    item_role: str
    live_confirmed_at: datetime | None = None
    marketplace_state: str = "live"
    state_changed_at: datetime | None = None


class _NoListings:
    """v2-5: the fix-verify hook reads the listing first; none here, so it records nothing."""

    async def get(self, listing_id: object) -> None:
        return None


_NO_LISTINGS = _NoListings()


class _NoSend:
    """No send of the listing is open, so a watched read of a family looks for none."""

    async def open_for_listing(self, listing_id: object) -> None:
        return None


class _Listings:
    def __init__(self, listing: _Listing) -> None:
        self.listing = listing

    async def get(self, listing_id: uuid.UUID) -> _Listing:
        assert listing_id == LISTING
        return self.listing


class _Accounts:
    def __init__(self, status: str = "active") -> None:
        self.status = status

    async def active_by_id(self, account_id: uuid.UUID) -> Any:
        assert account_id == ACCOUNT
        return type("State", (), {"status": self.status})()


class _Items:
    def __init__(
        self, skus: list[tuple[str, str]], live: datetime | None, state: tuple[str, Any]
    ) -> None:
        self.skus, self.live, self.state = skus, live, state

    async def for_listing(self, listing_id: uuid.UUID) -> list[_Item]:
        return [_Item(sku, role, self.live, *self.state) for sku, role in self.skus]


class _Session:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def flush(self) -> None:
        self.log.append("flush")

    @asynccontextmanager
    async def begin_nested(self) -> AsyncIterator[None]:
        self.log.append("savepoint")
        try:
            yield
        except BaseException:
            self.log.append("rollback_to_savepoint")
            raise
        self.log.append("release")


@dataclass
class World:
    app: Any
    skus: list[tuple[str, str]]
    log: list[str] = field(default_factory=list)
    reads: list[Any] = field(default_factory=list)
    recorded: list[dict[str, Any]] = field(default_factory=list)
    reader_kwargs: list[dict[str, Any]] = field(default_factory=list)
    decision: Any = "decision"
    listing: _Listing = field(default_factory=_Listing)
    account_status: str = "active"
    items_live_at: datetime | None = None
    items_state: tuple[str, Any] = ("live", None)
    record_error: BaseException | None = None

    def queries(self) -> list[str]:
        return [c["query"] for c in self.app.state.fake.calls if c["method"] == "GET"]


def _store(app: Any, sku: str) -> None:
    app.state.fake.spapi_items[(SELLER, sku)] = {
        "productType": "KURTA",
        "attributes": {"item_name": [{"value": f"Kurta {sku}"}]},
        "issues": [],
    }
    app.state.fake.spapi_summary[sku] = "BUYABLE"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    app = build_fake()
    w = World(app=app, skus=[("SKU-P", "parent"), ("SKU-C", "child")])
    for sku, _ in w.skus:
        _store(app, sku)

    @asynccontextmanager
    async def step_one(tenant_id: uuid.UUID) -> AsyncIterator[Any]:
        assert tenant_id in (TENANT, OTHER)
        yield type(
            "Uow",
            (),
            {
                "listings": _Listings(w.listing),
                "marketplace_accounts": _Accounts(w.account_status),
                "listing_items": _Items(w.skus, w.items_live_at, w.items_state),
                "submissions": _NoSend(),
            },
        )()

    class _Spy(ReaderView):
        __slots__ = ()

        async def get_listing(self, seller_sku: str, **kwargs: Any) -> Any:
            w.reader_kwargs.append(dict(kwargs))
            return await super().get_listing(seller_sku, **kwargs)

    async def open_reader(tenant_id: uuid.UUID, account_id: uuid.UUID) -> ReaderView:
        return _Spy(amazon_adapter(app))

    async def apply_sync(
        uow: Any, job_id: uuid.UUID, listing_id: uuid.UUID, reads: Any, *, look: Any
    ) -> Any:
        w.log.append("apply_sync")
        w.reads = list(reads)
        return w.decision

    async def record(uow: Any, **kwargs: Any) -> listing_snapshots.RecordCounts:
        w.log.append("record")
        w.recorded.append(kwargs)
        if w.record_error is not None:
            raise w.record_error
        return listing_snapshots.RecordCounts(inserted=len(kwargs["items"]))

    monkeypatch.setattr(worker, "tenant_uow", step_one)
    monkeypatch.setattr(worker, "open_reader", open_reader)
    monkeypatch.setattr(worker, "apply_sync", apply_sync)
    monkeypatch.setattr(listing_snapshots, "record", record)
    return w


def _switch(
    monkeypatch: pytest.MonkeyPatch, value: str, pilot: frozenset[uuid.UUID] = frozenset()
) -> None:
    settings = get_settings().model_copy(
        update={"listing_health_enabled": value, "v2_pilot_tenant_ids": pilot}
    )
    monkeypatch.setattr(worker, "get_settings", lambda: settings)


async def _run(w: World, tenant: uuid.UUID = TENANT) -> Any:
    ctx = JobContext(
        job_run_id=uuid.uuid4(),
        tenant_id=tenant,
        kind=JobKind.LISTING_STATUS_SYNC,
        request_id="req-1",
        payload={"listing_id": str(LISTING)},
    )
    outcome = await worker.run_listing_status_sync(ctx)
    assert outcome.persist is not None
    uow = type("PersistUow", (), {"session": _Session(w.log), "listings": _NO_LISTINGS})()
    await outcome.persist(uow)
    return outcome


def _v1_view(reads: list[Any]) -> list[tuple[Any, ...]]:
    return [
        (
            r.seller_sku,
            r.state,
            r.external_id,
            r.parent,
            r.errors,
            r.fields,
            r.not_buyable,
            r.product_type,
        )
        for r in reads
    ]


# ---- 2, 2b, proof 1: off, and pilot without this tenant, are today's sync ----


@pytest.mark.parametrize(
    ("value", "pilot"),
    [
        ("off", frozenset()),
        ("off", frozenset({TENANT})),
        ("pilot", frozenset()),
        ("pilot", frozenset({OTHER})),
    ],
)
async def test_off_is_todays_request_result_and_reads(
    world: World, monkeypatch: pytest.MonkeyPatch, value: str, pilot: frozenset[uuid.UUID]
) -> None:
    _switch(monkeypatch, value, pilot)
    outcome = await _run(world)
    assert world.queries() == [V1_QUERY, V1_QUERY]  # same URL, params and includedData
    assert world.reader_kwargs == [{"listing_id": LISTING}] * 2  # no snapshot keyword at all
    assert outcome.status == "succeeded" and outcome.result == {"skus": 2}
    assert [r.snapshot for r in world.reads] == [None, None]
    assert world.log == ["apply_sync"]  # no flush, no savepoint, no snapshot write
    assert world.recorded == []


async def test_off_and_on_hand_apply_sync_the_same_v1_reads(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch(monkeypatch, "off")
    off = await _run(world)
    off_reads = _v1_view(world.reads)
    _switch(monkeypatch, "on")
    on = await _run(world)
    assert _v1_view(world.reads) == off_reads
    assert on.status == off.status and on.result == off.result


# ---- 1, 2b, 4: on, and pilot with this tenant, write one row per SKU ----


@pytest.mark.parametrize(("value", "pilot"), [("on", frozenset()), ("pilot", frozenset({TENANT}))])
async def test_on_reads_offers_and_records_each_sku(
    world: World, monkeypatch: pytest.MonkeyPatch, value: str, pilot: frozenset[uuid.UUID]
) -> None:
    _switch(monkeypatch, value, pilot)
    outcome = await _run(world)
    assert world.queries() == [SNAPSHOT_QUERY, SNAPSHOT_QUERY]  # one GET per SKU, with offers
    assert world.reader_kwargs == [{"listing_id": LISTING, "with_snapshot": True}] * 2
    assert outcome.result == {"skus": 2}
    assert world.log == ["apply_sync", "flush", "savepoint", "record", "release"]
    (call,) = world.recorded
    assert call["account_id"] == ACCOUNT and call["marketplace"] == "amazon"
    assert call["origin"] == "status_sync"
    assert [(s.seller_sku, lid) for s, lid in call["items"]] == [
        ("SKU-P", LISTING),
        ("SKU-C", LISTING),
    ]


async def test_the_pilot_is_the_jobs_tenant(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Guard-must-fail pair: the same pilot list, another tenant's job reads as today."""
    _switch(monkeypatch, "pilot", frozenset({TENANT}))
    await _run(world, tenant=OTHER)
    assert world.queries() == [V1_QUERY, V1_QUERY] and world.recorded == []


# ---- 3, 5 ----


async def test_no_decision_writes_no_snapshot(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch(monkeypatch, "on")
    world.decision = None  # the listing went away or is no longer syncable
    await _run(world)
    assert world.log == ["apply_sync"] and world.recorded == []


async def test_unreadable_and_unknown_skus_are_skipped(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch(monkeypatch, "on")
    world.skus.append(("SKU-GONE", "child"))  # 404: the reader answers None
    await _run(world)
    (call,) = world.recorded
    assert [s.seller_sku for s, _ in call["items"]] == ["SKU-P", "SKU-C"]


async def test_no_snapshot_at_all_opens_no_savepoint(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch(monkeypatch, "on")
    world.skus[:] = [("SKU-GONE", "standalone")]
    await _run(world)
    assert world.log == ["apply_sync"] and world.recorded == []


# ---- 6, 7, proof 2: a failed snapshot write never fails or changes the sync ----


@pytest.mark.parametrize(
    "error",
    [
        DataError("INSERT", {}, Exception("value too long")),
        OperationalError("SELECT", {}, Exception("statement timeout")),
        ValueError("bad row"),
    ],
)
async def test_failed_snapshot_write_is_logged_and_swallowed(
    world: World, monkeypatch: pytest.MonkeyPatch, log_lines: Any, error: Exception
) -> None:
    _switch(monkeypatch, "off")
    expected = await _run(world)
    world.log.clear()
    world.app.state.fake.calls.clear()
    _switch(monkeypatch, "on")
    capture = log_lines()
    world.record_error = error
    outcome = await _run(world)
    assert outcome.status == expected.status and outcome.result == expected.result
    # V1 first and flushed; the snapshot savepoint rolled back on its own
    assert world.log == ["apply_sync", "flush", "savepoint", "record", "rollback_to_savepoint"]
    (line,) = [x for x in capture.lines() if x.get("message") == "snapshot.write_failed"]
    assert line["skus"] == 2 and line["error"] == type(error).__name__
    assert "SKU-P" not in capture.text()


async def test_cross_tenant_error_fails_the_job(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch(monkeypatch, "on")
    world.record_error = CrossTenantQueryError("other tenant")
    with pytest.raises(CrossTenantQueryError):
        await _run(world)


async def test_any_other_error_propagates(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    _switch(monkeypatch, "on")
    world.record_error = RuntimeError("a bug")
    with pytest.raises(RuntimeError):
        await _run(world)


async def test_the_v1_flush_error_is_not_swallowed(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`apply_sync`'s own writes go out before the snapshot savepoint, so their failure is the
    sync's (as today), never logged as a snapshot failure."""
    _switch(monkeypatch, "on")

    class _Boom(_Session):
        async def flush(self) -> None:
            raise DataError("UPDATE listings", {}, Exception("v1 write failed"))

    ctx = JobContext(
        job_run_id=uuid.uuid4(),
        tenant_id=TENANT,
        kind=JobKind.LISTING_STATUS_SYNC,
        request_id="req-1",
        payload={"listing_id": str(LISTING)},
    )
    outcome = await worker.run_listing_status_sync(ctx)
    assert outcome.persist is not None
    with pytest.raises(DataError):
        await outcome.persist(
            type("PersistUow", (), {"session": _Boom(world.log), "listings": _NO_LISTINGS})()
        )
    assert world.recorded == []


# ---- V2 week 2, T40: the daily check goes on after a refusal, a block or an edit ----

LIVE_AT = datetime(2026, 12, 1, tzinfo=UTC)


class _Watched:
    """The only two listing calls a watched read may make: lock it, and write its two times. Any
    other repository or method is an AttributeError, so the test also proves the draft, its
    versions, its items, its submissions and its tasks are never touched."""

    def __init__(self, listing: _Listing | None) -> None:
        self.listing = listing
        self.writes: list[dict[str, Any]] = []

    async def get_for_update(self, listing_id: uuid.UUID) -> _Listing | None:
        return self.listing

    async def set_columns(self, listing_id: uuid.UUID, **values: Any) -> bool:
        self.writes.append(values)
        return True


async def _watch(w: World, *, then: _Listing | str | None = "same") -> tuple[Any, _Watched]:
    ctx = JobContext(
        job_run_id=uuid.uuid4(),
        tenant_id=TENANT,
        kind=JobKind.LISTING_STATUS_SYNC,
        request_id="req-1",
        payload={"listing_id": str(LISTING)},
    )
    outcome = await worker.run_listing_status_sync(ctx)
    listings = _Watched(w.listing if isinstance(then, str) else then)
    if outcome.persist is not None:
        # a normal sync's fix check looks for the listing too; a watched read may not
        mine: Any = _NO_LISTINGS if w.listing.status == "published" else listings
        parts = {"session": _Session(w.log), "listings": mine, "submissions": _NoSend()}
        uow = type("PersistUow", (), parts)()
        await outcome.persist(uow)
    return outcome, listings


def _next_day(writes: list[dict[str, Any]], *, read: bool = True) -> None:
    (values,) = writes
    assert set(values) == ({"next_sync_at", "last_synced_at"} if read else {"next_sync_at"})
    assert timedelta(hours=24) <= values["next_sync_at"].offset < timedelta(hours=25)


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("needs_review", None),
        ("approved", None),
        ("blocked", "marketplace_action_required"),
        ("failed", "marketplace_rejected"),
        ("failed", "publish_failed"),
    ],
)
async def test_a_listing_that_was_live_is_still_read_every_day(
    world: World, monkeypatch: pytest.MonkeyPatch, status: str, reason: str | None
) -> None:
    _switch(monkeypatch, "on")
    world.listing = _Listing(status=status, status_reason=reason, live_confirmed_at=LIVE_AT)
    outcome, listings = await _watch(world)
    assert outcome.result == {"skus": 2, "watch": True}
    assert world.queries() == [SNAPSHOT_QUERY, SNAPSHOT_QUERY]
    (call,) = world.recorded
    assert call["origin"] == "monitor" and len(call["items"]) == 2
    assert "apply_sync" not in world.log  # no status move, item state, submission or issue row
    _next_day(listings.writes)


@pytest.mark.parametrize(
    ("switch", "listing"),
    [
        ("on", _Listing(status="needs_review")),  # never on Amazon
        ("on", _Listing(status="publishing", live_confirmed_at=LIVE_AT)),
        ("on", _Listing(status="needs_review", live_confirmed_at=LIVE_AT, paused_at=LIVE_AT)),
    ],
)
async def test_a_listing_that_is_not_watched_is_not_read(
    world: World, monkeypatch: pytest.MonkeyPatch, switch: str, listing: _Listing
) -> None:
    _switch(monkeypatch, switch)
    world.listing = listing
    outcome, listings = await _watch(world)
    assert outcome.result == {"skipped": True}
    assert world.queries() == [] and listings.writes == []


@pytest.mark.parametrize(
    ("then", "slot"),
    [
        ({"current_version_id": uuid.uuid4()}, True),  # edited while Kuinn read
        ({"last_published_at": LIVE_AT}, True),  # sent, and refused, while Kuinn read
        ({"status": "publishing"}, False),  # a publish owns the listing and its next slot
        ({"status": "published"}, False),
        ({"next_sync_at": LIVE_AT, "current_version_id": uuid.uuid4()}, False),
        (None, False),
    ],
)
async def test_a_read_older_than_the_listing_saves_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, then: dict[str, Any] | None, slot: bool
) -> None:
    _switch(monkeypatch, "on")
    world.listing = _Listing(status="needs_review", live_confirmed_at=LIVE_AT)
    later = None if then is None else replace(world.listing, **then)
    outcome, listings = await _watch(world, then=later)
    assert outcome.result is not None and outcome.result["watch"] is True
    assert world.recorded == []
    if slot:
        _next_day(listings.writes, read=False)
    else:
        assert listings.writes == []


async def test_a_refused_snapshot_never_costs_the_next_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch(monkeypatch, "on")
    world.listing = _Listing(status="blocked", live_confirmed_at=LIVE_AT)
    world.record_error = ValueError("bad row")
    _outcome, listings = await _watch(world)
    assert world.log[-1] == "rollback_to_savepoint"
    _next_day(listings.writes)


async def test_a_watched_listing_with_no_items_waits_a_day(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch(monkeypatch, "on")
    world.skus.clear()
    world.listing = _Listing(status="blocked", live_confirmed_at=LIVE_AT)
    outcome, listings = await _watch(world)
    assert outcome.result == {"skipped": True, "watch": True}
    _next_day(listings.writes, read=False)


@pytest.mark.parametrize("off", ["marketplace", "account"])
async def test_a_watched_listing_nobody_can_read_now_keeps_its_slot_and_only_looks(
    world: World, monkeypatch: pytest.MonkeyPatch, off: str
) -> None:
    """Skipped, and still marked `watch`: the job's end must not start the resolution step of a
    refused listing, which can send it again."""
    _switch(monkeypatch, "on")
    world.listing = _Listing(status="failed", live_confirmed_at=LIVE_AT)
    if off == "marketplace":
        monkeypatch.setattr(worker, "marketplace_enabled", lambda *_: False)
    else:
        world.account_status = "needs_reconnect"
    outcome, listings = await _watch(world)
    assert outcome.result == {"skipped": True, "watch": True}
    assert world.queries() == []
    ((slot,),) = [tuple(w.values()) for w in listings.writes]
    assert slot.offset == timedelta(0)  # due as soon as it can be read (the scheduler waits)


# ---- V2 week 2, T41: a listing Amazon no longer finds ----


@pytest.mark.parametrize("watch", [True, False])
@pytest.mark.parametrize(
    ("monitoring", "asked"), [("on", True), ("off", False)], ids=["on", "monitoring_off"]
)
async def test_a_not_found_read_is_told_only_with_monitoring_on(
    world: World, monkeypatch: pytest.MonkeyPatch, watch: bool, monitoring: str, asked: bool
) -> None:
    calls: list[dict[str, Any]] = []

    async def gone(uow: Any, **kw: Any) -> int:
        calls.append(kw)
        raise ValueError("a failure here never costs the read")

    monkeypatch.setattr(worker, "raise_gone", gone, raising=False)
    _switch(monkeypatch, "on")
    settings = get_settings().model_copy(
        update={"listing_health_enabled": "on", "monitoring_enabled": monitoring}
    )
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    if watch:
        world.listing = _Listing(status="blocked", live_confirmed_at=LIVE_AT)
    world.skus.append(("NOT-THERE", "child"))
    outcome, listings = await _watch(world)
    assert outcome.result is not None and outcome.result["skus"] == 3
    assert len(world.recorded) == 1  # the sizes that were found are saved as before
    if watch:
        _next_day(listings.writes)
    if not asked:
        assert calls == []
        return
    (call,) = calls
    assert call["missing"] == frozenset({"NOT-THERE"}) and call["account_id"] == ACCOUNT
    assert call["listing"].id == LISTING
    assert world.log[-1] == "rollback_to_savepoint"


async def test_a_read_that_found_every_sku_asks_nothing_more(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def gone(uow: Any, **kw: Any) -> int:
        raise AssertionError("nothing is missing")

    monkeypatch.setattr(worker, "raise_gone", gone, raising=False)
    _switch(monkeypatch, "on")
    settings = get_settings().model_copy(
        update={"listing_health_enabled": "on", "monitoring_enabled": "on"}
    )
    monkeypatch.setattr(worker, "get_settings", lambda: settings)
    await _watch(world)


# ---- the correction round: the switch off, and a second look before "gone" ----


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        ("failed", "marketplace_rejected"),
        ("failed", "publish_failed"),
        ("blocked", "marketplace_action_required"),
        ("needs_review", None),
    ],
)
async def test_with_the_snapshots_off_a_slot_left_behind_is_not_read(
    world: World, monkeypatch: pytest.MonkeyPatch, status: str, reason: str | None
) -> None:
    """Rollback step 1 is this switch. The slots given while it was on are still there: no read, and
    `watch`, so the job's end starts no resolution step, which could send the listing again."""
    _switch(monkeypatch, "off")
    world.listing = _Listing(status=status, status_reason=reason, live_confirmed_at=LIVE_AT)
    outcome, listings = await _watch(world)
    assert outcome.result == {"skipped": True, "watch": True}
    assert world.queries() == [] and "apply_sync" not in world.log and listings.writes == []


async def test_with_the_snapshots_off_a_partly_published_listing_is_still_polled(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guard: these have their own V1 poll."""
    _switch(monkeypatch, "off")
    world.listing = _Listing(
        status="failed", status_reason="publish_partial", live_confirmed_at=LIVE_AT
    )
    outcome, _ = await _watch(world)
    assert outcome.result == {"skus": 2} and "apply_sync" in world.log


def _answers(monkeypatch: pytest.MonkeyPatch, world: World, *modes: str) -> None:
    """What each read in turn answers (`fail`: Amazon does not answer)."""
    left = list(modes)

    class _Script(ReaderView):
        __slots__ = ()

        async def get_listing(self, seller_sku: str, **kwargs: Any) -> Any:
            mode = left.pop(0)
            if mode == "fail":
                raise ReadFailed("ServerError")
            world.app.state.fake.spapi_get[seller_sku] = mode
            return await super().get_listing(seller_sku, **kwargs)

    async def open_reader(tenant_id: uuid.UUID, account_id: uuid.UUID) -> ReaderView:
        return _Script(amazon_adapter(world.app))

    monkeypatch.setattr(worker, "open_reader", open_reader)


def _one_live_sku(world: World) -> None:
    world.skus[:] = [("SKU-C", "standalone")]
    world.items_live_at = LIVE_AT


@pytest.mark.parametrize("switch", ["on", "off"])
@pytest.mark.parametrize(
    ("modes", "state"),
    [
        (("gone", "gone"), None),  # both agree
        (("gone", "buyable"), "live"),  # the first answer was wrong: the good read counts
        (("no_summary", "no_summary"), "processing"),
        (("no_summary", "buyable"), "live"),
        (("buyable",), "live"),
        (("inactive",), "inactive"),
    ],
)
async def test_a_live_sku_is_gone_only_when_two_reads_agree(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    switch: str,
    modes: tuple[str, ...],
    state: str | None,
) -> None:
    _switch(monkeypatch, switch)
    _one_live_sku(world)
    _answers(monkeypatch, world, *modes)
    await _watch(world)
    assert [r.state for r in world.reads] == [state]
    assert len(world.queries()) == len(modes)


@pytest.mark.parametrize("watch", [True, False])
@pytest.mark.parametrize(
    "modes", [("gone", "fail"), ("no_summary", "fail"), ("gone", "no_summary")]
)
async def test_an_unsure_second_read_stores_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, modes: tuple[str, ...], watch: bool
) -> None:
    """The job is tried again; no persist runs, so no state, snapshot or alert is written."""
    _switch(monkeypatch, "on")
    _one_live_sku(world)
    if watch:
        world.listing = _Listing(status="blocked", live_confirmed_at=LIVE_AT)
    _answers(monkeypatch, world, *modes)
    with pytest.raises(RetryableJobError):
        await _watch(world)
    assert world.log == [] and world.recorded == []


async def test_a_sku_never_read_live_is_asked_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guard: a listing just sent is not found for some minutes, which is no news."""
    _switch(monkeypatch, "on")
    world.skus[:] = [("SKU-C", "standalone")]
    _answers(monkeypatch, world, "gone")
    await _watch(world)
    assert [r.state for r in world.reads] == [None]


@pytest.mark.parametrize("watch", [True, False])
@pytest.mark.parametrize(
    ("live_at", "state", "changed", "missed"),
    [
        (LIVE_AT, "removed", 3, True),
        (LIVE_AT, "processing", 3, True),  # a size missed twice beside a live one
        (LIVE_AT, "processing", 0, False),  # it only waits since the last send
        (LIVE_AT, "live", 3, False),
        (LIVE_AT, "inactive", 3, False),
        (None, "processing", 3, False),  # never seen live: nothing was lost
    ],
)
async def test_a_found_again_sku_says_when_it_was_missed(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    watch: bool,
    live_at: datetime | None,
    state: str,
    changed: int,
    missed: bool,
) -> None:
    """`record` stores the read even when nothing changed, so the alert can close."""
    _switch(monkeypatch, "on")
    _one_live_sku(world)
    world.items_live_at = live_at
    at = LIVE_AT + timedelta(days=changed)
    world.items_state = (state, at)
    world.listing = _Listing(
        status="blocked" if watch else "published",
        live_confirmed_at=LIVE_AT,
        last_published_at=LIVE_AT,
    )
    await _watch(world)
    (call,) = world.recorded
    assert call["missed_at"] == ({"SKU-C": at} if missed else {})
