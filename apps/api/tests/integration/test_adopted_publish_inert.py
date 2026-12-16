"""v2-5 W2-A AC22(b) (PLAN 22; CODE-PLAN W2-A row): the Kuinn-rooted regression pin at DB level
[DB].

The unit pin (`tests/unit/test_adopted_publish_inert.py`) compares the exact requests and gate
results with a fixture captured on the pre-W2-A tree. This file proves the part only a database
can: on real rows, every listing Kuinn creates reads as not adopted (`import_rooted` False after a
generate, an approve, a publish and an edit), so it keeps the V1 behaviour end to end:

- the first publish is a `create` and the next version's publish a full `update` carrying every
  submitted path, its images and its seller facts (never a text-only PATCH);
- the approve's image gate still refuses a version whose images were never checked
  (`IMAGE_NON_COMPLIANT`), and the publish request still requires MRP.

Guard-must-fail: the same listing with its root version's origin set to `import` publishes a
text-only PATCH and approves past the unchecked images, so these asserts would catch any leak of
the adopted branch into a Kuinn listing.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from app.repositories.uow import tenant_uow
from app.services.review import ReviewItem, approve_batch
from mkos_schemas.codes import ErrorCode

from .conftest import LOCAL_HOSTS
from .public_images_support import public_hosting
from .publish_support import PubWorld, approved, post_publish, pub, publish_and_run
from .review_support import OPERATOR, REVIEWER, Made, edited
from .test_health_fix_publish import TEXT_ROOTS, _make_import_rooted
from .test_publish_attacks import _approved_with_image

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub", "public_hosting"]

JPEG = b"\xff\xd8\xff" + b"w2a-inert" * 40


async def _approved_imaged(pub: PubWorld) -> Made:
    """An approved Kuinn listing whose version names one checked, stored image (the generated
    listing alone has none), published through the public hosting the test turns on."""
    made, _image, _key = await _approved_with_image(pub, JPEG)
    return made


async def _import_rooted(pub: PubWorld, listing_id: uuid.UUID) -> bool:
    principal = pub.world.principal(REVIEWER)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        return bool(await uow.listings.import_rooted(listing_id))


async def _approve(pub: PubWorld, listing_id: uuid.UUID, version_id: uuid.UUID) -> Any:
    principal = pub.world.principal(REVIEWER)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        outcome = await approve_batch(
            uow,
            principal,
            [ReviewItem(listing_id, version_id, "approve")],
            http_key=str(uuid.uuid4()),
        )
    return outcome.items[0]


def _sku(pub: PubWorld, listing_id: uuid.UUID) -> str:
    return str(
        pub.scalar("SELECT seller_sku FROM listing_items WHERE listing_id = %s", [listing_id])
    )


def _submitted(pub: PubWorld, version_id: uuid.UUID) -> set[str]:
    from app.adapters.base import submitted_fields
    from mkos_schemas.listing import CanonicalListing

    body = pub.scalar("SELECT content_json FROM listing_versions WHERE id = %s", [version_id])
    return set(submitted_fields(CanonicalListing.model_validate(body)))


def _images_of(pub: PubWorld, version_id: uuid.UUID) -> list[uuid.UUID]:
    body = pub.scalar("SELECT content_json FROM listing_versions WHERE id = %s", [version_id])
    return [uuid.UUID(str(ref["image_id"])) for ref in body.get("images", [])]


def _uncheck_images(pub: PubWorld, images: list[uuid.UUID]) -> None:
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE images SET compliance_status = 'pending', image_report_json = NULL"
            " WHERE id = ANY(%s)",
            [images],
        )


def _spy_facts(pub: PubWorld) -> list[Any]:
    """The seller MRP each adapter write call carried for its listing's unit (`unit_facts`): the
    in-process fake records only the content paths of a full request, while the real adapter
    maps these facts to `facts.*` (the unit pin, `tests/unit/test_adopted_publish_inert.py`)."""
    seen: list[Any] = []
    fake = pub.fake
    for name in ("create_listing", "update_listing", "publish_listing"):
        real = getattr(fake, name)

        async def spy(item: Any, *args: Any, _real: Any = real, **kwargs: Any) -> Any:
            facts = item.unit_facts.get(item.listing.product_id)
            seen.append(None if facts is None else facts.mrp)
            return await _real(item, *args, **kwargs)

        setattr(fake, name, spy)
    return seen


async def _two_publishes(
    api: httpx.AsyncClient, pub: PubWorld, *, adopt: bool
) -> tuple[Made, Made, list[tuple[str, dict[str, list[str]]]]]:
    """A Kuinn listing's first publish, then an approved edit's publish: (first, edit, calls)."""
    made = await _approved_imaged(pub)
    assert await _import_rooted(pub, made.listing_id) is False
    before = len(pub.fake.calls)
    await publish_and_run(api, pub, made)
    assert pub.listing(made.listing_id)["published_version_id"] == made.version_id
    if adopt:
        _make_import_rooted(pub, made.listing_id)
    mine = await edited(api, pub.world, made)
    assert await _import_rooted(pub, made.listing_id) is adopt
    item = await _approve(pub, made.listing_id, mine.version_id)
    assert item.http_status == 200, item
    await publish_and_run(api, pub, mine)
    return made, mine, list(pub.fake.calls[before:])


async def test_a_kuinn_listing_publishes_the_v1_way_end_to_end(
    api: httpx.AsyncClient, pub: PubWorld, public_hosting: str
) -> None:
    facts = _spy_facts(pub)
    made, mine, calls = await _two_publishes(api, pub, adopt=False)
    sku = _sku(pub, made.listing_id)
    assert [kind for kind, _ in calls] == ["create", "update"], calls
    # both requests carry the unit's seller facts (MRP among them) to the adapter
    assert len(facts) == 2 and all(mrp is not None for mrp in facts), facts
    for (_kind, per_sku), version in zip(calls, (made, mine), strict=True):
        paths = set(per_sku[sku])
        assert _submitted(pub, version.version_id) <= paths, paths
        images = _images_of(pub, version.version_id)
        assert {f"images[{i}]" for i in range(len(images))} <= paths, paths
    assert await _import_rooted(pub, made.listing_id) is False


async def test_guard_must_fail_the_same_listing_adopted_sends_a_text_patch(
    api: httpx.AsyncClient, pub: PubWorld, public_hosting: str
) -> None:
    made, _mine, calls = await _two_publishes(api, pub, adopt=True)
    sku = _sku(pub, made.listing_id)
    assert [kind for kind, _ in calls] == ["create", "update"], calls
    paths = calls[1][1][sku]
    assert paths and all(p.startswith(TEXT_ROOTS) for p in paths), paths


async def test_a_kuinn_listings_unchecked_images_still_refuse_the_approve(
    api: httpx.AsyncClient, pub: PubWorld, public_hosting: str
) -> None:
    made = await _approved_imaged(pub)
    await publish_and_run(api, pub, made)
    mine = await edited(api, pub.world, made)
    images = _images_of(pub, mine.version_id)
    assert images, "the seeded listing carries images"
    _uncheck_images(pub, images)
    item = await _approve(pub, made.listing_id, mine.version_id)
    assert item.http_status == 422, item
    assert item.error is not None and item.error.error_code is ErrorCode.IMAGE_NON_COMPLIANT, item


async def test_guard_must_fail_the_same_unchecked_images_pass_once_adopted(
    api: httpx.AsyncClient, pub: PubWorld, public_hosting: str
) -> None:
    made = await _approved_imaged(pub)
    await publish_and_run(api, pub, made)
    _make_import_rooted(pub, made.listing_id)
    mine = await edited(api, pub.world, made)
    images = _images_of(pub, mine.version_id)
    assert images, "the seeded listing carries images"
    _uncheck_images(pub, images)
    item = await _approve(pub, made.listing_id, mine.version_id)
    assert item.http_status == 200, item


async def test_a_kuinn_listing_without_mrp_is_still_refused_at_the_publish_request(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await approved(pub)
    product = pub.scalar("SELECT product_id FROM listings WHERE id = %s", [made.listing_id])
    pub.conn.execute(
        "UPDATE products SET mrp = NULL, provenance = provenance - 'mrp' WHERE id = %s",
        [product],
    )
    response = await post_publish(api, pub, OPERATOR, [{"listing_id": str(made.listing_id)}])
    (item,) = response.json()["items"]
    assert item["http_status"] == 409
    assert item["error"]["error_code"] == "CRITICAL_FACT_MISSING"
