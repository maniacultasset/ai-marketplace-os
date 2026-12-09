"""Week 1 v1.1 item 5: the per-row bulk draft surface under app_rw and FORCE RLS.

Tenant A has a `generate` batch with a failed row and a row waiting for its retry. Every per-row
read of tenant B that names A's batch, rows or job finds nothing. Every row move B makes changes
nothing. A repository for B in A's unit of work refuses writes. The failed-rows report, its CSV
and "retry failed only" answer B as for a missing batch. A's rows are unchanged throughout."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import tests.integration.factories as f

from .conftest import Conn
from .factories import World, build_world


@pytest.fixture(scope="module")
def world(clean_module_admin_conn: Conn) -> World:
    return build_world(clean_module_admin_conn, 2)


def principal(conn: Conn, tenant: uuid.UUID) -> Any:
    from app.core.rbac import Principal

    row = conn.execute(
        "SELECT user_id FROM tenant_memberships WHERE tenant_id = %s AND role = 'owner' LIMIT 1",
        [tenant],
    ).fetchone()
    assert row is not None
    return Principal(uuid.UUID(str(row[0])), tenant, "owner", "owner@x.test", "jti")


def a_rows(conn: Conn, world: World) -> tuple[uuid.UUID, list[uuid.UUID], uuid.UUID]:
    """A's batch with a failed row, a row waiting for its retry and a drafting row's job."""
    a = world.tenants[0]
    batch = f.batch(conn, a, kind="generate", item_count=3)
    job = uuid.uuid4()
    now = datetime.now(UTC)
    ids = [
        f.batch_item(
            conn, a, batch, f.product(conn, a), position=0, state="failed",
            error_code="GENERATION_FAILED", retryable=False, finished_at=now, attempts=1,
        ),
        f.batch_item(
            conn, a, batch, f.product(conn, a), position=1, error_code="TIMEOUT",
            retryable=True, attempts=1, next_attempt_at=now - timedelta(minutes=1),
        ),
        f.batch_item(
            conn, a, batch, f.product(conn, a), position=2, state="drafting", attempts=1,
            job_run_id=job,
        ),
    ]  # fmt: skip
    return batch, ids, job


def snapshot(conn: Conn, batch: uuid.UUID) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT id, state, attempts, next_attempt_at, finished_at, cost_usd FROM batch_items "
        "WHERE batch_id = %s ORDER BY position",
        [batch],
    ).fetchall()


async def test_another_tenant_reads_and_moves_nothing(
    iso_settings: None, world: World, clean_module_admin_conn: Conn
) -> None:
    from app.repositories.batch_items import BatchItemRepository
    from app.repositories.uow import tenant_uow

    conn = clean_module_admin_conn
    batch, (failed, waiting, drafting), job = a_rows(conn, world)
    before = snapshot(conn, batch)
    b = world.tenants[1]
    now = datetime.now(UTC)
    async with tenant_uow(b) as uow:
        items = BatchItemRepository(uow.session, b)
        assert not await items.has_items(batch)
        assert await items.due(batch, now) == []
        assert await items.lock_queued([waiting]) == {}
        assert await items.for_job(job, batch) is None
        assert await items.drafting(batch) == []
        assert await items.drafting_jobs(batch) == []
        assert await items.skip_counts(batch) == {}
        assert await items.failed_rows(batch) == []
        assert await items.position_of(batch, failed) is None
        assert (await items.counts(batch)).total == 0
        assert not await items.claim(waiting, job, uuid.uuid4())
        assert not await items.skip(waiting, "busy", now)
        assert not await items.finish(drafting, job, state="drafted", now=now,
                                      cost_usd=Decimal(0))  # fmt: skip
        assert await items.requeue_failed(batch) == 0
        assert await items.park(batch) == 0
    assert snapshot(conn, batch) == before
    # the positive control: the same calls under A's unit of work do see A's rows
    a = world.tenants[0]
    async with tenant_uow(a) as uow:
        items = BatchItemRepository(uow.session, a)
        assert await items.has_items(batch)
        assert (await items.counts(batch)).total == 3
        assert [r.id for r in await items.due(batch, now)] == [waiting]
        assert list(await items.lock_queued([waiting])) == [waiting]
        found = await items.for_job(job, batch)
        assert found is not None and found.id == drafting
        assert await items.drafting_jobs(batch) == [(drafting, job)]
        assert [r.id for r, _sku in await items.failed_rows(batch)] == [failed]
        assert await items.position_of(batch, failed) == 0


async def test_a_repository_of_another_tenant_refuses_writes(
    iso_settings: None, world: World
) -> None:
    from app.db.guard import CrossTenantQueryError
    from app.db.session import unit_of_work
    from app.repositories.batch_items import BatchItemRepository

    a, b = world.tenants
    async with unit_of_work(a) as session:
        items = BatchItemRepository(session, b)
        with pytest.raises(CrossTenantQueryError):
            await items.add_many(uuid.uuid4(), [(0, uuid.uuid4(), "amazon")])
        with pytest.raises(CrossTenantQueryError):
            await items.requeue_failed(uuid.uuid4())


async def test_the_report_and_retry_answer_another_tenant_as_missing(
    iso_settings: None,
    world: World,
    clean_module_admin_conn: Conn,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.errors import NotFoundError
    from app.services.bulk_draft import read, resume

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    conn = clean_module_admin_conn
    batch, _ids, _job = a_rows(conn, world)
    before = snapshot(conn, batch)
    other = principal(conn, world.tenants[1])
    with pytest.raises(NotFoundError):
        await read.failed_page(other, batch, after_id=None, limit=50)
    with pytest.raises(NotFoundError):
        await read.failed_csv(other, batch)
    with pytest.raises(NotFoundError):
        await read.read_batch(other, batch)
    with pytest.raises(NotFoundError):
        await resume.accept_retry_failed(other, f"iso-{uuid.uuid4()}", "/p", batch, b"")
    assert snapshot(conn, batch) == before
    # A's own read sees its rows. Nothing of the batch is live and the drafting row's job is
    # gone, so the read settles that row (fails closed, INTERNAL_ERROR) before it answers.
    summary = await read.read_batch(principal(conn, world.tenants[0]), batch)
    assert summary["items"]["counts"]["failed"] == 2
    assert summary["items"]["counts"]["drafting"] == 0
