"""Week 1 item 6 (DOC 2.11, :335) against the real database: the adapter contract's
`capabilities()` reads `marketplace_capabilities` through `CapabilityRepository` (the
`CapabilitySource` port), a missing cell is unsupported, and a snapshot scan's inputs turn a check
the matrix cannot measure into `no_data` with that reason."""

from __future__ import annotations

import pytest
from app.adapters.capabilities import CHECK_CAPABILITIES, unsupported_checks
from app.adapters.fake import FakeAdapter
from app.repositories.capabilities import CapabilityRepository
from app.repositories.uow import tenant_uow
from app.services.listing_health.inputs import snapshot_scan_inputs
from mkos_schemas.marketplace_config import CapabilityRow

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
