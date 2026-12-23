"""Week 1 v1.1 item 5: the `batch_items` row moves against the real 0046 schema, as app_rw.

Each move is a fenced UPDATE that names the state it leaves (a lost race changes nothing), the
0046 CHECKs hold after every move, `drafted` is never left, a chunked insert passes the
parameter limit, and another tenant sees and moves nothing."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from app.repositories.batch_items import INSERT_CHUNK, BatchItemRepository
from app.repositories.uow import tenant_uow

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, insert_job, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]
NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)


def setup(jw: JobWorld, n: int = 2) -> tuple[uuid.UUID, uuid.UUID, list[uuid.UUID]]:
    tenant = jw.tenant("acme")
    batch = f.batch(jw.conn, tenant, kind="generate", item_count=n)
    products = [f.product(jw.conn, tenant) for _ in range(n)]
    return tenant, batch, products


def generate_job(
    jw: JobWorld, tenant: uuid.UUID, batch: uuid.UUID, listing: uuid.UUID
) -> uuid.UUID:
    return insert_job(
        jw.conn,
        tenant,
        kind="listing_generate",
        entity_type="listing",
        entity_id=listing,
        listing_id=listing,
        batch_id=batch,
    )


async def test_claim_finish_and_the_fences(jobs_db: JobWorld) -> None:
    tenant, batch, products = setup(jobs_db)
    listing = f.listing(jobs_db.conn, tenant, products[0])
    job = generate_job(jobs_db, tenant, batch, listing)
    other_job = uuid.uuid4()
    async with tenant_uow(tenant) as uow:
        items = BatchItemRepository(uow.session, tenant)
        await items.add_many(batch, [(n, p, "amazon") for n, p in enumerate(products)])
        first, second = await items.for_batch(batch)
        assert await items.claim(first.id, job, listing)
        assert not await items.claim(first.id, job, listing)  # no longer queued
        assert (await items.for_job(job, batch)) is not None
        assert await items.for_job(job, uuid.uuid4()) is None  # another batch's lookup
        assert not await items.finish(first.id, other_job, state="drafted", now=NOW,
                                      cost_usd=Decimal(0))  # fmt: skip
        assert await items.finish(first.id, job, state="drafted", now=NOW,
                                  cost_usd=Decimal("0.0042"))  # fmt: skip
        assert not await items.finish(first.id, job, state="failed", now=NOW,
                                      cost_usd=Decimal(0), error_code="TIMEOUT")  # fmt: skip
        assert not await items.claim(first.id, job, listing)  # drafted is never left
        assert await items.skip(second.id, "busy", NOW)
        assert await items.requeue_failed(batch) == 0
    row = jobs_db.conn.execute(
        "SELECT state, attempts, cost_usd, finished_at IS NOT NULL FROM batch_items "
        "WHERE id = %s",
        [first.id],
    ).fetchone()
    assert row == ("drafted", 1, Decimal("0.004200"), True)


async def test_retry_park_requeue_and_counts(jobs_db: JobWorld) -> None:
    tenant, batch, products = setup(jobs_db, 3)
    listings = [f.listing(jobs_db.conn, tenant, p) for p in products]
    jobs = [generate_job(jobs_db, tenant, batch, lst) for lst in listings]
    async with tenant_uow(tenant) as uow:
        items = BatchItemRepository(uow.session, tenant)
        await items.add_many(batch, [(n, p, "amazon") for n, p in enumerate(products)])
        a, b, c = await items.for_batch(batch)
        for row, job, lst in zip((a, b, c), jobs, listings, strict=True):
            assert await items.claim(row.id, job, lst)
        later = datetime.now(UTC) + timedelta(minutes=5)
        assert await items.finish(a.id, jobs[0], state="queued", now=NOW, cost_usd=Decimal(0),
                                  error_code="TIMEOUT", retryable=True, message="x",
                                  next_attempt_at=later)  # fmt: skip
        assert await items.finish(b.id, jobs[1], state="failed", now=NOW, cost_usd=Decimal("0.1"),
                                  error_code="GENERATION_FAILED", retryable=False,
                                  message="Drafting failed.")  # fmt: skip
        assert await items.due(batch, datetime.now(UTC)) == []  # a's retry is not due yet
        counts = await items.counts(batch)
        assert counts.by_state == {"queued": 1, "drafting": 1, "drafted": 0, "failed": 1,
                                   "skipped": 0}  # fmt: skip
        assert counts.retry_pending and counts.cost_usd == Decimal("0.1")
        assert await items.park(batch) == 1
        assert not (await items.counts(batch)).retry_pending
        assert [r.id for r in await items.due(batch, datetime.now(UTC))] == [a.id]
        assert await items.requeue_failed(batch) == 1
        failed = await items.failed_rows(batch)
        assert failed == []
        assert await items.job_cost(jobs[2]) == Decimal(0)


async def test_failed_rows_carry_the_sku_and_page_by_position(jobs_db: JobWorld) -> None:
    tenant, batch, products = setup(jobs_db, 3)
    for n, product in enumerate(products):
        f.batch_item(
            jobs_db.conn, tenant, batch, product, position=n, state="failed",
            error_code="GENERATION_FAILED", retryable=False, attempts=1, finished_at=NOW,
        )  # fmt: skip
    async with tenant_uow(tenant) as uow:
        items = BatchItemRepository(uow.session, tenant)
        page = await items.failed_rows(batch, after=0, limit=1)
        assert [(r.position, sku is not None) for r, sku in page] == [(1, True)]
        assert await items.position_of(batch, page[0][0].id) == 1
    other = jobs_db.tenant("bharat")
    async with tenant_uow(other) as uow:
        items = BatchItemRepository(uow.session, other)
        assert await items.failed_rows(batch) == []
        assert not await items.has_items(batch)
        assert await items.requeue_failed(batch) == 0


async def test_drafted_blocked_counts_this_tenants_rows_only(jobs_db: JobWorld) -> None:
    tenant, batch, products = setup(jobs_db)
    for n, (product, columns) in enumerate(
        zip(
            products, ({"status": "blocked", "status_reason": "validation_errors"}, {}), strict=True
        )
    ):
        listing = f.listing(jobs_db.conn, tenant, product, **columns)
        f.batch_item(
            jobs_db.conn, tenant, batch, product, position=n, state="drafted", attempts=1,
            listing_id=listing, finished_at=NOW,
        )  # fmt: skip
    async with tenant_uow(tenant) as uow:
        items = BatchItemRepository(uow.session, tenant)
        assert await items.drafted_blocked(batch) == 1
        assert await items.drafted_blocked(uuid.uuid4()) == 0
    other = jobs_db.tenant("bharat")
    async with tenant_uow(other) as uow:
        assert await BatchItemRepository(uow.session, other).drafted_blocked(batch) == 0


async def test_a_large_insert_is_chunked_and_idempotent(jobs_db: JobWorld) -> None:
    tenant = jobs_db.tenant("acme")
    n = INSERT_CHUNK + 5
    batch = f.batch(jobs_db.conn, tenant, kind="generate", item_count=n)
    products = [f.product(jobs_db.conn, tenant) for _ in range(n)]
    extra = f.product(jobs_db.conn, tenant)
    async with tenant_uow(tenant) as uow:
        items = BatchItemRepository(uow.session, tenant)
        rows = [(pos, p, "amazon") for pos, p in enumerate(products)]
        assert await items.add_many(batch, rows) == n
        assert await items.add_many(batch, rows) == 0
        # a shifted expansion (another product at position 0) conflicts on the position: ignored
        assert await items.add_many(batch, [(0, extra, "amazon")]) == 0
        assert (await items.counts(batch)).total == n


async def test_skipped_inserts_and_the_reconcile_and_adopt_reads(jobs_db: JobWorld) -> None:
    """The review-fix reads against the real schema: an archived item is written `skipped` (the
    0046 CHECKs pass), the skip counts, the drafting rows' jobs, and the adopt's batch-only
    job read (a generation of another origin on the same listing is never taken)."""
    tenant, batch, products = setup(jobs_db, 3)
    listing = f.listing(jobs_db.conn, tenant, products[0])
    other_origin = insert_job(
        jobs_db.conn, tenant, kind="listing_generate", entity_type="listing",
        entity_id=listing, listing_id=listing, status="cancelled", finished_at=NOW,
    )  # fmt: skip
    job = generate_job(jobs_db, tenant, batch, listing)
    async with tenant_uow(tenant) as uow:
        items = BatchItemRepository(uow.session, tenant)
        assert await items.add_many(batch, [(0, products[0], "amazon"), (1, products[1], "amazon")])
        assert (
            await items.add_many(
                batch, [(2, products[2], "amazon")], skip_reason="archived", now=NOW
            )
            == 1
        )
        assert await items.skip_counts(batch) == {"archived": 1}
        first, _second, archived = await items.for_batch(batch)
        assert (archived.state, archived.skip_reason) == ("skipped", "archived")
        assert archived.finished_at is not None
        assert await items.batch_job_for(batch, listing) == job
        assert await items.batch_job_for(uuid.uuid4(), listing) is None
        assert other_origin != job
        assert await items.claim(first.id, job, listing)
        assert await items.drafting_jobs(batch) == [(first.id, job)]
        assert await uow.job_runs.live_among([job]) == {job}
        counts = await items.counts(batch)
        assert (counts.unsent, counts.retry_pending) == (1, False)
