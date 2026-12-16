"""v2-6 T18 and v2-4 (0047) [DB]: the thin Week 2 repositories as app_rw, against a committed
world. A keyword set round trip, `latest` picks the newest of three, `for_scan`, another tenant's
sets are invisible; `acknowledge` is set-once, leaves the status open, refuses a `health` row,
a dry run's row and a closed row by changing nothing, and never reaches another tenant's row."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.db.models.market import ListingKeywordSet
from app.repositories.uow import tenant_uow

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


def _draft(jw: JobWorld, slug: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant = jw.tenant(slug)
    account = f.marketplace_account(jw.conn, tenant, connected_by_user_id=jw.owner(slug))
    listing = f.listing(jw.conn, tenant, marketplace_account_id=account)
    version = f.version(jw.conn, tenant, listing, generated_by_user_id=jw.owner(slug))
    return tenant, account, listing, version


async def test_keyword_set_round_trip_and_latest(jobs_db: JobWorld) -> None:
    tenant, _account, listing, version = _draft(jobs_db, "acme")
    base = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
    ids = [
        f.listing_keyword_set(
            jobs_db.conn, tenant, listing, version, created_at=base + timedelta(minutes=n)
        )
        for n in (0, 2, 1)
    ]
    async with tenant_uow(tenant) as uow:
        latest = await uow.keyword_sets.latest(listing)
        assert latest is not None and latest.id == ids[1]
        scan = await uow.health_scans.add_finished(
            uuid.uuid4(),
            reason="manual",
            status="unavailable",
            listing_id=listing,
            listing_version_id=version,
        )
        added = await uow.keyword_sets.add(
            ListingKeywordSet(
                listing_id=listing,
                scan_id=scan,
                listing_version_id=version,
                engine_version="health-1.0",
                clusters=[{"kind": "primary", "terms": []}],
                coverage=[],
            )
        )
    async with tenant_uow(tenant) as uow:
        got = await uow.keyword_sets.for_scan(scan)
        assert got is not None and got.id == added.id
        assert got.clusters == [{"kind": "primary", "terms": []}]
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.keyword_sets.latest(listing) is None
        assert await uow.keyword_sets.get(added.id) is None


async def test_acknowledge_is_set_once_and_leaves_the_alert_open(jobs_db: JobWorld) -> None:
    tenant, _account, listing, _version = _draft(jobs_db, "acme")
    owner = jobs_db.owner("acme")
    reviewer = f.member(jobs_db.conn, tenant, "reviewer")
    issue = f.listing_issue(
        jobs_db.conn, tenant, listing, source="monitor", error_code="LISTING_SUPPRESSED",
        error_class="compliance_error", field_path="listing",
    )  # fmt: skip
    async with tenant_uow(tenant, user_id=owner) as uow:
        first = await uow.listing_issues.acknowledge(issue, owner)
    assert first is not None and first.status == "open"
    assert first.acknowledged_by_user_id == owner and first.acknowledged_at is not None
    async with tenant_uow(tenant, user_id=reviewer) as uow:
        again = await uow.listing_issues.acknowledge(issue, reviewer)
    # the second call changes nothing and returns the row as it is
    assert again is not None
    assert (again.acknowledged_by_user_id, again.acknowledged_at) == (
        owner,
        first.acknowledged_at,
    )
    async with tenant_uow(jobs_db.tenant("bharat")) as uow:
        assert await uow.listing_issues.acknowledge(issue, jobs_db.owner("bharat")) is None


@pytest.mark.parametrize("case", ["health", "closed", "preview"])
async def test_acknowledge_changes_nothing_on_a_health_closed_or_preview_row(
    jobs_db: JobWorld, case: str
) -> None:
    tenant, _account, listing, _version = _draft(jobs_db, "acme")
    owner = jobs_db.owner("acme")
    closed = case == "closed"
    if case == "preview":  # a dry run's finding (`|preview` key), not a live alert
        issue = f.listing_issue(
            jobs_db.conn, tenant, listing, source="amazon_adapter",
            dedupe_key="amazon_adapter|content.title|FIELD_TOO_LONG||preview",
        )  # fmt: skip
    elif closed:
        issue = f.listing_issue(jobs_db.conn, tenant, listing, source="amazon_adapter")
        jobs_db.conn.execute(
            "UPDATE listing_issues SET status = 'resolved', resolution = 'human_edit', "
            "resolved_at = now() WHERE id = %s",
            (issue,),
        )
    else:
        issue = f.listing_issue(jobs_db.conn, tenant, listing, source="health")
    async with tenant_uow(tenant, user_id=owner) as uow:
        row = await uow.listing_issues.acknowledge(issue, owner)
    assert row is not None and row.acknowledged_at is None
    assert row.status == ("resolved" if closed else "open")
