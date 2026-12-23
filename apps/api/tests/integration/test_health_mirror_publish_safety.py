"""Release 2b (the real health engine): a scan whose report carries an error-level (Critical) issue
never blocks the V1 publish gate (0004/09_publish_gate and the publish route) and never changes a
listing's status, on an approved draft and on a published listing. Engine-neutral: each Critical
issue is a backend-owned finding (C03 on the draft, C02 on the snapshot) that every engine echoes
as a hard gate, so the same test runs on the stub and on the real engine.

- Draft: an approved listing, then a brand rule its approved title now breaks; a manual scan of
  the approved version mirrors an open `error` row on that very version (the gate's
  `listing_version_id = approved_version_id` shape), but `ai_correct`, never `user_action`. The
  listing keeps its status and versions, and the publish route queues and runs the publish.
- Published: a published listing whose synced snapshot carries a blocking marketplace issue; a
  manual scan of it mirrors an open `error` row (C02 is the seller's, so `user_action`; the gate
  still never matches it, as a snapshot row has no version) and leaves the status and every version id as they were; an edit, approve and publish of the
  next version still goes through.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from app.adapters.amazon.snapshot import normalise_item
from app.repositories.uow import tenant_uow
from app.services.review import ReviewItem, approve_batch

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import CATEGORY
from .health_support import enqueue_scan, seed_defs, switch
from .publish_support import PubWorld, approved, pub, publish_and_run
from .review_support import REVIEWER, Made, edited, run_job
from .test_status_sync_job import _sku, _sync
from .test_status_sync_snapshots import IN, SnapshotReads

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub"]

OWNER = "owner@acme.test"
SCANS = "/api/v1/listing-health/scans"
# an Amazon item issue that blocks the offer: the snapshot's C02 fails, a hard gate (Critical)
BLOCKING = {
    "code": "90220",
    "message": "The item_name field is required.",
    "severity": "ERROR",
    "attributeNames": ["item_name"],
    "categories": ["MISSING_ATTRIBUTE"],
}
STATE = (
    "status",
    "status_reason",
    "approved_version_id",
    "current_version_id",
    "published_version_id",
    "live_version_id",
)


@pytest.fixture
def demo_defs(pub: PubWorld) -> Iterator[str]:
    seed_defs(pub.conn, CATEGORY)
    yield CATEGORY
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        for table in ("evaluation_checks", "evaluation_dimensions"):
            pub.conn.execute(
                f"DELETE FROM {table} WHERE marketplace = 'amazon' AND category = %s",  # noqa: S608
                [CATEGORY],
            )


@pytest.fixture
def brand_rule(pub: PubWorld) -> Iterator[Any]:
    """`add(term)`: an acme brand rule banning `term` in the demo category's title (a category
    rule, so it never collides with the seed's brand rule), removed afterwards (the shared demo
    tenant must not keep it; a test arrangement with triggers off)."""
    made: list[uuid.UUID] = []

    def add(term: str) -> uuid.UUID:
        body = f.rule_def(
            "banned_terms",
            terms=[term],
            pack="brand",
            error_code="BANNED_TERM",
            message="the title uses a banned term",
        )
        rule = f.rule(pub.conn, pub.world.tenant("acme"), category=CATEGORY, rule_def=body)
        made.append(rule)
        return rule

    yield add
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        for rule in made:
            pub.conn.execute("DELETE FROM rules WHERE id = %s", [rule])


@pytest.fixture
def world(pub: PubWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str) -> SnapshotReads:
    import app.workers.status_sync as sync_worker

    settings = switch(monkeypatch)
    reads = SnapshotReads(pub, monkeypatch)
    monkeypatch.setattr(sync_worker, "get_settings", lambda: settings)
    return reads


def _state(pub: PubWorld, listing: uuid.UUID) -> dict[str, Any]:
    row = pub.listing(listing)
    return {column: row[column] for column in STATE}


def _health_rows(pub: PubWorld, listing: uuid.UUID) -> list[tuple[Any, ...]]:
    return pub.rows(
        "SELECT severity, retry_class, listing_version_id, error_code FROM listing_issues"
        " WHERE listing_id = %s AND source = 'health' AND status = 'open' ORDER BY dedupe_key",
        [listing],
    )


def _gate_rows(pub: PubWorld, listing: uuid.UUID) -> int:
    """Open rows the publish gate refuses on (its predicate, 0004/09)."""
    return int(
        pub.scalar(
            "SELECT count(*) FROM listing_issues i JOIN listings l ON l.id = i.listing_id"
            " WHERE i.listing_id = %s AND i.status = 'open' AND i.severity = 'error'"
            " AND i.retry_class = 'user_action' AND i.listing_version_id = l.approved_version_id",
            [listing],
        )
    )


def _title(pub: PubWorld, version: uuid.UUID) -> str:
    return str(
        pub.scalar(
            "SELECT content_json #>> '{content,title}' FROM listing_versions WHERE id = %s",
            [version],
        )
    )


def _scan_row(pub: PubWorld, scan_id: Any) -> dict[str, Any]:
    cur = pub.conn.execute(
        "SELECT status, band, hard_gates, listing_version_id, snapshot_id FROM health_scans"
        " WHERE id = %s",
        [scan_id],
    )
    names = [d.name for d in cur.description or ()]
    row = cur.fetchone()
    assert row is not None
    return dict(zip(names, row, strict=True))


async def test_a_critical_draft_scan_leaves_the_approved_listing_publishable(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads, brand_rule: Any
) -> None:
    made = await approved(pub)
    before = _state(pub, made.listing_id)
    assert before["status"] == "approved"
    assert before["approved_version_id"] == before["current_version_id"] == made.version_id
    brand_rule(_title(pub, made.version_id).split()[0])
    job, scan_id = await enqueue_scan(
        pub.world.tenant("acme"), version=made.version_id, listing=made.listing_id
    )
    await run_job(job)
    scan = _scan_row(pub, scan_id)
    assert scan["status"] == "succeeded", scan
    assert scan["band"] == "critical" and "C03" in scan["hard_gates"], scan
    # the Critical C03 reached the Inbox as an error on the approved version itself, advisory
    rows = _health_rows(pub, made.listing_id)
    assert ("error", "ai_correct", made.version_id, "BANNED_TERM") in rows, rows
    assert all(r[1] != "user_action" for r in rows), rows
    assert _gate_rows(pub, made.listing_id) == 0
    assert _state(pub, made.listing_id) == before
    item = await publish_and_run(api, pub, made)
    assert (
        pub.scalar("SELECT kind FROM job_runs WHERE id = %s", [uuid.UUID(item["job_id"])])
        == "listing_publish"
    )
    after = pub.listing(made.listing_id)
    assert after["status"] == "published", after["status_reason"]
    assert after["published_version_id"] == made.version_id


async def test_a_critical_snapshot_scan_leaves_the_published_listing_alone(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    made = await approved(pub)
    await publish_and_run(api, pub, made)
    sku = _sku(pub, made.listing_id)
    body = world.body(sku)
    body["issues"] = [BLOCKING]
    normalised = normalise_item(body, marketplace_id=IN, secrets=())
    assert normalised is not None
    world.override[sku] = normalised
    await _sync(pub, made.listing_id)
    snapshot = pub.scalar(
        "SELECT id FROM listing_snapshots WHERE listing_id = %s ORDER BY fetched_at DESC LIMIT 1",
        [made.listing_id],
    )
    assert snapshot is not None
    before = _state(pub, made.listing_id)
    created = await api.post(
        SCANS,
        json={"targets": [{"listing_id": str(made.listing_id)}]},
        headers=pub.world.headers(OWNER),
    )
    assert created.status_code == 202, created.text
    scan_id = created.json()["data"][0]["id"]
    job = pub.scalar(
        "SELECT id FROM job_runs WHERE entity_id = %s AND kind = 'health_scan'", [scan_id]
    )
    await run_job(job)
    scan = _scan_row(pub, scan_id)
    assert scan["status"] == "succeeded" and scan["snapshot_id"] == snapshot, scan
    assert scan["band"] == "critical" and "C02" in scan["hard_gates"], scan
    rows = _health_rows(pub, made.listing_id)
    assert [r[:3] for r in rows] == [("error", "user_action", None)], rows
    assert _gate_rows(pub, made.listing_id) == 0
    assert _state(pub, made.listing_id) == before
    # the next version still goes through review and the publish gate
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
    await publish_and_run(api, pub, Made(made.listing_id, mine.version_id, made.job_id))
    after = pub.listing(made.listing_id)
    assert after["status"] == "published", after["status_reason"]
    assert after["published_version_id"] == mine.version_id
