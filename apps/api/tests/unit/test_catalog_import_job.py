"""v2-1 T23, T24 (AC8; B7, B9, D12): the catalog import body against a fake reader view and a fake
unit of work (no database).

The fake unit of work commits a transaction's writes (`set_result`, the recorded snapshots) only
when it exits cleanly, as a real one does, so a lost fence (`StaleAttempt`) rolls its batch
back. The fake view counts every call."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.adapters.amazon import constants as amazon_constants
from app.adapters.amazon.client import failure
from app.adapters.base import PermissionDenied
from app.adapters.snapshots import CatalogExport, CatalogRow, ExportStatus, ListingsBatch
from app.services import listing_snapshots
from app.services.imports.runner import StaleAttempt
from app.workers import catalog_import as job
from app.workers import catalog_readers
from app.workers.catalog_readers import AccountInactive, ExportUnreadable, ReadFailed
from app.workers.errors import JobFailed, RetryableJobError
from app.workers.registry import JobContext
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

TENANT = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000000a1")
ACCOUNT = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000000a2")
JOB = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000000a3")
KUINN_LISTING = uuid.UUID("0b1c2d3e-0000-4000-8000-0000000000a4")
SECRET_LINK = "https://tortuga-prod-eu.s3.amazonaws.com/doc?X-Amz-Signature=deadbeef"
T0 = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


# ---- fakes ----


@dataclass
class Snap:
    seller_sku: str


@dataclass
class Account:
    id: uuid.UUID
    marketplace: str = "amazon"
    seller_id: str = "SELLER1"
    status: str = "active"


@dataclass
class JobRow:
    entity_type: str = "catalog_import"
    entity_id: uuid.UUID = ACCOUNT
    result_json: dict[str, Any] | None = None


@dataclass
class World:
    job: JobRow = field(default_factory=JobRow)
    account: Account | None = field(default_factory=lambda: Account(ACCOUNT))
    listing_ids: dict[str, uuid.UUID] = field(default_factory=dict)
    saved: list[dict[str, Any]] = field(default_factory=list)  # every committed set_result
    recorded: list[tuple[str, uuid.UUID | None]] = field(default_factory=list)  # committed rows
    fence_lost_on: int | None = None  # the n-th set_result (1-based) loses its fence
    set_result_calls: int = 0
    revoke_after_saves: int | None = None  # revoke the account once this many saves landed


class FakeJobs:
    def __init__(self, world: World, pending: dict[str, Any]) -> None:
        self.world = world
        self.pending = pending

    async def get_by_id(self, job_id: uuid.UUID) -> Any:
        assert job_id == JOB
        row = self.world.job
        if self.world.saved:  # the row as this run saved it
            return JobRow(row.entity_type, row.entity_id, self.world.saved[-1])
        return row

    async def set_result(self, job_id: uuid.UUID, attempt: int, result: dict[str, Any]) -> bool:
        self.world.set_result_calls += 1
        if self.world.fence_lost_on == self.world.set_result_calls:
            return False
        self.pending.setdefault("saved", []).append(result)
        return True


class FakeAccounts:
    def __init__(self, world: World) -> None:
        self.world = world

    async def active_by_id(self, account_id: uuid.UUID) -> Any:
        account = self.world.account
        return account if account is not None and account.id == account_id else None


class FakeItems:
    def __init__(self, world: World) -> None:
        self.world = world

    async def listing_ids_by_sku(self, account_id: uuid.UUID, skus: Any) -> dict[str, uuid.UUID]:
        return {s: i for s, i in self.world.listing_ids.items() if s in set(skus)}


class FakeUow:
    def __init__(self, world: World) -> None:
        self.pending: dict[str, Any] = {}
        self.job_runs = FakeJobs(world, self.pending)
        self.marketplace_accounts = FakeAccounts(world)
        self.listing_items = FakeItems(world)


class View:
    """The catalog reader view, scripted."""

    def __init__(
        self,
        skus: list[str],
        *,
        states: list[str] | None = None,
        missing: set[str] | None = None,
        fail_on_batch: int | None = None,
        unreadable: bool = False,
        skipped: dict[str, int] | None = None,
    ) -> None:
        self.rows = [CatalogRow(s, None, "Active", None, None) for s in skus]
        self.states = list(states or ["IN_QUEUE", "IN_PROGRESS", "DONE"])
        self.missing = missing or set()
        self.fail_on_batch = fail_on_batch
        self.unreadable = unreadable
        self.skipped = skipped or {}
        self.calls: list[str] = []
        self.batches: list[list[str]] = []
        self.closed = 0

    async def start_catalog_export(self) -> str:
        self.calls.append("start")
        return "50123"

    async def catalog_export_status(self, export_id: str) -> ExportStatus:
        self.calls.append(f"status:{export_id}")
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if state == "DONE":
            return ExportStatus(state="done", document_id="amzn1.doc.1")
        if state in ("FATAL", "CANCELLED"):
            return ExportStatus(state="failed" if state == "FATAL" else "cancelled")
        return ExportStatus(state="pending")

    async def read_catalog_export(self, document_id: str) -> CatalogExport:
        self.calls.append(f"export:{document_id}")
        if self.unreadable:
            raise ExportUnreadable("CatalogExportUnreadable")
        return CatalogExport(rows=list(self.rows), malformed=1)

    async def read_listings(self, skus: Any, *, budget: Any) -> ListingsBatch:
        self.calls.append("read")
        self.batches.append(list(skus))
        if self.fail_on_batch == len(self.batches):
            raise ReadFailed("MarketplaceUnavailable")
        snaps: list[Any] = [Snap(s) for s in skus if s not in self.missing]
        budget.single_gets_left -= 1
        return ListingsBatch(
            snapshots=snaps,
            missing=[s for s in skus if s in self.missing],
            skipped=dict(self.skipped),
        )

    async def aclose(self) -> None:
        self.closed += 1


class Clock:
    def __init__(self) -> None:
        self.now = T0
        self.mono = 1000.0
        self.slept: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.mono += seconds
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def switches(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    monkeypatch.setenv("CATALOG_IMPORT_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(job, "_sleep", c.sleep)
    monkeypatch.setattr(job, "_now", lambda: c.now)
    monkeypatch.setattr(job, "_monotonic", lambda: c.mono)
    return c


@dataclass
class Rig:
    world: World
    opened: list[uuid.UUID]
    view: View | None = None


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch, switches: None, clock: Clock) -> Rig:
    world = World()
    state = Rig(world=world, opened=[])

    @asynccontextmanager
    async def tenant_uow(tenant_id: uuid.UUID, **_: Any) -> AsyncIterator[FakeUow]:
        assert tenant_id == TENANT
        uow = FakeUow(world)
        yield uow  # an exception here leaves `pending` uncommitted (rolled back)
        world.saved.extend(uow.pending.get("saved", []))
        world.recorded.extend(uow.pending.get("rows", []))
        revoke = world.revoke_after_saves
        if revoke is not None and len(world.saved) >= revoke and world.account is not None:
            world.account.status = "revoked"

    async def record(uow: FakeUow, **kwargs: Any) -> Any:
        assert kwargs["origin"] == "catalog_import"
        assert kwargs["account_id"] == ACCOUNT and kwargs["marketplace"] == "amazon"
        rows = [(s.seller_sku, listing_id) for s, listing_id in kwargs["items"]]
        uow.pending.setdefault("rows", []).extend(rows)
        return None

    async def open_reader(tenant_id: uuid.UUID, account_id: uuid.UUID) -> View:
        state.opened.append(account_id)
        assert state.view is not None
        return state.view

    monkeypatch.setattr(job, "tenant_uow", tenant_uow)
    monkeypatch.setattr(listing_snapshots, "record", record)
    monkeypatch.setattr(job, "open_catalog_reader", open_reader)
    return state


def ctx(payload: dict[str, Any] | None = None, attempt: int = 1) -> JobContext:
    body = payload or {"op": "catalog_import", "marketplace_account_id": str(ACCOUNT)}
    return JobContext(JOB, TENANT, JobKind.BULK_IMPORT, "req-1", body, attempt)


def skus(n: int) -> list[str]:
    return [f"SKU-{i:05d}" for i in range(n)]


# ---- part 1: the report phase (T23) ----


async def test_happy_report_phase_creates_once_and_polls_until_done(rig: Rig, clock: Clock) -> None:
    rig.view = View(skus(3))
    out = await job.run_catalog_import(ctx())
    assert rig.view.calls[:4] == ["start", "status:50123", "status:50123", "status:50123"]
    assert rig.view.calls.count("start") == 1
    assert clock.slept == [15, 15]
    # the report id is saved before the first poll; the document id once done
    assert rig.world.saved[0]["report_id"] == "50123" and rig.world.saved[0]["document_id"] is None
    assert rig.world.saved[1]["document_id"] == "amzn1.doc.1"
    assert out.status == "succeeded" and out.result is not None
    assert out.result["phase"] == "done" and out.result["skus_done"] == 3
    assert rig.view.closed == 1


async def test_a_saved_report_id_is_polled_never_created_again(rig: Rig) -> None:
    rig.world.job.result_json = {"op": "catalog_import", "phase": "report", "report_id": "777"}
    rig.view = View(skus(2), states=["DONE"])
    await job.run_catalog_import(ctx())
    assert "start" not in rig.view.calls
    assert rig.view.calls[0] == "status:777"


async def test_a_cancelled_report_ends_with_no_listings(rig: Rig) -> None:
    """Amazon cancels a report it has no data for, and names no reason."""
    rig.view = View(skus(2), states=["IN_QUEUE", "CANCELLED"])
    out = await job.run_catalog_import(ctx())
    assert out.status == "succeeded" and out.error is None and out.result is not None
    assert (out.result["phase"], out.result["stopped"]) == ("done", None)
    assert (out.result["skus_total"], out.result["skus_done"]) == (0, 0)
    assert out.result["progress_pct"] == 100
    assert rig.world.recorded == []
    assert not any(c.startswith("export") or c == "read" for c in rig.view.calls)
    assert rig.view.closed == 1


async def test_a_failed_report_fails_the_job(rig: Rig) -> None:
    rig.view = View(skus(2), states=["IN_QUEUE", "FATAL"])
    with pytest.raises(JobFailed) as caught:
        await job.run_catalog_import(ctx())
    assert caught.value.report.error_code is ErrorCode.IMPORT_FAILED
    assert rig.world.recorded == []
    assert rig.view.closed == 1


async def test_a_slow_report_is_retryable_and_keeps_its_id(rig: Rig, clock: Clock) -> None:
    rig.view = View(skus(2), states=["IN_PROGRESS"])
    with pytest.raises(RetryableJobError) as caught:
        await job.run_catalog_import(ctx())
    assert caught.value.code is ErrorCode.MARKETPLACE_UNAVAILABLE
    assert sum(clock.slept) >= 600
    assert rig.world.saved[-1]["report_id"] == "50123"


async def test_an_unreadable_report_fails_with_nothing_written(rig: Rig) -> None:
    rig.view = View(skus(2), unreadable=True)
    with pytest.raises(JobFailed) as caught:
        await job.run_catalog_import(ctx())
    assert caught.value.report.error_code is ErrorCode.IMPORT_FAILED
    assert "cannot read" in caught.value.report.errors[0].message
    assert rig.world.recorded == [] and "read" not in rig.view.calls


@pytest.mark.parametrize(
    "env",
    [
        {"CATALOG_IMPORT_ENABLED": "off"},
        {"LISTING_HEALTH_ENABLED": "off"},
        {"CATALOG_IMPORT_ENABLED": "pilot", "V2_PILOT_TENANT_IDS": str(uuid.uuid4())},
    ],
)
async def test_switch_off_at_start_stops_before_any_read(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    from app.core.config import get_settings

    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    rig.view = View(skus(2))
    out = await job.run_catalog_import(ctx())
    assert out.status == "succeeded" and out.result is not None
    assert out.result["stopped"] == "switch_off"
    assert rig.opened == [] and rig.view.calls == []


async def test_a_pilot_tenant_on_the_list_runs(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("CATALOG_IMPORT_ENABLED", "pilot")
    monkeypatch.setenv("V2_PILOT_TENANT_IDS", str(TENANT))
    get_settings.cache_clear()
    rig.view = View(skus(2))
    out = await job.run_catalog_import(ctx())
    assert out.result is not None and out.result["phase"] == "done"


async def test_more_than_the_cap_reads_the_first_10000_and_is_partial(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(amazon_constants, "MAX_CATALOG_SKUS", 45)
    rig.view = View(list(reversed(skus(46))))
    out = await job.run_catalog_import(ctx())
    assert out.result is not None
    assert out.result["partial"] is True and out.result["skus_total"] == 45
    sent = [s for batch in rig.view.batches for s in batch]
    assert sent == skus(45)  # sorted; the 46th never sent


async def test_the_document_link_is_never_stored_or_logged(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rig.view = View(skus(3))
    out = await job.run_catalog_import(ctx())
    texts = [str(s) for s in rig.world.saved] + [str(out.result)]
    texts += [r.getMessage() + str(r.__dict__) for r in caplog.records]
    assert not any("amazonaws" in t or "Signature" in t for t in texts)
    assert not any(SECRET_LINK in t for t in texts)


async def test_resume_in_the_content_phase_skips_create_and_poll(rig: Rig) -> None:
    rig.world.job.result_json = job.CatalogImportProgress(
        phase="content",
        report_id="50123",
        document_id="amzn1.doc.9",
        skus_total=45,
        next_index=40,
        skus_done=40,
        content_started_at=T0,
    ).result()
    rig.view = View(skus(45))
    out = await job.run_catalog_import(ctx(attempt=2))
    assert rig.view.calls[0] == "export:amzn1.doc.9"
    assert "start" not in rig.view.calls
    assert not any(c.startswith("status:") for c in rig.view.calls)
    assert rig.view.batches == [skus(45)[40:]]
    assert out.result is not None and out.result["skus_done"] == 45


async def test_a_payload_naming_another_account_fails_before_any_read(rig: Rig) -> None:
    rig.view = View(skus(2))
    other = {"op": "catalog_import", "marketplace_account_id": str(uuid.uuid4())}
    with pytest.raises(JobFailed) as caught:
        await job.run_catalog_import(ctx(other))
    assert caught.value.report.error_code is ErrorCode.IMPORT_FAILED
    assert rig.opened == []


@pytest.mark.parametrize(
    "payload", [{"op": "catalog_import"}, {"op": "catalog_import", "marketplace_account_id": "x"}]
)
async def test_a_bad_payload_fails(rig: Rig, payload: dict[str, Any]) -> None:
    rig.view = View([])
    with pytest.raises(JobFailed):
        await job.run_catalog_import(ctx(payload))
    assert rig.opened == []


async def test_a_job_on_another_entity_type_fails(rig: Rig) -> None:
    rig.world.job.entity_type = "import"
    rig.view = View([])
    with pytest.raises(JobFailed):
        await job.run_catalog_import(ctx())
    assert rig.opened == []


async def test_a_flipkart_account_fails(rig: Rig) -> None:
    assert rig.world.account is not None
    rig.world.account.marketplace = "flipkart"
    rig.view = View([])
    with pytest.raises(JobFailed) as caught:
        await job.run_catalog_import(ctx())
    assert caught.value.report.error_code is ErrorCode.IMPORT_FAILED
    assert rig.opened == []


@pytest.mark.parametrize("status", ["revoked", "needs_reconnect"])
async def test_an_account_that_must_reconnect_fails_auth_expired(rig: Rig, status: str) -> None:
    assert rig.world.account is not None
    rig.world.account.status = status
    rig.view = View([])
    with pytest.raises(JobFailed) as caught:
        await job.run_catalog_import(ctx())
    assert caught.value.report.error_code is ErrorCode.AUTH_EXPIRED
    assert rig.opened == []


async def test_a_reader_that_cannot_open_is_retryable(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(tenant_id: uuid.UUID, account_id: uuid.UUID) -> Any:
        raise ReadFailed("MarketplaceUnavailable")

    monkeypatch.setattr(job, "open_catalog_reader", broken)
    with pytest.raises(RetryableJobError):
        await job.run_catalog_import(ctx())


# ---- part 2: the content phase (T24) ----


async def test_45_skus_in_batches_of_20_20_5_with_the_kuinn_listing_id(rig: Rig) -> None:
    rig.world.listing_ids = {"SKU-00007": KUINN_LISTING}
    rig.view = View(skus(45))
    out = await job.run_catalog_import(ctx())
    assert [len(b) for b in rig.view.batches] == [20, 20, 5]
    ids = dict(rig.world.recorded)
    assert ids["SKU-00007"] == KUINN_LISTING
    assert all(v is None for k, v in ids.items() if k != "SKU-00007")
    assert out.result is not None and out.result["skus_done"] == 45


async def test_a_missing_sku_is_skipped_and_the_rest_recorded(rig: Rig) -> None:
    rig.view = View(skus(45), missing={"SKU-00030"})
    out = await job.run_catalog_import(ctx())
    assert len(rig.world.recorded) == 44
    assert out.result is not None
    assert out.result["skus_done"] == 44
    assert out.result["skus_skipped"] == 1 + 1  # the missing SKU and the malformed export row


async def test_skipped_reasons_and_budgets_are_carried(rig: Rig) -> None:
    rig.view = View(skus(45), skipped={"oversize": 2})
    out = await job.run_catalog_import(ctx())
    assert out.result is not None
    assert out.result["skipped_reasons"] == {"oversize": 6}
    assert out.result["single_gets_left"] == 200 - 3


async def test_a_kill_after_batch_2_resumes_at_40_with_no_new_report(rig: Rig) -> None:
    rig.view = View(skus(45), fail_on_batch=3)
    with pytest.raises(RetryableJobError):
        await job.run_catalog_import(ctx())
    assert rig.world.saved[-1]["next_index"] == 40
    assert len(rig.world.recorded) == 40
    # the next attempt starts from the saved progress
    rig.world.job.result_json = rig.world.saved[-1]
    rig.view = View(skus(45))
    out = await job.run_catalog_import(ctx(attempt=2))
    assert "start" not in rig.view.calls
    assert rig.view.batches == [skus(45)[40:]]
    assert len(rig.world.recorded) == 45
    assert out.result is not None and out.result["skus_done"] == 45


async def test_switch_turned_off_before_batch_2_stops_and_keeps_batch_1(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings

    rig.view = View(skus(45))
    real = rig.view.read_listings

    async def read_then_switch_off(batch: Any, *, budget: Any) -> ListingsBatch:
        got = await real(batch, budget=budget)
        monkeypatch.setenv("CATALOG_IMPORT_ENABLED", "off")
        get_settings.cache_clear()
        return got

    rig.view.read_listings = read_then_switch_off  # type: ignore[method-assign,assignment]
    out = await job.run_catalog_import(ctx())
    assert out.result is not None and out.result["stopped"] == "switch_off"
    assert out.result["partial"] is True
    assert len(rig.view.batches) == 1 and len(rig.world.recorded) == 20


async def test_a_lost_fence_in_batch_2_rolls_it_back(rig: Rig) -> None:
    # saves: report id, document id, content start, batch 1, then batch 2 loses its fence
    rig.world.fence_lost_on = 5
    rig.view = View(skus(45))
    with pytest.raises(StaleAttempt):
        await job.run_catalog_import(ctx())
    assert len(rig.world.recorded) == 20  # batch 2's rows were never committed
    assert rig.world.saved[-1]["next_index"] == 20
    assert rig.view.closed == 1


async def test_every_save_after_the_create_carries_the_report_and_document_ids(rig: Rig) -> None:
    """Guard-must-fail: write only the changed keys and `report_id` vanishes from batch saves."""
    rig.view = View(skus(45))
    await job.run_catalog_import(ctx())
    assert len(rig.world.saved) == 6
    assert all(s["report_id"] == "50123" for s in rig.world.saved)
    assert all(s["document_id"] == "amzn1.doc.1" for s in rig.world.saved[1:])
    assert all(s["op"] == "catalog_import" for s in rig.world.saved)


async def test_the_account_revoked_before_batch_2_stops(rig: Rig) -> None:
    rig.world.revoke_after_saves = 4  # report id, document id, content start, batch 1
    rig.view = View(skus(45))
    out = await job.run_catalog_import(ctx())
    assert out.result is not None and out.result["stopped"] == "account_inactive"
    assert out.result["partial"] is True
    assert len(rig.view.batches) == 1 and len(rig.world.recorded) == 20


async def test_an_auth_refusal_mid_read_stops_account_inactive(rig: Rig) -> None:
    rig.view = View(skus(45))

    async def refused(batch: Any, *, budget: Any) -> ListingsBatch:
        raise AccountInactive("AuthExpired")

    rig.view.read_listings = refused  # type: ignore[method-assign,assignment]
    out = await job.run_catalog_import(ctx())
    assert out.result is not None and out.result["stopped"] == "account_inactive"


async def test_past_the_time_budget_stops_budget(rig: Rig, clock: Clock) -> None:
    rig.view = View(skus(45))
    real = rig.view.read_listings

    async def slow(batch: Any, *, budget: Any) -> ListingsBatch:
        clock.now += timedelta(seconds=1300)
        return await real(batch, budget=budget)

    rig.view.read_listings = slow  # type: ignore[method-assign,assignment]
    out = await job.run_catalog_import(ctx())
    assert out.result is not None and out.result["stopped"] == "budget"
    assert out.result["partial"] is True
    assert len(rig.view.batches) == 2


async def test_a_resume_already_past_the_budget_stops_with_no_reader(
    rig: Rig, clock: Clock
) -> None:
    rig.world.job.result_json = job.CatalogImportProgress(
        phase="content",
        report_id="50123",
        document_id="amzn1.doc.9",
        skus_total=45,
        next_index=20,
        content_started_at=T0 - timedelta(seconds=2_401),
    ).result()
    rig.view = View(skus(45))
    out = await job.run_catalog_import(ctx(attempt=2))
    assert out.result is not None and out.result["stopped"] == "budget"
    assert rig.opened == [] and rig.view.calls == []


async def test_an_attempt_near_the_job_timeout_hands_over_to_a_retry(
    rig: Rig, clock: Clock
) -> None:
    rig.view = View(skus(45))
    real = rig.view.read_listings

    async def slow(batch: Any, *, budget: Any) -> ListingsBatch:
        clock.mono += job.ATTEMPT_BUDGET_S
        return await real(batch, budget=budget)

    rig.view.read_listings = slow  # type: ignore[method-assign,assignment]
    with pytest.raises(RetryableJobError):
        await job.run_catalog_import(ctx())
    assert rig.world.saved[-1]["next_index"] == 20


def test_an_unreadable_saved_progress_starts_fresh() -> None:
    assert job.CatalogImportProgress.saved({"op": "catalog_import", "next_index": -1}) == (
        job.CatalogImportProgress()
    )
    assert job.CatalogImportProgress.saved({"import_id": "x"}) == job.CatalogImportProgress()
    assert job.CatalogImportProgress.saved(None) == job.CatalogImportProgress()


# ---- the job's progress_pct (the web progress bar reads GET /jobs/{job_id}) ----


def _envelope(status: str, result_json: dict[str, Any] | None) -> Any:
    from types import SimpleNamespace

    from app.services.jobs import to_envelope

    row = SimpleNamespace(
        id=JOB,
        kind=JobKind.BULK_IMPORT.value,
        status=status,
        node=None,
        attempt=1,
        max_attempts=3,
        listing_id=None,
        entity_type="catalog_import",
        entity_id=ACCOUNT,
        result_json=result_json,
        error_report_json=None,
        request_id="req-1",
        correlation_id=uuid.uuid4(),
        queued_at=T0,
        started_at=T0 if status != "queued" else None,
        finished_at=T0 if status == "succeeded" else None,
    )
    return to_envelope(row)  # type: ignore[arg-type]


async def test_every_save_carries_progress_pct_as_the_skus_are_read(rig: Rig) -> None:
    """Guard-must-fail: a save without `progress_pct` leaves the running job's bar at 0."""
    rig.view = View(skus(45))
    out = await job.run_catalog_import(ctx())
    # report id, document id, content start (0), then 20, 40 and 45 of 45 SKUs read (99 at most)
    assert [s["progress_pct"] for s in rig.world.saved] == [0, 0, 0, 44, 88, 99]
    assert out.result is not None and out.result["progress_pct"] == 100
    assert [_envelope("running", s).progress_pct for s in rig.world.saved] == [0, 0, 0, 44, 88, 99]
    assert _envelope("succeeded", out.result).progress_pct == 100


async def test_a_skipped_sku_still_moves_the_progress(rig: Rig) -> None:
    rig.view = View(skus(45), missing={"SKU-00001", "SKU-00002"})
    await job.run_catalog_import(ctx())
    assert [s["progress_pct"] for s in rig.world.saved[3:]] == [44, 88, 99]


async def test_a_resumed_attempt_keeps_counting_from_its_saved_index(rig: Rig) -> None:
    rig.view = View(skus(45), fail_on_batch=3)
    with pytest.raises(RetryableJobError):
        await job.run_catalog_import(ctx())
    assert rig.world.saved[-1]["progress_pct"] == 88
    rig.world.job.result_json = rig.world.saved[-1]  # a stale progress_pct is never read back
    rig.view = View(skus(45))
    out = await job.run_catalog_import(ctx(attempt=2))
    assert rig.world.saved[-1]["progress_pct"] == 99
    assert out.result is not None and out.result["progress_pct"] == 100


def test_progress_pct_by_phase() -> None:
    p = job.CatalogImportProgress
    assert p().progress_pct() == 0  # the report phase
    assert p(phase="content", skus_total=0).progress_pct() == 0  # an empty catalog
    assert p(phase="content", skus_total=3, next_index=1).progress_pct() == 33
    assert p(phase="content", skus_total=3, next_index=3).progress_pct() == 99
    assert p(phase="done", skus_total=3, next_index=3).progress_pct() == 100
    assert p.saved({"op": "catalog_import", "progress_pct": 70}).progress_pct() == 0


# ---- an account Amazon refuses ----


class Refused(View):
    """An adapter whose reads the marketplace refuses for the account from the call `at` on."""

    def __init__(self, at: str) -> None:
        super().__init__(skus(3), states=["DONE"])
        self.at = at

    def _refuse(self, name: str) -> None:
        if name == self.at:
            raise PermissionDenied(failure(ErrorCode.ACCOUNT_PERMISSION_DENIED, "denied"))

    async def start_catalog_export(self) -> str:
        self._refuse("start")
        return await super().start_catalog_export()

    async def catalog_export_status(self, export_id: str) -> ExportStatus:
        self._refuse("status")
        return await super().catalog_export_status(export_id)

    async def read_catalog_export(self, document_id: str) -> CatalogExport:
        self._refuse("export")
        return await super().read_catalog_export(document_id)

    async def read_listings(self, skus: Any, *, budget: Any) -> ListingsBatch:
        self._refuse("read")
        return await super().read_listings(skus, budget=budget)


@pytest.mark.parametrize("at", ["open", "start", "status", "export", "read"])
async def test_a_refused_account_ends_the_import_with_the_wait(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, at: str
) -> None:
    """403: "wait up to 60 minutes before you retry the request" and "Don't reauthorize the
    application again during this period" (Amazon, Resolve common HTTP and authorization error
    codes)."""
    adapter = Refused(at)

    async def factory(_tenant: uuid.UUID, _account: uuid.UUID) -> Any:
        adapter._refuse("open")
        return adapter

    noted: list[uuid.UUID] = []

    async def note(_ctx: JobContext, account_id: uuid.UUID, marketplace: str) -> None:
        assert marketplace == "amazon"
        noted.append(account_id)

    monkeypatch.setattr(job, "note_refused_account", note)
    monkeypatch.setattr(job, "open_catalog_reader", catalog_readers.open_catalog_reader)
    catalog_readers.set_catalog_reader_factory(factory)
    before = dict(vars(rig.world.account))
    try:
        with pytest.raises(JobFailed) as caught:
            await job.run_catalog_import(ctx())
    finally:
        catalog_readers.set_catalog_reader_factory(None)
    report = caught.value.report
    assert report.error_code is ErrorCode.ACCOUNT_PERMISSION_DENIED and not report.retryable
    words = report.errors[0].message
    assert "wait 60 minutes" in words and "Manage Your Apps" in words
    assert caught.value.alert  # a person hears about it, as when the retries ran out
    assert dict(vars(rig.world.account)) == before
    # only a refusal of the very first call speaks of the account; the stored progress says which
    first = at in ("open", "start")
    assert noted == ([ACCOUNT] if first else [])
    kept = caught.value.result or {}
    assert (kept["report_id"] is None) is first
