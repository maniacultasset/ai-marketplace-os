"""v2-6 (Week 2; AC11; maker-checker) [DB]: the member who applies keywords is the new version's
editor, so the approve refuses them (`MAKER_CHECKER_VIOLATION`, even for an owner) and a second
member approves it. A system principal cannot apply: the route needs a member, and the version
always names that member as its editor."""

from __future__ import annotations

import uuid

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world, pin_current_template, set_status
from .review_support import Made, item, only_item, post_approve
from .test_keywords_listing_api import keywords_on
from .test_listings_content_patch_api import ATTRS, CLEAN

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["gen_world", "keywords_on"]

# the owner may both edit and approve, so only maker-checker can refuse the applier (an operator
# holds no `listing:approve` at all); `owner_self_approval` is off in the demo brand
OWNER = "owner@acme.test"
REVIEWER = "reviewer@acme.test"


async def test_the_applier_cannot_approve_a_second_member_can(
    api: httpx.AsyncClient, gen_world: GenWorld, keywords_on: None
) -> None:
    listing_id = gen_world.listing_of(gen_world.product("acme", "KURTA-001"))
    assert listing_id is not None
    set_status(gen_world, listing_id, "validated")
    version = gen_world.listing(listing_id)["current_version_id"]
    pin_current_template(gen_world, version)
    # the owner first edits the copy to a clean, validated one (the content-edit suite's body),
    # so the keyword version below re-checks as `validated` and the approve reaches maker-checker
    owner = gen_world.headers(OWNER)
    owner.pop("Idempotency-Key")
    patched = await api.patch(
        f"/api/v1/listings/{listing_id}/content",
        headers={**owner, "If-Match": f'"{version}"'},
        json={"content": CLEAN, "attributes": ATTRS},
    )
    assert patched.status_code == 200, patched.text
    version = uuid.UUID(patched.json()["current_version_id"])
    set_id = f.listing_keyword_set(gen_world.conn, gen_world.tenant("acme"), listing_id, version)
    response = await api.post(
        f"/api/v1/keywords/listings/{listing_id}/apply",
        headers=gen_world.headers(OWNER),
        json={
            "keyword_set_id": str(set_id),
            "based_on_version_id": str(version),
            "terms": ["summer shirt"],
        },
    )
    assert response.status_code == 200, response.text
    new = uuid.UUID(response.json()["version_id"])
    editor = gen_world.scalar("SELECT edited_by_user_id FROM listing_versions WHERE id = %s", [new])
    assert editor == gen_world.user(OWNER)
    made = Made(listing_id, new, uuid.uuid4())  # no job: an edit version
    assert gen_world.listing(listing_id)["status"] == "validated"
    own = only_item(await post_approve(api, gen_world, OWNER, [item(made)]))
    assert own["error"]["error_code"] == "MAKER_CHECKER_VIOLATION"
    assert gen_world.listing(listing_id)["approved_version_id"] is None
    # a second member (neither the keyword version's editor nor its maker) approves it
    approved = only_item(await post_approve(api, gen_world, REVIEWER, [item(made)]))
    assert approved["http_status"] == 200, approved
    assert gen_world.listing(listing_id)["approved_version_id"] == new
