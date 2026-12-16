"""v2-5 W2-B T11 (AC4; B3) [DB]: the adopt writes as `app_rw`, through `tenant_uow`.

The listing (`published`, `processing`, its current and published pointers on a version
inserted after it), its `import` version and its standalone item commit together: the two
version FKs are deferred to commit. Without the version the commit fails on the deferred FK
(guard-must-fail). An item written `live` outside a sync job is `LIT01`; a variant child product
is `GRD01`. `import_rooted` reads True for the adopted listing and False for a generated one;
`lv_guard` accepts the unapproved `import` version with no job."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from app.core.errors import ConflictError
from app.repositories.listings import AdoptedListing, NewVersion
from app.repositories.uow import tenant_uow
from sqlalchemy.exc import DBAPIError, IntegrityError

from . import factories as f
from .conftest import LOCAL_HOSTS
from .family_support import family
from .generation_support import GenWorld, gen_world
from .test_listing_health_catalog_imports_create_api import account

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world"]

AT = datetime(2026, 12, 7, 4, 30, tzinfo=UTC)
CONTENT: dict[str, Any] = {
    "schema_version": "3.0.0",
    "marketplace": "amazon",
    "category": "tshirts",
    "status": "published",
    "version": 1,
    "content": {"title": "T", "bullets": ["b"], "description": "d"},
}


def _seed(world: GenWorld, kind: str = "standalone", **product: Any) -> tuple[Any, ...]:
    tenant = world.tenant("acme")
    sku = f"ADOPT-{uuid.uuid4().hex[:10]}"
    if kind == "child":
        # a live child needs its one available matrix cell in the same transaction (0004's
        # deferred `variant_matrix_complete`), so the whole family is seeded at once
        _style, children = family(world.conn, tenant, sku, sizes=("s",), colours=("navy",))
        sku, product_id = next(iter(children.items()))
    else:
        product_id = f.product(world.conn, tenant, sku=sku, **product)
    return tenant, account(world), product_id, sku


async def _adopt(
    world: GenWorld,
    *,
    kind: str = "standalone",
    with_version: bool = True,
    item_state: str = "processing",
) -> tuple[uuid.UUID, uuid.UUID]:
    tenant, account_id, product_id, sku = _seed(world, kind)
    listing_id, version_id = uuid.uuid4(), uuid.uuid4()
    user = world.user("operator@acme.test")
    async with tenant_uow(tenant, user_id=user) as uow:
        await uow.listings.insert_adopted(
            AdoptedListing(
                listing_id=listing_id,
                product_id=product_id,
                marketplace="amazon",
                category="tshirts",
                account_id=account_id,
                version_id=version_id,
                external_id="B0ADOPT002",
                marketplace_sku=sku,
                published_at=AT,
            )
        )
        if with_version:
            await uow.listing_versions.insert(
                NewVersion(
                    id=version_id,
                    listing_id=listing_id,
                    version=1,
                    content_json={
                        **CONTENT,
                        "listing_id": str(listing_id),
                        "product_id": str(product_id),
                    },
                    generated_by_user_id=user,
                    origin="import",
                )
            )
        if item_state == "processing":
            await uow.listing_items.add_adopted_standalone(
                listing_id=listing_id,
                marketplace="amazon",
                product_id=product_id,
                seller_sku=sku,
                external_id="B0ADOPT002",
            )
        else:
            from sqlalchemy import text

            await uow.session.execute(
                text(
                    "INSERT INTO listing_items (tenant_id, listing_id, marketplace, product_id,"
                    " item_role, seller_sku, marketplace_state) VALUES (:t, :l, 'amazon', :p,"
                    " 'standalone', :s, :state)"
                ),
                {"t": tenant, "l": listing_id, "p": product_id, "s": sku, "state": item_state},
            )
    return listing_id, version_id


async def test_the_three_inserts_commit_together(gen_world: GenWorld) -> None:
    listing_id, version_id = await _adopt(gen_world)
    listing = gen_world.listing(listing_id)
    assert (listing["status"], listing["marketplace_state"]) == ("published", "processing")
    assert listing["current_version_id"] == listing["published_version_id"] == version_id
    assert listing["approved_version_id"] is None and listing["live_version_id"] is None
    origin, approved, job = gen_world.conn.execute(
        "SELECT origin, approved_by_user_id, job_id FROM listing_versions WHERE id = %s",
        [version_id],
    ).fetchone() or (None, None, None)
    assert origin == "import" and approved is None and job is None  # lv_guard took it
    assert gen_world.count("listing_items", "listing_id = %s AND marketplace_state ="
                           " 'processing'", [listing_id]) == 1  # fmt: skip


async def test_without_the_version_the_commit_fails_on_the_deferred_fk(
    gen_world: GenWorld,
) -> None:
    # the unit of work maps a commit-time integrity error to its ConflictError
    with pytest.raises(ConflictError) as exc:
        await _adopt(gen_world, with_version=False)
    assert isinstance(exc.value.__cause__, IntegrityError)
    assert "fk_listings_current_version_id" in str(exc.value)


async def test_an_item_written_live_is_refused(gen_world: GenWorld) -> None:
    # the unit of work maps the `li_guard` refusal to its ConflictError
    with pytest.raises(ConflictError) as exc:
        await _adopt(gen_world, item_state="live")
    assert isinstance(exc.value.__cause__, DBAPIError)
    assert "LIT01" in str(exc.value)


async def test_a_variant_child_product_is_refused(gen_world: GenWorld) -> None:
    # the listings repository maps the `listings_status_guard` refusal to its ConflictError
    with pytest.raises(ConflictError) as exc:
        await _adopt(gen_world, kind="child")
    assert isinstance(exc.value.__cause__, DBAPIError)
    assert "GRD01" in str(exc.value)


async def test_import_rooted_reads_the_root_version(gen_world: GenWorld) -> None:
    listing_id, _ = await _adopt(gen_world)
    tenant = gen_world.tenant("acme")
    generated = f.listing(gen_world.conn, tenant)
    f.version(gen_world.conn, tenant, generated)
    async with tenant_uow(tenant) as uow:
        assert await uow.listings.import_rooted(listing_id) is True
        assert await uow.listings.import_rooted(generated) is False
    async with tenant_uow(gen_world.tenant("bharat")) as uow:
        assert await uow.listings.import_rooted(listing_id) is False  # another tenant's
