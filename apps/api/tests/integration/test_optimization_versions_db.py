"""v2-5 T10 (AC6-AC15): the fix repository against the DB as app_rw: the lifecycle, guarded
moves that write nothing from a wrong state, one open fix per listing (409 LISTING_BUSY), another
tenant's rows invisible, and the keyset page."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.core.errors import ConflictError
from app.repositories.uow import tenant_uow
from mkos_schemas.codes import ErrorCode

from . import factories as f
from .conftest import LOCAL_HOSTS
from .integrity_support import Flow, approve, flow, next_version
from .jobs_support import JobWorld, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
AT = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)


def _world(jw: JobWorld) -> tuple[Flow, uuid.UUID, uuid.UUID]:
    fl = flow(jw.conn)
    scan = f.health_scan(jw.conn, fl.tenant_id, listing_id=fl.listing_id, listing_version_id=fl.v1)
    v2 = next_version(jw.conn, fl.tenant_id, fl.listing_id, fl.v1, "regeneration", fl.operator)
    return fl, scan, v2


async def test_lifecycle_to_verified_live(jobs_db: JobWorld) -> None:
    fl, scan, v2 = _world(jobs_db)
    async with tenant_uow(fl.tenant_id) as uow:
        fix = await uow.optimization_versions.add_proposed(fl.listing_id, fl.v1, bytes(32), scan)
        assert await uow.optimization_versions.set_after(fix, v2, bytes([1]) * 32, None)
        # set once only
        assert not await uow.optimization_versions.set_after(fix, v2, bytes([1]) * 32, None)
        # wrong state writes nothing
        assert not await uow.optimization_versions.move(
            fix, from_states=["approved"], to="published", at=AT
        )
        assert not await uow.optimization_versions.set_verify_scan(fix, scan)
    approve(jobs_db.conn, v2, fl.reviewer)
    async with tenant_uow(fl.tenant_id) as uow:
        repo = uow.optimization_versions
        assert await repo.move(fix, from_states=["proposed"], to="approved", at=AT)
        assert await repo.move(fix, from_states=["approved"], to="published", at=AT)
        assert await repo.set_verify_scan(fix, scan)
        assert await repo.move(fix, from_states=["published"], to="verified_live", at=AT)
        assert (await repo.by_after_version(v2)).id == fix  # type: ignore[union-attr]
        assert await repo.open_for_listing(fl.listing_id) is None
    async with tenant_uow(fl.tenant_id) as uow:
        row = await uow.optimization_versions.get(fix)
        assert row is not None
        assert (row.state, row.verify_scan_id, row.after_version_id) == ("verified_live", scan, v2)
        assert row.approved_at and row.published_at and row.verified_at


async def test_one_open_fix_is_listing_busy(jobs_db: JobWorld) -> None:
    fl, scan, _v2 = _world(jobs_db)
    async with tenant_uow(fl.tenant_id) as uow:
        await uow.optimization_versions.add_proposed(fl.listing_id, fl.v1, bytes(32), scan)
    with pytest.raises(ConflictError) as caught:
        async with tenant_uow(fl.tenant_id) as uow:
            await uow.optimization_versions.add_proposed(fl.listing_id, fl.v1, bytes(32), scan)
    assert caught.value.code is ErrorCode.LISTING_BUSY
    async with tenant_uow(fl.tenant_id) as uow:
        open_fix = await uow.optimization_versions.open_for_listing(fl.listing_id)
        assert open_fix is not None
        # a rejected fix frees the listing
        assert await uow.optimization_versions.move(
            open_fix.id, from_states=["proposed"], to="rejected", at=AT
        )
        await uow.optimization_versions.add_proposed(fl.listing_id, fl.v1, bytes(32), scan)


async def test_another_tenant_sees_and_moves_nothing(jobs_db: JobWorld) -> None:
    fl, scan, _v2 = _world(jobs_db)
    other = flow(jobs_db.conn)
    async with tenant_uow(fl.tenant_id) as uow:
        fix = await uow.optimization_versions.add_proposed(fl.listing_id, fl.v1, bytes(32), scan)
    async with tenant_uow(other.tenant_id) as uow:
        assert await uow.optimization_versions.get(fix) is None
        assert await uow.optimization_versions.open_for_listing(fl.listing_id) is None
        assert not await uow.optimization_versions.move(
            fix, from_states=["proposed"], to="rejected", at=AT
        )
    async with tenant_uow(fl.tenant_id) as uow:
        row = await uow.optimization_versions.get(fix)
        assert row is not None and row.state == "proposed"


async def test_keyset_page(jobs_db: JobWorld) -> None:
    fl, scan, _v2 = _world(jobs_db)
    ids = []
    for n in range(5):
        fix = f.optimization_version(
            jobs_db.conn,
            fl.tenant_id,
            fl.listing_id,
            fl.v1,
            scan,
            state="proposed",
            proposed_at=AT + timedelta(minutes=n),
        )
        jobs_db.conn.execute(
            "UPDATE optimization_versions SET state = 'rejected' WHERE id = %s", (fix,)
        )
        ids.append(fix)
    seen: list[uuid.UUID] = []
    after = None
    async with tenant_uow(fl.tenant_id) as uow:
        while True:
            rows, more = await uow.optimization_versions.page(
                listing_id=fl.listing_id, after=after, limit=2
            )
            seen += [r.id for r in rows]
            if not more:
                break
            after = (rows[-1].proposed_at, rows[-1].id)
        only = await uow.optimization_versions.page(state="proposed", listing_id=fl.listing_id)
    assert seen == list(reversed(ids))
    assert only == ([], False)
