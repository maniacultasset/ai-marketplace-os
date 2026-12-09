"""Week 1 item 6 (DOC 2.11, :335) against the real database: the adapter contract's
`capabilities()` reads `marketplace_capabilities` through `CapabilityRepository` (the
`CapabilitySource` port), a missing cell is unsupported, and a snapshot scan's inputs score what
the seeded Amazon matrix can measure and turn each check the seeded Flipkart matrix cannot
(every cell unsupported) into `no_data` with that reason."""

from __future__ import annotations

import pytest
from app.adapters.capabilities import CHECK_CAPABILITIES, unsupported_checks
from app.adapters.fake import FakeAdapter
from app.repositories.capabilities import CapabilityRepository
from app.repositories.uow import tenant_uow
from app.services.listing_health.inputs import snapshot_scan_inputs
from mkos_schemas.marketplace_config import CapabilityRow
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import LOCAL_HOSTS
from .health_support import live_snapshot, seed_capabilities, seed_defs
from .jobs_support import JobWorld, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)


async def test_capabilities_read_through_the_repository(jobs_db: JobWorld) -> None:
    seed_capabilities(jobs_db.conn, "amazon")
    async with tenant_uow(jobs_db.tenant("acme")) as uow:
        repo = CapabilityRepository(uow.session)
        amazon = await FakeAdapter("amazon").capabilities(repo)
        assert amazon.usable("read_listing") and amazon.usable("read_issues")
        assert unsupported_checks(amazon, CHECK_CAPABILITIES) == {}
        nykaa = await FakeAdapter("amazon").capabilities(_Named(repo, "nykaa"))
        assert nykaa.support("read_listing") == "unsupported"


class _Named:
    """The repository asked about another marketplace (the fake adapter is Amazon)."""

    def __init__(self, repo: CapabilityRepository, marketplace: str) -> None:
        self.repo, self.marketplace = repo, marketplace

    async def current(self, marketplace: str) -> dict[str, CapabilityRow]:
        return dict(await self.repo.current(self.marketplace))


async def test_snapshot_scan_inputs_use_the_matrix(jobs_db: JobWorld) -> None:
    tenant = jobs_db.tenant("acme")
    category = seed_defs(jobs_db.conn)
    _listing, snapshot = live_snapshot(jobs_db.conn, tenant, category=category)
    async with tenant_uow(tenant) as uow:
        got = await snapshot_scan_inputs(uow, snapshot)
    assert got is not None
    found = {f.check_id: f for f in got.finding_set.findings}
    assert found["C01"].result == "score"  # the seeded Amazon matrix can read the listing


async def test_snapshot_scan_inputs_gate_what_the_matrix_cannot_measure(jobs_db: JobWorld) -> None:
    """The fail-closed gate on the real matrix: Flipkart's seed is all `unsupported`, so C01,
    C02 and C05 are `no_data` with the "Not measured: Flipkart ..." reason, and no C02 item is
    kept, even with an ERROR issue on the row."""
    conn = jobs_db.conn
    tenant = jobs_db.tenant("acme")
    category = seed_defs(conn, marketplace="flipkart")
    account = f.marketplace_account(conn, tenant, marketplace="flipkart")
    listing = f.listing(conn, tenant, marketplace="flipkart", category=category)
    _listing, snapshot = live_snapshot(
        conn,
        tenant,
        category=category,
        listing_id=listing,
        account=account,
        issues=Jsonb([{"code": "1", "severity": "ERROR"}]),
    )
    async with tenant_uow(tenant) as uow:
        got = await snapshot_scan_inputs(uow, snapshot)
    assert got is not None and got.defs is not None
    found = {x.check_id: x for x in got.finding_set.findings}
    for check_id in ("C01", "C02", "C05"):
        assert found[check_id].result == "no_data", check_id
        assert found[check_id].evidence[0].text.startswith("Not measured: Flipkart"), check_id
    assert "C02" not in got.finding_set.items
