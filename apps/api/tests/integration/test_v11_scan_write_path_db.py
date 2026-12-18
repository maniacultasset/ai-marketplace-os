"""Week 1 item 3, lane 1b (0046), against the real schema as app_rw: a scan stores the v1.1
summary columns, and every `agent_runs` row a job stores carries its cost tags.

- A stub scan stores Content Quality's band and the compliance section next to the report it
  came from; a request's category pack version is stored, and a reused copy (no cost, chained
  by `previous_scan_id`) stores the same; an `unavailable` scan stores NULLs.
- A scan's records carry `health_scan`, the snapshot's marketplace and its listing's product SKU,
  whatever the pipeline sent, and still no `product_id`; so do an untrusted report's salvaged
  records. A snapshot with no listing gives its `seller_sku`.
- A SKU read that fails inside the records-first transaction rolls back only its SAVEPOINT: the
  record is stored with `sku` NULL.
- A single generation's records carry `creation`; a bulk-draft batch's carry `bulk`.
- The repository stores the tags as given, and a value its CHECK would refuse as NULL.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import httpx
import pytest
from app.workers import health_seam

from . import factories as f
from .brand_support import Conn, agent_rows, record
from .bulk_draft_support import BATCH_URL, draft_on, imported, product_ids
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .health_support import enqueue_scan, live_snapshot, seed_defs, switch
from .imports_support import headers, imports_db
from .jobs_support import JobWorld, jobs_db
from .review_support import generated, run_job

__all__ = ["draft_on", "gen_world", "imports_db", "jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

SUMMARY_SQL = (
    "SELECT content_band, compliance_score, compliance_state, compliance_coverage,"
    " category_pack_version, report, status, previous_scan_id, cost_usd"
    " FROM health_scans WHERE id = %s"
)
PACK = 3  # a category pack version the builder is made to send (none is released yet)


def _summary(conn: Any, scan_id: uuid.UUID) -> dict[str, Any]:
    cur = conn.execute(SUMMARY_SQL, [scan_id])
    row = cur.fetchone()
    assert row is not None
    names = [d.name for d in cur.description or ()]
    return dict(zip(names, row, strict=True))


def _dec(value: Any, places: str) -> Decimal | None:
    """The report's number as its numeric column stores it (PostgreSQL rounds half away from
    zero; every value here is non-negative)."""
    if value is None:
        return None
    return Decimal(str(value)).quantize(Decimal(places), rounding=ROUND_HALF_UP)


def _product_sku(conn: Any, listing_id: uuid.UUID) -> str:
    row = conn.execute(
        "SELECT p.sku FROM listings l JOIN products p ON p.id = l.product_id AND"
        " p.tenant_id = l.tenant_id WHERE l.id = %s",
        [listing_id],
    ).fetchone()
    assert row is not None
    return str(row[0])


def _with_pack(monkeypatch: pytest.MonkeyPatch, pack: int = PACK) -> None:
    """The snapshot builder sends `pack` as the listing's category pack version."""
    from app.services.listing_health import inputs
    from app.services.listing_health.builder import build_health_listing as real

    def packed(*args: Any, **kwargs: Any) -> Any:
        health, ref = real(*args, **kwargs)
        return health.model_copy(update={"category_pack_version": pack}), ref

    monkeypatch.setattr(inputs, "build_health_listing", packed)


def _listing_product(conn: Any, listing_id: uuid.UUID) -> uuid.UUID:
    row = conn.execute("SELECT product_id FROM listings WHERE id = %s", [listing_id]).fetchone()
    assert row is not None
    return uuid.UUID(str(row[0]))


def _tags(conn: Any, job_id: uuid.UUID) -> list[tuple[Any, ...]]:
    return list(
        conn.execute(
            "SELECT marketplace, feature, sku, product_id FROM agent_runs WHERE job_id = %s",
            [job_id],
        ).fetchall()
    )


# ---- the scan summary ----


async def test_a_scan_stores_the_v11_summary_columns(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch)
    category = seed_defs(jobs_db.conn)
    _listing, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    job, scan_id = await enqueue_scan(jobs_db.tenant("acme"), snapshot=snapshot)
    await run_job(job)
    row = _summary(jobs_db.conn, scan_id)
    assert row["status"] == "succeeded"
    report = row["report"]
    section = report["compliance_status"]
    assert row["content_band"] == report["content_quality"]["band"]
    assert row["compliance_state"] == section["state"]
    assert row["compliance_coverage"] == _dec(section["coverage"], "0.0001")  # numeric(5, 4)
    assert row["compliance_score"] == _dec(section.get("score"), "0.01")  # numeric(5, 2)
    # no category pack is released yet: the builder sends none, so none is stored
    assert row["category_pack_version"] is None


async def test_w3c14_a_released_fixture_pack_is_recorded_on_the_scan(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3C-14: the builder reads the shipped pack index (none released today, above); with a
    fixture index releasing v3 of the listing's category, the scan sends and stores 3."""
    from tests.unit.test_health_pack_version import released

    switch(monkeypatch)
    category = seed_defs(jobs_db.conn)
    released(monkeypatch, category)
    _listing, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    job, scan_id = await enqueue_scan(jobs_db.tenant("acme"), snapshot=snapshot)
    await run_job(job)
    row = _summary(jobs_db.conn, scan_id)
    assert row["status"] == "succeeded" and row["category_pack_version"] == 3


async def test_w3c15_a_released_pack_ends_reuse_for_its_category_only(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3C-15 (Q17): the pack version is in the input digest. A scan stored with no pack is
    reused while its category has none (another category's release changes nothing); once its
    own category has a released pack the next scan is a new one, and that one is reused."""
    from tests.unit.test_health_pack_version import released

    switch(monkeypatch)
    category = seed_defs(jobs_db.conn)
    tenant = jobs_db.tenant("acme")
    _listing, snapshot = live_snapshot(jobs_db.conn, tenant, category=category)

    async def scan() -> dict[str, Any]:
        job, scan_id = await enqueue_scan(tenant, snapshot=snapshot)
        await run_job(job)
        row = _summary(jobs_db.conn, scan_id)
        assert row["status"] == "succeeded"
        return {"id": scan_id, **row}

    first = await scan()
    released(monkeypatch, f"{category}_other")
    second = await scan()
    assert second["previous_scan_id"] == first["id"]  # reused: no new digest, no paid call
    assert second["cost_usd"] == Decimal("0") and second["category_pack_version"] is None
    released(monkeypatch, category)
    third = await scan()
    assert third["previous_scan_id"] is None and third["category_pack_version"] == 3
    fourth = await scan()
    assert fourth["previous_scan_id"] == third["id"] and fourth["category_pack_version"] == 3


async def test_a_reused_scan_stores_the_same_summary(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request's pack version is stored, and the reuse path (`copy_reused`, no seam call, no
    cost, chained by `previous_scan_id`) stores the source's summary and pack version."""
    switch(monkeypatch)
    _with_pack(monkeypatch)
    category = seed_defs(jobs_db.conn)
    _listing, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    first_job, first = await enqueue_scan(jobs_db.tenant("acme"), snapshot=snapshot)
    await run_job(first_job)
    second_job, second = await enqueue_scan(jobs_db.tenant("acme"), snapshot=snapshot)
    await run_job(second_job)
    one, two = _summary(jobs_db.conn, first), _summary(jobs_db.conn, second)
    assert one["status"] == "succeeded" and one["category_pack_version"] == PACK
    assert two["status"] == "succeeded"
    assert (two["previous_scan_id"], two["cost_usd"]) == (first, Decimal("0"))  # reused
    keys = ("content_band", "compliance_score", "compliance_state", "compliance_coverage",
            "category_pack_version")  # fmt: skip
    assert {k: two[k] for k in keys} == {k: one[k] for k in keys}
    assert two["category_pack_version"] == PACK


async def test_an_unavailable_scan_stores_null_summary_columns(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch, "off")
    category = seed_defs(jobs_db.conn)
    _listing, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    job, scan_id = await enqueue_scan(jobs_db.tenant("acme"), snapshot=snapshot)
    await run_job(job)
    row = _summary(jobs_db.conn, scan_id)
    assert row["status"] == "unavailable"
    assert (
        row["content_band"],
        row["compliance_score"],
        row["compliance_state"],
        row["compliance_coverage"],
        row["category_pack_version"],
    ) == (None, None, None, None, None)


# ---- the run tags ----


async def test_a_scan_record_carries_the_scan_tags(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mkos_schemas.agent import AgentRunRecord

    switch(monkeypatch)
    real = health_seam.call_evaluate_listing

    async def with_a_record(request: Any, credentials: Any) -> Any:
        report = await real(request, credentials)
        assert report is not None
        now = datetime.now(UTC)
        sent = AgentRunRecord(
            id=uuid.uuid4(),
            tenant_id=request.tenant_id,
            request_id=request.request_id,
            agent_name="health",
            trigger="evaluate",
            model_used="stub-judge",
            status="completed",
            started_at=now,
            created_at=now,
            # what the pipeline says is never stored: the backend overwrites all three, and
            # a scan stores no `product_id`
            product_id=product_id,
            marketplace="flipkart",
            feature="bulk",
            sku="PIPELINE-SKU",
        )
        return report.model_copy(update={"agent_runs": [sent]})

    monkeypatch.setattr(health_seam, "call_evaluate_listing", with_a_record)
    category = seed_defs(jobs_db.conn)
    listing, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    product_id = _listing_product(jobs_db.conn, listing)
    job, scan_id = await enqueue_scan(jobs_db.tenant("acme"), snapshot=snapshot)
    await run_job(job)
    assert _summary(jobs_db.conn, scan_id)["status"] == "succeeded"
    assert _tags(jobs_db.conn, job) == [
        ("amazon", "health_scan", _product_sku(jobs_db.conn, listing), None)
    ]


async def test_a_salvaged_record_carries_the_scan_tags(
    jobs_db: JobWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An untrusted report (another snapshot's ref) fails the scan, but its valid record is kept
    (invariant 7) with the tags read before the seam call."""
    from mkos_schemas.agent import AgentRunRecord

    switch(monkeypatch)
    real = health_seam.call_evaluate_listing

    async def untrusted(request: Any, credentials: Any) -> Any:
        report = await real(request, credentials)
        assert report is not None
        now = datetime.now(UTC)
        sent = AgentRunRecord(
            id=uuid.uuid4(),
            tenant_id=request.tenant_id,
            request_id=request.request_id,
            agent_name="health",
            trigger="evaluate",
            model_used="stub-judge",
            status="completed",
            started_at=now,
            created_at=now,
            feature="bulk",
        )
        ref = report.listing_ref.model_copy(update={"snapshot_id": uuid.uuid4()})
        return report.model_copy(update={"listing_ref": ref, "agent_runs": [sent]})

    monkeypatch.setattr(health_seam, "call_evaluate_listing", untrusted)
    category = seed_defs(jobs_db.conn)
    listing, snapshot = live_snapshot(jobs_db.conn, jobs_db.tenant("acme"), category=category)
    job, scan_id = await enqueue_scan(jobs_db.tenant("acme"), snapshot=snapshot)
    await run_job(job)
    assert _summary(jobs_db.conn, scan_id)["status"] == "failed"
    assert _tags(jobs_db.conn, job) == [
        ("amazon", "health_scan", _product_sku(jobs_db.conn, listing), None)
    ]


async def test_a_snapshot_with_no_listing_gives_its_seller_sku(jobs_db: JobWorld) -> None:
    from app.repositories.uow import tenant_uow
    from app.services.run_tagging import scan_sku

    tenant = jobs_db.tenant("acme")
    account = f.marketplace_account(jobs_db.conn, tenant)
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account, seller_sku="SELLER-9")
    async with tenant_uow(tenant) as uow:
        assert await scan_sku(uow, listing_id=None, snapshot_id=snapshot) == "SELLER-9"


async def test_a_failed_sku_read_keeps_the_record(
    products_world: Any, auth_db: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SKU read fails in the database (the transaction would be aborted without the
    SAVEPOINT); the record is inserted in the same transaction, with `sku` NULL."""
    from app.repositories.products import ProductRepository
    from app.repositories.uow import tenant_uow
    from app.services.run_tagging import tag_records
    from sqlalchemy import text

    async def refused(self: Any, _product_id: uuid.UUID) -> Any:
        await self.db.execute(text("SELECT 1 / 0"))

    acme = products_world.tenant("acme")
    product = f.product(auth_db, acme)
    sent = record(acme, product_id=product)
    monkeypatch.setattr(ProductRepository, "get_by_id", refused)
    async with tenant_uow(acme) as uow:
        for each in await tag_records(uow, [sent], feature="creation", marketplace="amazon"):
            await uow.agent_runs.insert(each)
    (row,) = agent_rows(auth_db, acme)
    assert row["id"] == sent.id
    assert (row["marketplace"], row["feature"], row["sku"]) == ("amazon", "creation", None)


async def test_a_generation_record_carries_creation(gen_world: GenWorld) -> None:
    made = await generated(gen_world)
    rows = _tags(gen_world.conn, made.job_id)
    assert rows, "the stub generation stores its records"
    sku = _product_sku(gen_world.conn, made.listing_id)
    assert {(m, f, s) for m, f, s, _p in rows} == {("amazon", "creation", sku)}


@pytest.fixture
def _stub_pipeline(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from .generation_support import no_model_keys

    with no_model_keys(monkeypatch):
        yield


async def _run(job_id: uuid.UUID) -> None:
    from app.workers import wrapper
    from app.workers.errors import RetryLater
    from app.workers.tasks import register_bodies

    register_bodies()
    with contextlib.suppress(RetryLater):
        await wrapper.run_job(str(job_id))


async def test_a_bulk_draft_record_carries_bulk(
    imports_db: JobWorld, api: httpx.AsyncClient, draft_on: None, _stub_pipeline: None
) -> None:
    ids = product_ids(imports_db, await imported(imports_db, api, n=1))
    response = await api.post(
        BATCH_URL,
        headers=headers(imports_db),
        json={"product_ids": [str(i) for i in ids], "marketplaces": ["amazon"]},
    )
    assert response.status_code == 202, response.text
    batch_id = uuid.UUID(response.json()["batch_id"])
    await _run(uuid.UUID(response.json()["job_id"]))
    jobs = imports_db.conn.execute(
        "SELECT id, listing_id FROM job_runs WHERE batch_id = %s AND kind = 'listing_generate'",
        [batch_id],
    ).fetchall()
    assert len(jobs) == 1
    job_id, listing_id = jobs[0]
    await _run(job_id)
    rows = _tags(imports_db.conn, job_id)
    assert rows, "the stub generation stores its records"
    sku = _product_sku(imports_db.conn, listing_id)
    assert {(m, f, s) for m, f, s, _p in rows} == {("amazon", "bulk", sku)}


async def test_the_repository_stores_the_tags(products_world: Any, auth_db: Conn) -> None:
    from app.services.telemetry import record_agent_run

    acme = products_world.tenant("acme")
    await record_agent_run(record(acme, marketplace="nykaa", feature="creation", sku="x" * 200))
    (row,) = agent_rows(auth_db)
    assert (row["marketplace"], row["feature"], row["sku"]) == ("nykaa", "creation", "x" * 200)


async def test_a_tag_its_check_refuses_is_stored_as_null(
    products_world: Any, auth_db: Conn
) -> None:
    from app.services.telemetry import record_agent_run

    acme = products_world.tenant("acme")
    # `model_copy` skips validation: the row normalises, so the paid call's row is never lost
    bad = record(acme).model_copy(
        update={"marketplace": "ebay", "feature": "Not-A-Feature", "sku": "y" * 201}
    )
    await record_agent_run(bad)
    (row,) = agent_rows(auth_db)
    assert (row["marketplace"], row["feature"], row["sku"]) == (None, None, None)
