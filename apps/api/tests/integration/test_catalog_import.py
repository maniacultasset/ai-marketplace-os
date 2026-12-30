"""v2-1 T26 (AC8; B7, B9, D9) [DB]: the catalog import through the real job wrapper, as app_rw,
with an in-process catalog reader (`set_catalog_reader_factory`).

A 45-SKU catalog (one SKU on a Kuinn listing, one missing) stores 44 rows, origin
`catalog_import`, the Kuinn row's `listing_id` set and the others NULL; a kill after batch 2
resumes at `next_index` with one createReport in all; a retry keeps `result_json`; a report
that never finishes ends after its attempts with one createReport; an over-the-cap row is
counted `failed` and the batch's other rows commit; the job writes its own tenant's rows only."""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from app.adapters.base import MarketplaceUnavailable, PermissionDenied, marketplace_failure
from app.adapters.snapshots import (
    CatalogExport,
    CatalogRow,
    ExportStatus,
    ListingsBatch,
    ReadBudget,
    SnapshotRead,
)
from app.repositories.jobs import EnqueueSpec
from app.repositories.uow import tenant_uow
from app.workers import catalog_readers
from app.workers.errors import RetryLater
from app.workers.policy import lock_for
from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db
from .review_support import run_job

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


async def _attempt(job: uuid.UUID) -> None:
    """One attempt of the job; a retry the wrapper schedules (`RetryLater`, the job released back
    to `queued`) is the expected outcome of a retryable failure here, not a test failure."""
    with contextlib.suppress(RetryLater):
        await run_job(job)


def snap(sku: str, **over: Any) -> SnapshotRead:
    values: dict[str, Any] = {
        "seller_sku": sku,
        "asin": "B0" + uuid.uuid5(uuid.NAMESPACE_DNS, sku).hex[:8].upper(),
        "product_type": "SHIRT",
        "statuses": ("BUYABLE", "DISCOVERABLE"),
        "suppressed": False,
        "suppressed_signal": None,
        "attributes": {"item_name": [{"value": f"Shirt {sku}"}]},
        "issues": [],
        "offers": [],
        "price": Decimal("499.00"),
        "content": {"title": f"Shirt {sku}"},
        "digest_basis": {"title": f"Shirt {sku}"},
        **over,
    }
    return SnapshotRead(**values)


class Reader:
    """A `CatalogReader` over a scripted catalog, counting every call."""

    def __init__(
        self,
        skus: list[str],
        *,
        states: list[str] | None = None,
        missing: set[str] | None = None,
        fail_batches: set[int] | None = None,
        oversize: set[str] | None = None,
    ) -> None:
        self.skus = skus
        self.states = states or ["DONE"]
        self.missing = missing or set()
        self.fail_batches = fail_batches or set()
        self.oversize = oversize or set()
        self.calls: list[str] = []
        self.batches = 0

    async def start_catalog_export(self) -> str:
        self.calls.append("start")
        return "50123"

    async def catalog_export_status(self, export_id: str) -> ExportStatus:
        self.calls.append("status")
        state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if state == "DONE":
            return ExportStatus(state="done", document_id="amzn1.doc.1")
        return ExportStatus(state="cancelled" if state == "CANCELLED" else "pending")

    async def read_catalog_export(self, document_id: str) -> CatalogExport:
        self.calls.append("export")
        return CatalogExport(rows=[CatalogRow(s, None, "Active", None, None) for s in self.skus])

    async def read_listings(self, skus: Any, *, budget: ReadBudget) -> ListingsBatch:
        self.calls.append("read")
        self.batches += 1
        if self.batches in self.fail_batches:
            raise MarketplaceUnavailable(
                marketplace_failure("amazon", ErrorCode.MARKETPLACE_UNAVAILABLE, "down")
            )
        big = {"pad": "x" * (1024 * 1024 + 10)}  # past the column CHECK, bypassing the cap
        found = [
            snap(s, attributes=big) if s in self.oversize else snap(s)
            for s in skus
            if s not in self.missing
        ]
        return ListingsBatch(
            snapshots=found, missing=[s for s in skus if s in self.missing], skipped={}
        )

    async def aclose(self) -> None:
        self.calls.append("close")


@pytest.fixture
def import_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    monkeypatch.setenv("CATALOG_IMPORT_ENABLED", "on")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def no_poll_wait(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    from app.workers import catalog_import

    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        catalog_import_clock["mono"] += seconds

    catalog_import_clock: dict[str, float] = {"mono": 0.0}
    monkeypatch.setattr(catalog_import, "_sleep", sleep)
    monkeypatch.setattr(catalog_import, "_monotonic", lambda: catalog_import_clock["mono"])
    return slept


def use(reader: Reader) -> Reader:
    async def factory(tenant_id: uuid.UUID, account_id: uuid.UUID) -> Any:
        return reader

    catalog_readers.set_catalog_reader_factory(factory)
    return reader


@pytest.fixture(autouse=True)
def _reset_factory() -> Iterator[None]:
    yield
    catalog_readers.set_catalog_reader_factory(None)


async def enqueue(tenant: uuid.UUID, account: uuid.UUID) -> uuid.UUID:
    async with tenant_uow(tenant) as uow:
        made = await uow.job_runs.enqueue(
            EnqueueSpec(
                kind=JobKind.BULK_IMPORT,
                entity_type="catalog_import",
                entity_id=account,
                created_by=None,
                payload={"op": "catalog_import", "marketplace_account_id": str(account)},
                lock=lock_for(JobKind.BULK_IMPORT, "catalog_import", tenant),
            )
        )
    return made.job.id


def job_row(jw: JobWorld, job: uuid.UUID) -> dict[str, Any]:
    row = jw.conn.execute(
        "SELECT status, error_code, result_json, attempt FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert row is not None
    return dict(zip(("status", "error_code", "result", "attempt"), row, strict=True))


def rows(jw: JobWorld, account: uuid.UUID) -> list[tuple[Any, ...]]:
    return jw.conn.execute(
        "SELECT seller_sku, listing_id, origin, tenant_id FROM listing_snapshots"
        " WHERE marketplace_account_id = %s ORDER BY seller_sku",
        [account],
    ).fetchall()


def skus(n: int) -> list[str]:
    return [f"CAT-{i:03d}" for i in range(n)]


async def test_45_skus_store_44_rows_with_the_kuinn_listing_id(
    jobs_db: JobWorld, import_on: None, no_poll_wait: list[float]
) -> None:
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(jobs_db.conn, tenant)
    product = f.product(jobs_db.conn, tenant, sku="CAT-007")
    listing = f.listing(jobs_db.conn, tenant, product, marketplace_account_id=account)
    f.listing_item(jobs_db.conn, tenant, listing, product)
    reader = use(Reader(skus(45), states=["IN_QUEUE", "DONE"], missing={"CAT-030"}))
    job = await enqueue(tenant, account)
    await run_job(job)
    found = job_row(jobs_db, job)
    assert found["status"] == "succeeded", found
    assert found["result"]["skus_done"] == 44 and found["result"]["phase"] == "done"
    stored = rows(jobs_db, account)
    assert len(stored) == 44
    assert {r[2] for r in stored} == {"catalog_import"}
    by_sku = {r[0]: r[1] for r in stored}
    assert by_sku["CAT-007"] == listing
    assert all(v is None for k, v in by_sku.items() if k != "CAT-007")
    assert reader.calls.count("start") == 1 and reader.calls[-1] == "close"


async def test_a_cancelled_report_ends_with_no_listings_and_keeps_the_last_read(
    jobs_db: JobWorld, import_on: None, no_poll_wait: list[float]
) -> None:
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(jobs_db.conn, tenant)
    use(Reader(skus(3)))
    await run_job(await enqueue(tenant, account))
    reader = use(Reader([], states=["IN_QUEUE", "CANCELLED"]))
    job = await enqueue(tenant, account)
    await run_job(job)
    found = job_row(jobs_db, job)
    assert (found["status"], found["error_code"]) == ("succeeded", None), found
    assert (found["result"]["phase"], found["result"]["skus_total"]) == ("done", 0)
    assert "export" not in reader.calls and "read" not in reader.calls
    assert len(rows(jobs_db, account)) == 3


async def test_a_kill_after_batch_2_resumes_at_next_index_with_one_report(
    jobs_db: JobWorld, import_on: None, no_poll_wait: list[float]
) -> None:
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(jobs_db.conn, tenant)
    reader = use(Reader(skus(45), fail_batches={3}))
    job = await enqueue(tenant, account)
    await _attempt(job)
    between = job_row(jobs_db, job)
    # a retry leaves result_json in place, so the next attempt resumes from it
    assert between["status"] == "queued", between
    assert between["result"]["next_index"] == 40 and between["result"]["report_id"] == "50123"
    assert len(rows(jobs_db, account)) == 40
    await run_job(job)
    found = job_row(jobs_db, job)
    assert found["status"] == "succeeded", found
    assert len(rows(jobs_db, account)) == 45
    assert reader.calls.count("start") == 1


async def test_a_report_in_amazons_other_forms_is_imported(
    jobs_db: JobWorld, import_on: None, no_poll_wait: list[float]
) -> None:
    """The Amazon reader over the fake: an id with letters, a Windows-1252 file, rows whose empty
    end is cut and a line no row can be made of. The id is saved and polled by a second attempt."""
    from app.adapters.amazon.adapter import AmazonAdapter
    from app.adapters.error_map import ErrorMapper
    from tests.adapters.amazon_support import spapi_client
    from tests.support.fake_marketplace import FakeConfig, build_fake

    report_id = "GET_FBA_FULFILLMENT_REMOVAL_SHIPMENT_DETAIL_DATA_IN_report_01_DONE"
    listings = {
        "rows": [
            {"sku": "CAT-1", "asin": "B0AAAAAAA1", "price": "499.0000", "item_name": "Caf\u00e9"},
            {"sku": "CAT-2", "asin": "", "price": "", "status": ""},
            {"sku": "", "asin": "", "price": "", "status": ""},
        ],
        "coding": "cp1252",
        "content_type": "text/plain;charset=Cp1252",
        "cut_empty": True,
    }
    app = build_fake(FakeConfig(report_doc_base="https://reports.fake.amazonaws.com"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fake.test"
    ) as control:
        body = {
            "spapi_report": {"states": ["IN_PROGRESS"], "id": report_id},
            "spapi_catalog_listings": listings,
        }
        assert (await control.post("/__control", json=body)).status_code == 200

    async def public(host: str) -> list[str]:
        return ["52.95.1.1"]

    async def factory(tenant_id: uuid.UUID, account_id: uuid.UUID) -> Any:
        return AmazonAdapter(
            spapi_client(app),
            ErrorMapper(()),
            report_transport=httpx.ASGITransport(app),
            report_resolver=public,
        )

    catalog_readers.set_catalog_reader_factory(factory)
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(jobs_db.conn, tenant)
    job = await enqueue(tenant, account)
    await _attempt(job)
    between = job_row(jobs_db, job)
    assert between["status"] == "queued" and between["result"]["report_id"] == report_id, between
    app.state.fake.reports[report_id]["states"] = ["DONE"]
    await run_job(job)
    found = job_row(jobs_db, job)
    assert found["status"] == "succeeded", found
    assert [r[0] for r in rows(jobs_db, account)] == ["CAT-1", "CAT-2"]
    assert (found["result"]["skus_total"], found["result"]["skus_skipped"]) == (2, 1)
    created = [c for c in app.state.fake.calls if c["path"] == "/reports/2021-06-30/reports"]
    assert len(created) == 1


async def test_a_report_that_never_finishes_ends_with_one_create(
    jobs_db: JobWorld, import_on: None, no_poll_wait: list[float]
) -> None:
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(jobs_db.conn, tenant)
    reader = use(Reader(skus(5), states=["IN_PROGRESS"]))
    job = await enqueue(tenant, account)
    for _ in range(3):
        await _attempt(job)
    found = job_row(jobs_db, job)
    # the wrapper dead-letters a retryable failure on its last attempt as `RETRY_EXHAUSTED`,
    # its report naming the failure it retried
    assert (found["status"], found["error_code"]) == ("dead_letter", "RETRY_EXHAUSTED"), found
    report = jobs_db.conn.execute(
        "SELECT error_report_json::text FROM job_runs WHERE id = %s", [job]
    ).fetchone()
    assert report is not None and "MARKETPLACE_UNAVAILABLE" in report[0], report
    assert reader.calls.count("start") == 1
    assert rows(jobs_db, account) == []


async def test_a_refused_account_fails_the_import_and_stays_connected(
    jobs_db: JobWorld, import_on: None, no_poll_wait: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import wrapper

    alerts: list[tuple[Any, ...]] = []

    async def told(tenant: uuid.UUID, job: uuid.UUID, kind: str, code: str | None) -> None:
        alerts.append((job, kind, code))

    monkeypatch.setattr(wrapper, "alert_dead_letter", told)
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(jobs_db.conn, tenant)
    before = jobs_db.conn.execute(
        "SELECT to_jsonb(a) FROM marketplace_accounts a WHERE id = %s", [account]
    ).fetchone()
    reader = Reader(skus(5))

    async def refused() -> str:
        raise PermissionDenied(
            marketplace_failure("amazon", ErrorCode.ACCOUNT_PERMISSION_DENIED, "denied")
        )

    monkeypatch.setattr(reader, "start_catalog_export", refused)
    use(reader)
    job = await enqueue(tenant, account)
    await _attempt(job)
    found = job_row(jobs_db, job)
    assert (found["status"], found["error_code"]) == ("failed", "ACCOUNT_PERMISSION_DENIED")
    assert alerts == [(job, "bulk_import", "ACCOUNT_PERMISSION_DENIED")]
    assert (
        before
        == jobs_db.conn.execute(
            "SELECT to_jsonb(a) FROM marketplace_accounts a WHERE id = %s", [account]
        ).fetchone()
    )
    assert jobs_db.conn.execute("SELECT count(*) FROM human_tasks").fetchone() == (0,)


async def test_an_over_the_cap_row_fails_alone_and_the_batch_commits(
    jobs_db: JobWorld, import_on: None, no_poll_wait: list[float]
) -> None:
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(jobs_db.conn, tenant)
    use(Reader(skus(20), oversize={"CAT-005"}))
    job = await enqueue(tenant, account)
    await run_job(job)
    found = job_row(jobs_db, job)
    assert found["status"] == "succeeded", found
    assert found["result"]["next_index"] == 20
    stored = rows(jobs_db, account)
    assert len(stored) == 19 and "CAT-005" not in {r[0] for r in stored}


async def test_the_job_writes_only_its_tenants_rows(
    jobs_db: JobWorld, import_on: None, no_poll_wait: list[float]
) -> None:
    acme, bharat = jobs_db.tenant("acme"), jobs_db.tenant("bharat")
    account = f.marketplace_account(jobs_db.conn, acme)
    # bharat sells the same SKU on its own listing: never matched to acme's import
    other_account = f.marketplace_account(jobs_db.conn, bharat)
    product = f.product(jobs_db.conn, bharat, sku="CAT-001")
    listing = f.listing(jobs_db.conn, bharat, product, marketplace_account_id=other_account)
    f.listing_item(jobs_db.conn, bharat, listing, product)
    use(Reader(skus(3)))
    job = await enqueue(acme, account)
    await run_job(job)
    stored = rows(jobs_db, account)
    assert {r[3] for r in stored} == {acme}
    assert all(r[1] is None for r in stored)
    assert rows(jobs_db, other_account) == []


async def test_switch_off_runs_nothing(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch, no_poll_wait: list[float]
) -> None:
    from app.core.config import get_settings

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    monkeypatch.setenv("CATALOG_IMPORT_ENABLED", "off")
    get_settings.cache_clear()
    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(jobs_db.conn, tenant)
    reader = use(Reader(skus(3)))
    job = await enqueue(tenant, account)
    await run_job(job)
    get_settings.cache_clear()
    found = job_row(jobs_db, job)
    assert found["status"] == "succeeded" and found["result"]["stopped"] == "switch_off"
    assert reader.calls == [] and rows(jobs_db, account) == []
