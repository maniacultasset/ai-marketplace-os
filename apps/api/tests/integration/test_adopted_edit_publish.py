"""v2-5 W2: a seller edit of a really adopted listing, approved by a second member and published
as one text PATCH [DB].

The other adopted publish tests flip the root of a full-facts Kuinn listing to `import`. Here the
listing is brought into Kuinn from a catalog read the way a seller's listing is: the product has
no color, fabric, gender, MRP or selling price. Those facts are never sent for an adopted listing
(`blocks_adopted`), so an edit of its text must not block on them, open questions for them, or
keep the approve from finding a usable run. A text error inside the edit still blocks.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from app.adapters.fake import _Stored

from .conftest import LOCAL_HOSTS
from .publish_support import PubWorld, pub, publish_and_run
from .review_support import OWNER, REVIEWER, Made, run_job
from .test_health_adopt_sync import CONTENT as _CONTENT
from .test_health_adopt_sync import _adopt, _snapshot, adopt_on
from .test_status_sync_snapshots import SnapshotReads

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["adopt_on", "pub"]

EDITOR = "operator@acme.test"


async def _adopted_live(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch
) -> tuple[uuid.UUID, uuid.UUID, str]:
    """A listing adopted from a sparse catalog read, its first status sync done (live)."""
    SnapshotReads(pub, monkeypatch)
    sku = f"ADOPT-{uuid.uuid4().hex[:8]}"
    out = await _adopt(api, pub, _snapshot(pub, sku))
    listing_id, version_id = uuid.UUID(out["listing_id"]), uuid.UUID(out["listing_version_id"])
    pub.fake._store[sku] = _Stored(listing_id=listing_id)
    job = pub.scalar(
        "SELECT id FROM job_runs WHERE listing_id = %s AND kind = 'listing_status_sync'"
        " AND status = 'queued'",
        [listing_id],
    )
    await run_job(job)
    assert pub.listing(listing_id)["status"] == "published"
    return listing_id, version_id, sku


async def _edit_title(
    api: httpx.AsyncClient, pub: PubWorld, listing_id: uuid.UUID, parent: uuid.UUID, title: str
) -> dict[str, Any]:
    current = pub.scalar("SELECT content_json FROM listing_versions WHERE id = %s", [parent])
    content = {**current["content"], "title": title}
    response = await api.patch(
        f"/api/v1/listings/{listing_id}/content",
        headers={**pub.world.headers(EDITOR), "If-Match": f'"{parent}"'},
        json={"content": content},
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def _approve(
    api: httpx.AsyncClient, pub: PubWorld, listing_id: uuid.UUID, version: Any
) -> Any:
    response = await api.post(
        "/api/v1/listings/approve",
        headers={**pub.world.headers(REVIEWER), "Idempotency-Key": str(uuid.uuid4())},
        json={
            "items": [
                {
                    "listing_id": str(listing_id),
                    "listing_version_id": str(version),
                    "decision": "approve",
                }
            ]
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["items"][0]


async def test_an_adopted_text_edit_skips_unsent_facts_and_publishes_one_patch(
    api: httpx.AsyncClient, pub: PubWorld, adopt_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing_id, version_id, sku = await _adopted_live(api, pub, monkeypatch)
    product_id = pub.listing(listing_id)["product_id"]
    edited = await _edit_title(api, pub, listing_id, version_id, "Navy Cotton Kurta, Straight Fit")
    # the facts the PATCH never sends (color, MRP, price...) neither block nor ask the seller
    assert edited["status"] in ("validated", "needs_review"), edited["status"]
    assert (
        pub.scalar(
            "SELECT count(*) FROM human_tasks WHERE product_id = %s AND status = 'open'",
            [product_id],
        )
        == 0
    )
    new_version = uuid.UUID(edited["current_version_id"])
    # a read re-checks a stale verdict, and a validate on demand re-checks it: both judge the
    # adopted listing the same way, so neither blocks it again
    read = await api.get(f"/api/v1/listings/{listing_id}", headers=pub.world.headers(REVIEWER))
    assert read.status_code == 200 and read.json()["status"] == edited["status"], read.text
    # review gap E: the detail's verdict agrees with the approve (the stored run keeps its
    # failed facts, so `blocking_count` still shows them)
    assert edited["validation"]["passed"] is True, edited["validation"]
    assert read.json()["validation"]["passed"] is True, read.json()["validation"]
    validated = await api.post(
        "/api/v1/listings/validate",
        headers=pub.world.headers(EDITOR),
        json={"listing_id": str(listing_id)},
    )
    assert validated.status_code == 200, validated.text
    assert validated.json()["passed"] is True, validated.json()
    assert pub.listing(listing_id)["status"] == edited["status"]
    assert (
        pub.scalar(
            "SELECT count(*) FROM listing_issues WHERE listing_id = %s AND status = 'open'"
            " AND severity = 'error'",
            [listing_id],
        )
        == 0
    )
    approved = await _approve(api, pub, listing_id, new_version)
    assert approved["http_status"] == 200, approved
    before = len(pub.fake.calls)
    await publish_and_run(api, pub, Made(listing_id, new_version, None))  # type: ignore[arg-type]
    calls = pub.fake.calls[before:]
    assert len(calls) == 1, calls
    ((kind, per_sku),) = calls
    assert kind == "update" and list(per_sku) == [sku], calls
    assert tuple(per_sku[sku]) == ("content.title",), per_sku
    listing = pub.listing(listing_id)
    assert listing["status"] == "published" and listing["published_version_id"] == new_version
    # V2 week 2 T60: the record of the send holds the patched text alone
    from app.adapters.storage import get_storage, submissions_bucket

    key = pub.submissions(listing_id)[-1]["payload_storage_key"]
    record = json.loads(await get_storage().get(submissions_bucket(), key))["sent"]["items"]
    assert {s: set(one["attributes"]) for s, one in record.items()} == {sku: {"item_name"}}
    assert record[sku]["images"] == []


async def test_an_adopted_edit_still_blocks_on_an_error_in_its_own_text(
    api: httpx.AsyncClient, pub: PubWorld, adopt_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    listing_id, version_id, _sku = await _adopted_live(api, pub, monkeypatch)
    # a title past Amazon's length cap is an error on `content.title`, the path the PATCH sends
    edited = await _edit_title(api, pub, listing_id, version_id, "Navy Cotton Kurta " * 25)
    assert edited["status"] == "blocked", edited["status"]
    approved = await _approve(api, pub, listing_id, edited["current_version_id"])
    assert approved["http_status"] == 409, approved


def _open_user_action(pub: PubWorld, listing_id: uuid.UUID) -> list[Any]:
    rows: list[Any] = pub.rows(
        "SELECT source, field_path FROM listing_issues WHERE listing_id = %s AND status = 'open'"
        " AND severity = 'error' AND retry_class = 'user_action' ORDER BY field_path",
        [listing_id],
    )
    return rows


async def test_t4_an_adopted_regenerate_without_mrp_is_approvable_and_one_patch(
    api: httpx.AsyncClient, pub: PubWorld, adopt_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review gap A: a regenerate (the V1 path a Listing Health fix of a blocked listing takes)
    of a listing adopted with no MRP, price or colour saves a version the PATCH can carry: no
    `blocked`, no open seller-action row for the publish gate, then one text PATCH."""
    listing_id, version_id, sku = await _adopted_live(api, pub, monkeypatch)
    response = await api.post(
        f"/api/v1/listings/{listing_id}/regenerate", headers=pub.world.headers(OWNER)
    )
    assert response.status_code == 202, response.text
    await run_job(uuid.UUID(response.json()["job_id"]))
    listing = pub.listing(listing_id)
    regen = listing["current_version_id"]
    assert regen != version_id
    assert listing["status"] == "needs_review", (listing["status"], listing["status_reason"])
    assert _open_user_action(pub, listing_id) == []
    product_id = listing["product_id"]
    assert (
        pub.scalar(
            "SELECT count(*) FROM human_tasks WHERE product_id = %s AND status = 'open'",
            [product_id],
        )
        == 0
    )
    approved = await _approve(api, pub, listing_id, regen)
    assert approved["http_status"] == 200, approved
    before = len(pub.fake.calls)
    await publish_and_run(api, pub, Made(listing_id, regen, None))  # type: ignore[arg-type]
    calls = pub.fake.calls[before:]
    assert len(calls) == 1, calls
    ((kind, per_sku),) = calls
    assert kind == "update" and list(per_sku) == [sku], calls
    assert per_sku[sku] and all(
        p.startswith(("content.", "keywords.", "attributes.")) for p in per_sku[sku]
    ), per_sku
    listing = pub.listing(listing_id)
    assert listing["status"] == "published" and listing["published_version_id"] == regen


async def test_an_adopted_publish_whose_facts_changed_waits_in_review_not_blocked(
    api: httpx.AsyncClient, pub: PubWorld, adopt_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The facts-changed path at publish (`publish_outcome.revalidate`) judges an adopted
    listing as its approve does: the seller facts its PATCH never sends (MRP, price, colour)
    do not block it, so it goes back to `needs_review` with its approval voided, not `blocked`."""
    from .publish_support import publish_one
    from .test_publish_job_paths import _run_tolerant

    listing_id, version_id, _sku = await _adopted_live(api, pub, monkeypatch)
    edited = await _edit_title(api, pub, listing_id, version_id, "Navy Cotton Kurta, Straight Fit")
    new_version = uuid.UUID(edited["current_version_id"])
    approved = await _approve(api, pub, listing_id, new_version)
    assert approved["http_status"] == 200, approved
    before = len(pub.fake.calls)
    item = await publish_one(api, pub, Made(listing_id, new_version, None))  # type: ignore[arg-type]
    assert item["http_status"] == 202, item
    product_id = pub.listing(listing_id)["product_id"]
    pub.conn.execute("UPDATE products SET title = title || ' v2' WHERE id = %s", [product_id])
    await _run_tolerant(item["job_id"])
    job = pub.job(item["job_id"])
    assert (job["status"], job["error_code"]) == ("failed", "FACTS_CHANGED_SINCE_APPROVAL")
    assert pub.fake.calls[before:] == []
    listing = pub.listing(listing_id)
    assert listing["status"] == "needs_review", (listing["status"], listing["status_reason"])
    assert listing["approved_version_id"] is None


# Amazon's keyword budget as the stored definition gives it: only `generic_keyword`, one value
# of at most 250 UTF-8 bytes (the search then the hidden terms, joined by a space)
KEYWORD_BUDGET: dict[str, Any] = {
    "type": "object",
    "properties": {
        "generic_keyword": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"value": {"type": "string", "maxUtf8ByteLength": 250}},
            },
        }
    },
}
# 30 published search terms, 239 UTF-8 bytes joined
LONG_PUBLISHED_TERMS = " ".join(f"kurta{i:02d}" for i in range(30))
# the regenerate's new hidden terms, 65 bytes joined: under the budget on their own, over it
# with the published search terms (239 + 1 + 65 = 305)
NEW_HIDDEN_TERMS = [f"cottonset{i}" for i in range(6)]


async def _regenerate_with_hidden_terms(
    api: httpx.AsyncClient, pub: PubWorld, monkeypatch: pytest.MonkeyPatch, terms: str
) -> tuple[uuid.UUID, Any]:
    """A listing adopted with `terms` as its backend keywords and made live, then regenerated
    with the stub returning `NEW_HIDDEN_TERMS` and no search terms (so the published ones are
    kept), under a stored definition with Amazon's keyword budget."""
    from app.adapters.amazon import schema_check
    from mkos_pipeline import graph

    from .ptd_support import store

    schema_check.clear_cache()
    store(pub.conn, KEYWORD_BUDGET)
    SnapshotReads(pub, monkeypatch)
    sku = f"ADOPT-{uuid.uuid4().hex[:8]}"
    content = {**_CONTENT, "backend_terms": terms}
    out = await _adopt(api, pub, _snapshot(pub, sku, content=content))
    listing_id = uuid.UUID(out["listing_id"])
    pub.fake._store[sku] = _Stored(listing_id=listing_id)
    sync = pub.scalar(
        "SELECT id FROM job_runs WHERE listing_id = %s AND kind = 'listing_status_sync'"
        " AND status = 'queued'",
        [listing_id],
    )
    await run_job(sync)
    assert pub.listing(listing_id)["status"] == "published"
    build = graph.build_listing

    def with_hidden_terms(*args: Any, **kwargs: Any) -> Any:
        built = build(*args, **kwargs)
        keywords = built.keywords.model_copy(update={"hidden_terms": NEW_HIDDEN_TERMS})
        return built.model_copy(update={"keywords": keywords})

    monkeypatch.setattr(graph, "build_listing", with_hidden_terms)
    response = await api.post(
        f"/api/v1/listings/{listing_id}/regenerate", headers=pub.world.headers(OWNER)
    )
    assert response.status_code == 202, response.text
    await run_job(uuid.UUID(response.json()["job_id"]))
    regen = pub.listing(listing_id)["current_version_id"]
    saved = pub.scalar("SELECT content_json FROM listing_versions WHERE id = %s", [regen])
    # the published search terms are kept next to the new hidden terms
    assert saved["keywords"]["search_terms"] == terms.split()
    assert saved["keywords"]["hidden_terms"] == NEW_HIDDEN_TERMS
    schema_check.clear_cache()
    return listing_id, regen


async def test_an_adopted_regenerate_over_the_keyword_budget_with_kept_search_terms_blocks(
    api: httpx.AsyncClient, pub: PubWorld, adopt_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Amazon gets both keyword lists as one `generic_keyword` value. A regenerate that leaves
    the published search terms out keeps them (`keep_published_text`), so the saved version
    sends them with its new hidden terms. The marketplace check judges that saved content, so a
    joined value over the byte budget blocks the version with an open error on the keyword paths,
    and the approve refuses it (409)."""
    listing_id, regen = await _regenerate_with_hidden_terms(
        api, pub, monkeypatch, LONG_PUBLISHED_TERMS
    )
    listing = pub.listing(listing_id)
    assert listing["status"] == "blocked", listing["status"]
    errors = pub.rows(
        "SELECT field_path, error_code FROM listing_issues WHERE listing_id = %s"
        " AND status = 'open' AND severity = 'error' AND listing_version_id = %s",
        [listing_id, regen],
    )
    assert ("keywords.hidden_terms", "BYTE_BUDGET_EXCEEDED") in errors, errors
    approved = await _approve(api, pub, listing_id, regen)
    assert approved["http_status"] == 409, approved
    assert pub.listing(listing_id)["approved_version_id"] is None


async def test_an_adopted_regenerate_within_the_keyword_budget_is_approvable(
    api: httpx.AsyncClient, pub: PubWorld, adopt_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The control: short published search terms plus the same new hidden terms fit the budget,
    so the same regenerate under the same definition is approvable."""
    listing_id, regen = await _regenerate_with_hidden_terms(api, pub, monkeypatch, "kurta cotton")
    assert pub.listing(listing_id)["status"] == "needs_review"
    approved = await _approve(api, pub, listing_id, regen)
    assert approved["http_status"] == 200, approved
