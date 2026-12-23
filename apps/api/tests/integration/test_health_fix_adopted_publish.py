"""v2-5 W2-A T37 adopted cases the first DB file left out (review findings 1 and 3) [DB].

An adopted listing is seeded as in `test_health_fix_publish.py` (a published Kuinn listing whose
root version's origin is set to `import`, the W2-B adopt shape). Then, on the pipeline stub and the
in-process fake marketplace:

- a Listing Health fix of it is drafted, approved by a second member and published as one PATCH
  of `content.title` only, and the fix reaches `published` (`on_published` on an adopted listing);
- a whole regenerate of it (its version has `changed_paths` NULL) is approved and published as one
  PATCH of exactly the published -> approved text diff;
- D8 (A4): a version with no photos at all approves and publishes the text diff;
- review finding 1: with its images unchecked (compliance `pending`), the approve and the publish
  still go through, as one text PATCH, with no image hosted;
- a fix asked for over an edit that is not published is refused with the reason, alone or in bulk.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest
from app.repositories.uow import tenant_uow
from app.services.health_fix_requests import EDIT_NOT_PUBLISHED
from app.services.review import ReviewItem, approve_batch

from .conftest import LOCAL_HOSTS
from .health_support import run_fix
from .public_images_support import public_hosting
from .publish_support import PubWorld, pub, publish_and_run
from .review_support import OWNER, REVIEWER, Made, edited, run_job
from .test_health_fix_e2e_stub import _fix, _scan_listing, demo_defs, world
from .test_health_fix_publish import TEXT_ROOTS, _make_import_rooted
from .test_publish_attacks import _approved_with_image
from .test_status_sync_issues import _published
from .test_status_sync_job import _sku, _sync
from .test_status_sync_snapshots import SnapshotReads

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["demo_defs", "pub", "public_hosting", "world"]

JPEG = b"\xff\xd8\xff" + b"w2a-adopted" * 40

SCANS = "/api/v1/listing-health/scans"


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


def _content(pub: PubWorld, version_id: uuid.UUID) -> dict[str, Any]:
    body: dict[str, Any] = pub.scalar(
        "SELECT content_json FROM listing_versions WHERE id = %s", [version_id]
    )
    return body


def _diff(pub: PubWorld, published: uuid.UUID, approved: uuid.UUID) -> tuple[str, ...]:
    from app.services.publish_rules import adopted_patch_paths
    from mkos_schemas.listing import CanonicalListing

    return adopted_patch_paths(
        CanonicalListing.model_validate(_content(pub, published)),
        CanonicalListing.model_validate(_content(pub, approved)),
    )


def _one_patch(pub: PubWorld, before: int, sku: str) -> tuple[str, ...]:
    calls = pub.fake.calls[before:]
    assert len(calls) == 1, calls
    ((kind, per_sku),) = calls
    assert kind == "update" and list(per_sku) == [sku], calls
    paths = tuple(sorted(per_sku[sku]))
    assert paths and all(p.startswith(TEXT_ROOTS) for p in paths), paths
    assert not any("[" in p for p in paths), paths
    return paths


def _set_published_title(pub: PubWorld, version_id: uuid.UUID, title: str) -> None:
    """The marketplace's text differs from what Kuinn will draft (an adopted listing's
    published version is the imported one)."""
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE listing_versions SET content_json ="
            " jsonb_set(content_json, '{content,title}', to_jsonb(%s::text)) WHERE id = %s",
            [title, version_id],
        )


async def test_an_adopted_fix_is_one_title_patch_and_reaches_published(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    _make_import_rooted(pub, made.listing_id)
    world.titles[sku] = str(
        pub.scalar(
            "SELECT content_json #>> '{content,title}' FROM listing_versions WHERE id = %s",
            [made.version_id],
        )
    )
    await _sync(pub, made.listing_id)
    scan_id = await _scan_listing(api, pub, made.listing_id)
    requested = await api.post(
        f"{SCANS}/{scan_id}/fix",
        json={"issue_keys": ["t03:title_missing_fit"]},
        headers=pub.world.headers(OWNER),
    )
    assert requested.status_code == 202, requested.text
    fix_id = requested.json()["fix"]["id"]
    # the check job hands the deferred fix to its apply job, which drafts the version
    assert await run_fix(pub, uuid.UUID(requested.json()["fix"]["job_id"])) is not None
    drafted = _fix(pub, fix_id)["after_version_id"]
    assert drafted is not None
    approved = await _approve(pub, made.listing_id, drafted)
    assert approved.http_status == 200, approved
    assert _fix(pub, fix_id)["state"] == "approved"
    before = len(pub.fake.calls)
    await publish_and_run(api, pub, Made(made.listing_id, drafted, made.job_id))
    assert _one_patch(pub, before, sku) == ("content.title",)
    listing = pub.listing(made.listing_id)
    assert listing["status"] == "published" and listing["published_version_id"] == drafted
    assert _fix(pub, fix_id)["state"] == "published"


async def test_a_fix_over_an_unpublished_edit_says_to_publish_it_first(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    """One scan and "fix selected" answer the same sentence, never "scan again": a brought-in
    listing is scanned live, so a new scan would be refused too. Nothing is written."""
    made = await _published(api, pub)
    _make_import_rooted(pub, made.listing_id)
    await _sync(pub, made.listing_id)
    scan_id = await _scan_listing(api, pub, made.listing_id)
    await edited(api, pub.world, made)
    one = await api.post(f"{SCANS}/{scan_id}/fix", headers=pub.world.headers(OWNER))
    assert one.status_code == 409, one.text
    error = one.json()["error"]
    assert (error["type"], error["message"]) == ("INVALID_STATUS_TRANSITION", EDIT_NOT_PUBLISHED)
    assert error["details"][0]["loc"] == ["listing", "unpublished_edit"]
    bulk = await api.post(
        "/api/v1/listing-health/fixes",
        json={"items": [{"scan_id": str(scan_id)}]},
        headers=pub.world.headers(OWNER),
    )
    assert bulk.status_code == 202, bulk.text
    [item] = bulk.json()["data"]
    assert item["error_code"] == "INVALID_STATUS_TRANSITION" and item["fix_id"] is None
    assert item["message"] == EDIT_NOT_PUBLISHED
    assert pub.scalar("SELECT count(*) FROM optimization_versions") == 0


async def test_a_whole_regenerate_of_an_adopted_listing_patches_the_diff_only(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    """CD15: a whole regenerate's version has `changed_paths` NULL; the approve gates and the
    publish still use the published -> approved diff."""
    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    _make_import_rooted(pub, made.listing_id)
    _set_published_title(pub, made.version_id, "Imported marketplace title")
    response = await api.post(
        f"/api/v1/listings/{made.listing_id}/regenerate", headers=pub.world.headers(OWNER)
    )
    assert response.status_code == 202, response.text
    await run_job(uuid.UUID(response.json()["job_id"]))
    regen = pub.listing(made.listing_id)["current_version_id"]
    assert regen != made.version_id
    assert pub.scalar("SELECT changed_paths FROM listing_versions WHERE id = %s", [regen]) is None
    approved = await _approve(pub, made.listing_id, regen)
    assert approved.http_status == 200, approved
    expected = _diff(pub, made.version_id, regen)
    assert "content.title" in expected
    before = len(pub.fake.calls)
    await publish_and_run(api, pub, Made(made.listing_id, regen, made.job_id))
    assert _one_patch(pub, before, sku) == expected
    assert pub.listing(made.listing_id)["published_version_id"] == regen


async def test_d8_an_adopted_version_with_no_photos_approves_and_patches_text(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    _make_import_rooted(pub, made.listing_id)
    mine = await edited(api, pub.world, made)
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE listing_versions SET content_json = jsonb_set(content_json, '{images}',"
            " '[]'::jsonb) WHERE id IN (%s, %s)",
            [mine.version_id, made.version_id],
        )
    approved = await _approve(pub, made.listing_id, mine.version_id)
    assert approved.http_status == 200, approved
    before = len(pub.fake.calls)
    await publish_and_run(api, pub, mine)
    assert "content.title" in _one_patch(pub, before, sku)
    assert pub.listing(made.listing_id)["published_version_id"] == mine.version_id


async def test_unchecked_images_still_publish_one_text_patch(
    api: httpx.AsyncClient, pub: PubWorld, public_hosting: str
) -> None:
    """Review finding 1: T24 lets this version be approved (no image gate on an adopted listing);
    the publish neither pins nor hosts its images, since it never sends them. (No MRP is a unit
    case only: clearing it here would also move the rules run's facts pin.) The listing is seeded
    with one checked, stored image and first published through public hosting (a generated
    listing alone has no image)."""
    made, _image, _key = await _approved_with_image(pub, JPEG)
    await publish_and_run(api, pub, made)
    assert pub.listing(made.listing_id)["status"] == "published"
    sku = _sku(pub, made.listing_id)
    _make_import_rooted(pub, made.listing_id)
    mine = await edited(api, pub.world, made)
    images = [
        uuid.UUID(str(ref["image_id"])) for ref in _content(pub, mine.version_id).get("images", [])
    ]
    assert images, "the seeded listing carries images"
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        # unchecked, and no longer hosted (the first publish hosted it): a publish that hosted
        # images would write a public id again
        pub.conn.execute(
            "UPDATE images SET compliance_status = 'pending', image_report_json = NULL,"
            " public_id = NULL, public_written_at = NULL WHERE id = ANY(%s)",
            [images],
        )
    approved = await _approve(pub, made.listing_id, mine.version_id)
    assert approved.http_status == 200, approved
    hosted = "SELECT id, public_id, public_written_at FROM images WHERE id = ANY(%s) ORDER BY id"
    was_hosted = pub.rows(hosted, [images])
    before = len(pub.fake.calls)
    item = await publish_and_run(api, pub, mine)
    job = pub.job(item["job_id"])
    assert job["status"] == "succeeded", (job["status"], job["error_code"])
    assert "content.title" in _one_patch(pub, before, sku)
    assert pub.rows(hosted, [images]) == was_hosted  # no image was (re)hosted
