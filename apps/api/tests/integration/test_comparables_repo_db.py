"""v2-6 W3CA-13 (0050, 0054) [DB]: the comparable-set repository against a committed world, as app_rw
in a tenant unit of work. Twelve adds leave the newest 10 (the prune runs in the add's
transaction, so a rolled-back add prunes nothing); `latest` is the newest by `fetched_at`; another
listing's sets are never pruned; another tenant's sets are invisible and never pruned. A product
is an owner of its own: its sets and those of its listing never prune or answer for each other."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.db.models.market import Comparable
from app.repositories.uow import tenant_uow

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

T0 = datetime(2026, 12, 1, tzinfo=UTC)


def _row(listing: uuid.UUID, account: uuid.UUID, n: int, **columns: Any) -> Comparable:
    values: dict[str, Any] = {
        "listing_id": listing,
        "marketplace_account_id": account,
        "anchor_sku": f"SKU-{n}",
        "items": [f.comparable_item("B0COMP0001", price="499.00")],
        "query": ["cotton trousers"],
        "pricing": "ok",
        "cannot_measure": ["reviews", "ratings"],
        "fetched_at": T0 + timedelta(hours=n),
        **columns,
    }
    return Comparable(**values)


def _product_row(product: uuid.UUID, account: uuid.UUID, n: int, **columns: Any) -> Comparable:
    return Comparable(
        product_id=product, marketplace_account_id=account, anchor_sku=f"SKU-{n}",
        items=[f.comparable_item("B0COMP0001", price="499.00")], query=["men cotton t-shirts"],
        pricing="ok", cannot_measure=["reviews", "ratings"], fetched_at=T0 + timedelta(hours=n),
        **columns,
    )  # fmt: skip


def _world(jobs_db: JobWorld, slug: str) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    tenant, owner = jobs_db.tenant(slug), jobs_db.owner(slug)
    account = f.marketplace_account(jobs_db.conn, tenant, connected_by_user_id=owner)
    listing = f.listing(jobs_db.conn, tenant, marketplace_account_id=account)
    return tenant, account, listing


def _skus(jobs_db: JobWorld, listing: uuid.UUID) -> set[str]:
    rows = jobs_db.conn.execute(
        "SELECT anchor_sku FROM comparables WHERE listing_id = %s", (listing,)
    ).fetchall()
    return {str(r[0]) for r in rows}


async def test_twelve_adds_leave_the_newest_ten(jobs_db: JobWorld) -> None:
    tenant, account, listing = _world(jobs_db, "acme")
    other_listing = f.listing(jobs_db.conn, tenant, marketplace_account_id=account)
    async with tenant_uow(tenant) as uow:
        await uow.comparables.add(_row(other_listing, account, 0))
    # added out of time order: the prune keeps by fetched_at, not by insert order
    for n in (5, 0, 11, 3, 8, 1, 10, 2, 9, 4, 7, 6):
        async with tenant_uow(tenant) as uow:
            await uow.comparables.add(_row(listing, account, n))
    assert _skus(jobs_db, listing) == {f"SKU-{n}" for n in range(2, 12)}
    assert _skus(jobs_db, other_listing) == {"SKU-0"}  # another listing is never pruned
    async with tenant_uow(tenant) as uow:
        latest = await uow.comparables.latest(listing)
        assert latest is not None and latest.anchor_sku == "SKU-11"
        assert latest.items == [f.comparable_item("B0COMP0001", price="499.00")]
        assert await uow.comparables.get(latest.id) is not None


async def test_a_rolled_back_add_prunes_nothing(jobs_db: JobWorld) -> None:
    tenant, account, listing = _world(jobs_db, "acme")
    for n in range(10):
        f.comparable(
            jobs_db.conn, tenant, listing, account, anchor_sku=f"SKU-{n}",
            fetched_at=T0 + timedelta(hours=n),
        )  # fmt: skip

    class BoomError(Exception):
        pass

    with pytest.raises(BoomError):
        async with tenant_uow(tenant) as uow:
            await uow.comparables.add(_row(listing, account, 20))
            raise BoomError
    assert _skus(jobs_db, listing) == {f"SKU-{n}" for n in range(10)}


async def test_another_tenants_sets_are_invisible_and_never_pruned(jobs_db: JobWorld) -> None:
    tenant, account, listing = _world(jobs_db, "acme")
    other, other_account, other_listing = _world(jobs_db, "bharat")
    theirs = f.comparable(jobs_db.conn, other, other_listing, other_account)
    async with tenant_uow(tenant) as uow:
        assert await uow.comparables.get(theirs) is None
        assert await uow.comparables.latest(other_listing) is None
        assert await uow.comparables.prune(other_listing, keep=1) == 0
        await uow.comparables.add(_row(listing, account, 1))
    assert _skus(jobs_db, other_listing) != set()
    async with tenant_uow(other) as uow:
        found = await uow.comparables.latest(other_listing)
        assert found is not None and found.id == theirs


async def test_a_set_without_an_own_item_stores_sql_null(jobs_db: JobWorld) -> None:
    """`own=None` reaches the database as SQL NULL (which `ck_comparables_own` accepts), never as
    JSON `null` (which it refuses)."""
    tenant, account, listing = _world(jobs_db, "acme")
    async with tenant_uow(tenant) as uow:
        added = await uow.comparables.add(_row(listing, account, 1, own=None, anchor_asin=None))
    row = jobs_db.conn.execute(
        "SELECT own IS NULL, anchor_asin IS NULL FROM comparables WHERE id = %s", (added.id,)
    ).fetchone()
    assert row == (True, True)


async def test_a_product_keeps_its_own_newest_ten(jobs_db: JobWorld) -> None:
    """Twelve sets of a product with no listing leave the newest 10; a listing set stored before
    all of them, and another product's, are not touched, and each owner reads its own newest."""
    tenant, account, listing = _world(jobs_db, "acme")
    product, other = f.product(jobs_db.conn, tenant), f.product(jobs_db.conn, tenant)
    price = {"amount": "699", "currency": "INR", "source": "kuinn", "at": T0.isoformat()}
    async with tenant_uow(tenant) as uow:
        assert await uow.comparables.latest_for_product(product) is None
        await uow.comparables.add(_row(listing, account, 0))
        await uow.comparables.add(_product_row(other, account, 0))
    for n in (5, 0, 11, 3, 8, 1, 10, 2, 9, 4, 7, 6):
        async with tenant_uow(tenant) as uow:
            await uow.comparables.add(_product_row(product, account, n, own_price=price))
    rows = jobs_db.conn.execute(
        "SELECT anchor_sku FROM comparables WHERE product_id = %s", (product,)
    ).fetchall()
    assert {str(r[0]) for r in rows} == {f"SKU-{n}" for n in range(2, 12)}
    assert _skus(jobs_db, listing) == {"SKU-0"}
    async with tenant_uow(tenant) as uow:
        latest = await uow.comparables.latest_for_product(product)
        assert latest is not None and latest.anchor_sku == "SKU-11"
        assert latest.listing_id is None and latest.own is None and latest.own_price == price
        assert await uow.comparables.latest_for_product(other) is not None
        of_listing = await uow.comparables.latest(listing)
        assert of_listing is not None and of_listing.own_price is None
        for n in range(20, 31):  # and a listing's prune leaves the product's sets
            await uow.comparables.add(_row(listing, account, n))
        assert await uow.comparables.prune_product(product, keep=3) == 7


async def test_a_set_without_an_own_price_stores_sql_null(jobs_db: JobWorld) -> None:
    tenant, account, _listing = _world(jobs_db, "acme")
    product = f.product(jobs_db.conn, tenant)
    async with tenant_uow(tenant) as uow:
        added = await uow.comparables.add(_product_row(product, account, 1, own_price=None))
    row = jobs_db.conn.execute(
        "SELECT own_price IS NULL FROM comparables WHERE id = %s", (added.id,)
    ).fetchone()
    assert row == (True,)
