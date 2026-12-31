"""An update of a listing on sale carries only the photos that changed in Kuinn [DB].

The marketplace keeps its own copy of a photo under another address, so what it shows cannot be
compared: what Kuinn last sent decides. Real photos in the store, the real adapter and client on the
fake marketplace."""

from __future__ import annotations

import hashlib
import json
import uuid

import httpx
import pytest
from app.adapters.storage import get_storage, images_bucket, submissions_bucket

from .conftest import LOCAL_HOSTS
from .failure_support import AmzWorld, amz
from .images_support import image_row
from .public_images_support import public_hosting, put_clean
from .review_support import Made, generated
from .test_approve_image_gate import _report, _store, _with_images
from .test_corrected_fact_resend import _approve
from .test_family_stop_points import Line, line
from .test_first_refusals import _sku
from .test_first_send_existing_sku import _send
from .test_publish_identifiers import _stored
from .test_sent_check_api import _on
from .test_status_sync_not_buyable import _sync
from .test_update_keeps_outside_changes import PHOTO, _carried, _write

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["_on", "amz", "line", "public_hosting"]


async def _photo(amz: AmzWorld, made: Made) -> uuid.UUID:
    """One more checked photo of the product, with a public copy."""
    world = amz.pub.world
    data = b"\xff\xd8\xff" + uuid.uuid4().bytes * 64
    tenant, product = world.tenant("acme"), world.listing(made.listing_id)["product_id"]
    image = image_row(world.conn, tenant, product, slot="secondary")
    key = world.scalar("SELECT storage_key FROM images WHERE id = %s", [image])
    await get_storage().put(images_bucket(), key, data, "image/jpeg")
    await _store(world, "acme", image, _report(image))
    world.conn.execute(
        "UPDATE images SET content_hash = %s WHERE id = %s",
        [hashlib.sha256(data).hexdigest(), image],
    )
    await put_clean(tenant, product, image, data, world.conn)
    return image


async def _shows(api: httpx.AsyncClient, amz: AmzWorld, made: Made, *photos: uuid.UUID) -> Made:
    """The version with these photos in this order, approved."""
    newer = _with_images(amz.pub.world, made, list(photos))
    assert (await _approve(api, amz, newer))["http_status"] == 200
    return newer


async def _from_before_the_record(amz: AmzWorld, made: Made) -> None:
    """The file of the newest send as an older release wrote it: without what went out."""
    key = amz.pub.submissions(made.listing_id)[-1]["payload_storage_key"]
    body = json.loads(await get_storage().get(submissions_bucket(), key))
    del body["sent"]
    raw = json.dumps(body).encode()
    await get_storage().put(submissions_bucket(), key, raw, "application/json")


@pytest.mark.parametrize("recorded", [True, False], ids=["recorded", "before the record"])
async def test_only_the_photos_that_changed_go(
    api: httpx.AsyncClient, amz: AmzWorld, line: Line, public_hosting: str, recorded: bool
) -> None:
    made = await generated(amz.pub.world)
    one, two, three, four = [await _photo(amz, made) for _ in range(4)]
    version = await _shows(api, amz, made, one, two, three)
    sku = _sku(amz.pub, version)
    await _send(api, amz, version)
    amz.state.spapi_get[sku], amz.state.spapi_stock[sku] = "buyable", [5]
    await _sync(amz.pub, made.listing_id)
    held = _stored(amz, sku)
    (second,) = [name for name in held if name.endswith("locator_1")]
    (third,) = [name for name in held if name.endswith("locator_2")]
    assert len([name for name in held if PHOTO in name]) == 3
    if not recorded:
        await _from_before_the_record(amz, version)
    theirs = [{"media_location": "https://m.media-amazon.com/images/I/theirs.jpg"}]
    held[second] = theirs

    async def carried(newer: Made) -> set[str]:
        await _send(api, amz, newer)
        return {name for name in _carried(line, sku) if PHOTO in name}

    # texts only, twice: the photo the seller changed there stays
    for title in ("A new title", "A second title"):
        version = await _write(api, amz, version, title=title)
        assert await carried(version) == set()
        assert _stored(amz, sku)[second] == theirs

    for photos, goes in (
        ((one, two, four), {third}),  # one replaced
        ((one, four), {second}),  # one removed: the next moves up, the last slot is not cleared
        ((one, four, three), {third}),  # and it is back
        ((one, three, four), {second, third}),  # another order
    ):
        version = await _shows(api, amz, version, *photos)
        assert await carried(version) == goes, photos
