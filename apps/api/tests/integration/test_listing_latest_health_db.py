"""W4 FE-06: `HealthScanRepository.latest_for_listings` and `ListingOut.latest_health` as app_rw.
A listing's newest finished scan is its draft scans and the scans of its snapshots, newest by
`(created_at, id)`, whatever its status; the whole page is one statement; another tenant reads
nothing; the list carries null while `LISTING_HEALTH_ENABLED` is off and reads no scan."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from app.core.rbac import Principal
from app.repositories.uow import tenant_uow
from app.services import listing_reads
from psycopg.types.json import Jsonb
from sqlalchemy import event

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

T0 = datetime(2026, 12, 20, 9, 0, tzinfo=UTC)


def _listing(jw: JobWorld, slug: str = "acme") -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant = jw.tenant(slug)
    account = f.marketplace_account(jw.conn, tenant, connected_by_user_id=jw.owner(slug))
    listing = f.listing(jw.conn, tenant, marketplace_account_id=account)
    return tenant, account, listing


def _draft_scan(
    jw: JobWorld, tenant: uuid.UUID, listing: uuid.UUID, at: datetime, **columns: Any
) -> uuid.UUID:
    version = f.version(jw.conn, tenant, listing, generated_by_user_id=jw.owner("acme"))
    return f.health_scan(
        jw.conn, tenant, listing_id=listing, listing_version_id=version, created_at=at, **columns
    )


def _scored(score: str, band: str = "needs_work") -> dict[str, Any]:
    return {
        "status": "succeeded",
        "score": Decimal(score),
        "band": band,
        "confidence": "high",
        "coverage": Decimal("0.9"),
        "engine_version": "stub-1",
        "checks_version": 3,
        "report": Jsonb({"band": band}),
    }


async def test_newest_scan_wins_across_draft_and_snapshot_scans(jobs_db: JobWorld) -> None:
    tenant, account, listing = _listing(jobs_db)
    _draft_scan(jobs_db, tenant, listing, T0, **_scored("60"))
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account, listing_id=listing)
    newest = f.health_scan(
        jobs_db.conn,
        tenant,
        snapshot_id=snapshot,
        created_at=T0 + timedelta(hours=1),
        **_scored("82.5", "healthy"),
    )
    other = f.listing(jobs_db.conn, tenant, marketplace_account_id=account)
    _draft_scan(jobs_db, tenant, other, T0 + timedelta(hours=2), **_scored("40", "at_risk"))
    unscanned = f.listing(jobs_db.conn, tenant, marketplace_account_id=account)
    async with tenant_uow(tenant) as uow:
        found = await uow.health_scans.latest_for_listings([listing, other, unscanned])
    assert set(found) == {listing, other}
    assert found[listing].scan_id == newest and found[listing].score == Decimal("82.50")
    assert found[listing].band == "healthy" and found[listing].coverage == Decimal("0.9000")
    assert found[other].band == "at_risk"


async def test_a_newer_failed_scan_reads_null_not_the_older_score(jobs_db: JobWorld) -> None:
    tenant, _account, listing = _listing(jobs_db)
    _draft_scan(jobs_db, tenant, listing, T0, **_scored("70"))
    failed = _draft_scan(jobs_db, tenant, listing, T0 + timedelta(minutes=5), status="failed")
    async with tenant_uow(tenant) as uow:
        found = await uow.health_scans.latest_for_listings([listing])
    assert found[listing].scan_id == failed and found[listing].score is None
    assert listing_reads.latest_health(found[listing]) is None


async def test_the_page_is_one_statement_for_one_or_many_listings(jobs_db: JobWorld) -> None:
    tenant, account, first = _listing(jobs_db)
    ids = [first] + [f.listing(jobs_db.conn, tenant, marketplace_account_id=account) for _ in "ab"]
    for n, listing in enumerate(ids):
        _draft_scan(jobs_db, tenant, listing, T0 + timedelta(minutes=n), **_scored("75"))
        snap = f.listing_snapshot(jobs_db.conn, tenant, account, listing_id=listing)
        f.health_scan(jobs_db.conn, tenant, snapshot_id=snap, created_at=T0)
    counts = []
    for wanted in (ids[:1], ids):
        async with tenant_uow(tenant) as uow:
            seen: list[str] = []
            bind = uow.health_scans.db.sync_session.get_bind()

            def count(*args: Any, seen: list[str] = seen) -> None:
                seen.append(args[2])

            event.listen(bind, "before_cursor_execute", count)
            try:
                found = await uow.health_scans.latest_for_listings(wanted)
            finally:
                event.remove(bind, "before_cursor_execute", count)
        assert set(found) == set(wanted)
        assert sum("FROM health_scans" in sql for sql in seen) == 1
        counts.append(len(seen))
    assert counts[0] == counts[1], counts


async def test_another_tenant_reads_no_scan(jobs_db: JobWorld) -> None:
    tenant, account, listing = _listing(jobs_db)
    _draft_scan(jobs_db, tenant, listing, T0, **_scored("90", "healthy"))
    snapshot = f.listing_snapshot(jobs_db.conn, tenant, account, listing_id=listing)
    f.health_scan(jobs_db.conn, tenant, snapshot_id=snapshot, created_at=T0, **_scored("88"))
    other_tenant, _other_account, own = _listing(jobs_db, "bharat")
    async with tenant_uow(other_tenant) as uow:
        assert await uow.health_scans.latest_for_listings([listing]) == {}
        assert await uow.health_scans.latest_for_listings([listing, own]) == {}


@pytest.mark.parametrize("health", [False, True])
async def test_the_list_carries_latest_health_only_when_on(jobs_db: JobWorld, health: bool) -> None:
    tenant, _account, listing = _listing(jobs_db)
    _draft_scan(jobs_db, tenant, listing, T0, **_scored("66.25"))
    owner = Principal(jobs_db.owner("acme"), tenant, "owner", "owner@acme.test", "jti")
    page = await listing_reads.list_listings(
        owner,
        status=None,
        marketplace=None,
        product_id=None,
        after=None,
        limit=50,
        health=health,
    )
    row = next(item for item in page.items if item["id"] == listing)
    if health:
        assert row["latest_health"]["score"] == Decimal("66.25")
    else:
        assert row["latest_health"] is None
