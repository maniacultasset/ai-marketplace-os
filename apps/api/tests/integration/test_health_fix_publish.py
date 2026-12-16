"""v2-5 W2-A T37 + T33 adopted cases (AC9, AC11, AC17; PLAN D6, D8, CD5, CD14) [DB].

No adopt route exists yet (W2-B), so an adopted listing is seeded through SQL: a Kuinn listing is
generated, approved and published on the in-process `FakeAdapter`, then its root version's origin
is set to `import` (the shape W2-B's adopt writes). From then on:

- a manual edit approved by a second member publishes as exactly one PATCH (`update_listing`
  with fields) of the published -> approved text diff for its one SKU: no create, no image, fact
  or price path;
- with every V2 switch off the same holds (CD14);
- an approved version whose text equals the published one fails the job
  `DUPLICATE_SUBMISSION_BLOCKED` with no marketplace call (CD5);
- a Kuinn listing (not import-rooted) still publishes the V1 way (a full update).
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, approved, pub, publish_and_run
from .review_support import REVIEWER, Made, edited

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub"]

TEXT_ROOTS = ("content.", "keywords.", "attributes.")


def _make_import_rooted(pub: PubWorld, listing_id: uuid.UUID) -> None:
    """The W2-B adopt shape on an existing listing: its root version came from an import."""
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE listing_versions SET origin = 'import'"
            " WHERE listing_id = %s AND parent_version_id IS NULL",
            [listing_id],
        )
    assert (
        pub.scalar(
            "SELECT count(*) FROM listing_versions WHERE listing_id = %s"
            " AND origin = 'import' AND parent_version_id IS NULL",
            [listing_id],
        )
        == 1
    )


def _sku(pub: PubWorld, listing_id: uuid.UUID) -> str:
    return str(
        pub.scalar("SELECT seller_sku FROM listing_items WHERE listing_id = %s", [listing_id])
    )


async def _published(pub: PubWorld, api: httpx.AsyncClient) -> Made:
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    assert pub.listing(made.listing_id)["published_version_id"] == made.version_id
    return made


async def _approve_edit(api: httpx.AsyncClient, pub: PubWorld, made: Made) -> Made:
    from app.repositories.uow import tenant_uow
    from app.services.review import ReviewItem, approve_batch

    mine = await edited(api, pub.world, made)
    principal = pub.world.principal(REVIEWER)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        outcome = await approve_batch(
            uow,
            principal,
            [ReviewItem(made.listing_id, mine.version_id, "approve")],
            http_key=str(uuid.uuid4()),
        )
    assert outcome.items[0].http_status == 200, outcome.items[0]
    return mine


def _assert_one_text_patch(pub: PubWorld, before: int, sku: str) -> list[str]:
    calls = pub.fake.calls[before:]
    assert len(calls) == 1, calls
    ((kind, per_sku),) = calls
    assert kind == "update"
    assert list(per_sku) == [sku]
    paths: list[str] = list(per_sku[sku])
    assert paths and "content.title" in paths
    assert all(p.startswith(TEXT_ROOTS) for p in paths), paths
    assert not any("[" in p for p in paths), paths
    return paths


async def test_adopted_listing_edit_publishes_one_patch_of_the_diff(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await _published(pub, api)
    sku = _sku(pub, made.listing_id)
    _make_import_rooted(pub, made.listing_id)
    mine = await _approve_edit(api, pub, made)
    before = len(pub.fake.calls)
    await publish_and_run(api, pub, mine)
    _assert_one_text_patch(pub, before, sku)
    (last,) = [
        s for s in pub.submissions(made.listing_id) if s["listing_version_id"] == mine.version_id
    ]
    assert last["operation"] == "patch"
    assert pub.listing(made.listing_id)["published_version_id"] == mine.version_id


async def test_adopted_listing_stays_patch_only_with_every_switch_off(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import get_settings
    from app.core.flags import V2_SWITCHES

    for name in V2_SWITCHES:
        monkeypatch.setenv(name, "false")
    get_settings.cache_clear()
    try:
        settings = get_settings()
        assert all(getattr(settings, n.lower()) == "off" for n in V2_SWITCHES)
        made = await _published(pub, api)
        sku = _sku(pub, made.listing_id)
        _make_import_rooted(pub, made.listing_id)
        mine = await _approve_edit(api, pub, made)
        before = len(pub.fake.calls)
        await publish_and_run(api, pub, mine)
        _assert_one_text_patch(pub, before, sku)
    finally:
        get_settings.cache_clear()


async def test_adopted_listing_with_no_text_change_sends_nothing(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await _published(pub, api)
    _make_import_rooted(pub, made.listing_id)
    mine = await _approve_edit(api, pub, made)
    # the published version now carries the approved text: the diff is empty
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE listing_versions SET content_json ="
            " (SELECT content_json FROM listing_versions WHERE id = %s) WHERE id = %s",
            [mine.version_id, made.version_id],
        )
    before = len(pub.fake.calls)
    item = await publish_and_run(api, pub, mine)
    job: dict[str, Any] = pub.job(item["job_id"])
    assert job["status"] == "failed"
    assert job["error_code"] == "DUPLICATE_SUBMISSION_BLOCKED"
    assert pub.fake.calls[before:] == []


async def test_kuinn_listing_edit_still_publishes_the_v1_way(
    api: httpx.AsyncClient, pub: PubWorld
) -> None:
    made = await _published(pub, api)
    sku = _sku(pub, made.listing_id)
    mine = await _approve_edit(api, pub, made)
    before = len(pub.fake.calls)
    await publish_and_run(api, pub, mine)
    ((kind, per_sku),) = pub.fake.calls[before:]
    assert kind == "update"
    # V1: the whole submitted set, facts included (not the text diff)
    assert any(p.startswith("facts.") for p in per_sku[sku]), per_sku
