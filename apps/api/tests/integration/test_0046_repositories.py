"""0046 (V2 v1.1): the thin repositories over the new tables, as app_rw through a tenant unit of
work: fix events (the app's kinds only, replayed in `seq` order after the trigger's `state`
event), batch items (idempotent insert, position order, state filter) and the capability reader
(fail closed on a missing cell)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.db.platform_loads import load_capabilities, load_capability_file
from app.repositories.batch_items import BatchItemRepository
from app.repositories.capabilities import CapabilityRepository
from app.repositories.fix_events import FixEventRepository
from app.repositories.uow import tenant_uow

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["jobs_db"]


def _fix(conn: Any, tenant: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    listing = f.listing(conn, tenant)
    version = f.version(conn, tenant, listing)
    scan = f.health_scan(conn, tenant, listing_id=listing, listing_version_id=version)
    return listing, version, f.optimization_version(conn, tenant, listing, version, scan)


async def test_fix_event_repository(jobs_db: JobWorld) -> None:
    tenant = jobs_db.tenant("acme")
    listing, version, fix = _fix(jobs_db.conn, tenant)
    async with tenant_uow(tenant) as uow:
        repo = FixEventRepository(uow.session, tenant)
        await repo.add_event(
            fix,
            listing,
            "request",
            prior_status="validated",
            issue_keys=["t01.title_short"],
            target_fields=["content.title"],
        )
        await repo.add_event(
            fix,
            listing,
            "validation",
            round=1,
            validation={"passed": False, "checks": []},
            passed=False,
            version_id=version,
        )
        with pytest.raises(ValueError):
            await repo.add_event(fix, listing, "state", to_state="rejected")
        events = await repo.for_fix(fix)
        assert [e.kind for e in events] == ["state", "request", "validation"]
        assert [e.seq for e in events] == sorted(e.seq for e in events)
    other = jobs_db.tenant("bharat")
    async with tenant_uow(other) as uow:
        assert await FixEventRepository(uow.session, other).for_fix(fix) == []


async def test_batch_item_repository(jobs_db: JobWorld) -> None:
    tenant = jobs_db.tenant("acme")
    batch = f.batch(jobs_db.conn, tenant, kind="generate")
    products = [f.product(jobs_db.conn, tenant) for _ in range(3)]
    items = [(n, product, "amazon") for n, product in enumerate(products)]
    async with tenant_uow(tenant) as uow:
        repo = BatchItemRepository(uow.session, tenant)
        assert await repo.add_many(batch, items) == 3
        assert await repo.add_many(batch, items) == 0  # a resumed driver writes nothing twice
        rows = await repo.for_batch(batch)
        assert [r.position for r in rows] == [0, 1, 2]
        assert [r.state for r in rows] == ["queued"] * 3
        assert await repo.for_batch(batch, state="failed") == []
    other = jobs_db.tenant("bharat")
    async with tenant_uow(other) as uow:
        assert await BatchItemRepository(uow.session, other).for_batch(batch) == []


async def test_capability_repository_fails_closed(jobs_db: JobWorld) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine

    tenant = jobs_db.tenant("acme")
    conn = jobs_db.conn
    # the head database may hold the seed: this test loads its own copy into a clean table
    conn.execute("SET session_replication_role = replica")
    try:
        conn.execute("DELETE FROM marketplace_capabilities")
    finally:
        conn.execute("RESET session_replication_role")
    engine = create_async_engine(_url(conn))
    try:
        entries = [e for e in load_capability_file() if e.marketplace != "nykaa"]
        await load_capabilities(engine, entries)
    finally:
        await engine.dispose()
    async with tenant_uow(tenant) as uow:
        repo = CapabilityRepository(uow.session)
        amazon = await repo.current("amazon")
        assert len(amazon) == 9 and amazon["schema_source"].status == "schema_validated"
        assert await repo.support("amazon", "read_listing") == "api_validated"
        assert await repo.support("flipkart", "write") == "unsupported"
        assert await repo.current("nykaa") == {}  # never loaded
        assert await repo.support("nykaa", "read_listing") == "unsupported"


def _url(conn: Any) -> str:
    info = conn.info
    return f"postgresql+psycopg://{info.user}:{info.password}@{info.host}:{info.port}/{info.dbname}"
