"""v2-5 T37/T38 (AC9-AC13, AC20; Kuinn draft path): end to end on the pipeline stub and the
in-process fake marketplace, as app_rw.

A published Kuinn listing is synced (a `status_sync` snapshot), scanned through the API, fixed
(`POST .../fix`), the fix job drafts a version, a second member approves it (the fix `approved`),
it is published to the fake (the fix `published`), and the next sync records a forced
`fix_verify` snapshot:

- the marketplace shows the fix -> a verify scan is queued; its end marks the fix
  `verified_live` (the targeted check no longer fails);
- the marketplace never shows it -> the fix waits; past the 72 h window the next sync marks it
  `verify_failed` with one inert `FIX_VERIFY_FAILED` Inbox warning, which a later manual scan of
  the listing does not close (B7).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from app.repositories.uow import tenant_uow
from app.services.review import ReviewItem, approve_batch
from app.workers import fix_seam, health_seam

from .conftest import LOCAL_HOSTS
from .generation_support import CATEGORY
from .health_support import seed_defs, switch
from .publish_support import PubWorld, pub, publish_and_run
from .review_support import REVIEWER, Made, run_job
from .test_status_sync_issues import _published
from .test_status_sync_job import _sku, _sync
from .test_status_sync_snapshots import SnapshotReads

pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)
__all__ = ["pub"]

OWNER = "owner@acme.test"
SCANS = "/api/v1/listing-health/scans"
FIXED = " Straight Fit"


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
def world(pub: PubWorld, monkeypatch: pytest.MonkeyPatch, demo_defs: str) -> Iterator[Any]:
    """Listing Health on for the API, the scan worker and the sync; the fix seam answers the
    stub's fix with a claim-free title (the golden suggestion's "Organic" is refused by the
    rules without evidence, which would block the version)."""
    import app.workers.status_sync as sync_worker
    from mkos_pipeline.fix import propose_fix

    settings = switch(monkeypatch)
    reads = SnapshotReads(pub, monkeypatch)
    monkeypatch.setattr(sync_worker, "get_settings", lambda: settings)

    async def clean(request: Any, credentials: Any) -> Any:
        result = await propose_fix(request, credentials)
        changes = [
            c.model_copy(update={"after": f"{c.before}{FIXED}"})
            for c in result.changes
            if c.field_path == "content.title"
        ]
        return result.model_copy(update={"changes": changes})

    monkeypatch.setattr(fix_seam, "call_propose_fix", clean)
    yield reads


def _read(pub: PubWorld) -> dict[str, str]:
    out = pub.world.headers(OWNER)
    out.pop("Idempotency-Key", None)
    return out


def _fix(pub: PubWorld, fix_id: str) -> dict[str, Any]:
    cur = pub.conn.execute("SELECT * FROM optimization_versions WHERE id = %s", [fix_id])
    names = [d.name for d in cur.description or ()]
    row = cur.fetchone()
    assert row is not None
    return dict(zip(names, row, strict=True))


async def _scan_listing(api: httpx.AsyncClient, pub: PubWorld, listing: uuid.UUID) -> str:
    created = await api.post(
        SCANS, json={"targets": [{"listing_id": str(listing)}]}, headers=pub.world.headers(OWNER)
    )
    assert created.status_code == 202, created.text
    scan = created.json()["data"][0]
    job = pub.scalar(
        "SELECT id FROM job_runs WHERE entity_id = %s AND kind = 'health_scan'", [scan["id"]]
    )
    await run_job(job)
    assert pub.scalar("SELECT status FROM health_scans WHERE id = %s", [scan["id"]]) == "succeeded"
    return str(scan["id"])


async def _published_fix(
    api: httpx.AsyncClient, pub: PubWorld, reads: SnapshotReads
) -> tuple[Made, str, str, str]:
    """A published listing with a fix published to the fake: (made, sku, fix id, new title)."""
    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    title = pub.scalar(
        "SELECT content_json #>> '{content,title}' FROM listing_versions WHERE id = %s",
        [made.version_id],
    )
    reads.titles[sku] = title
    await _sync(pub, made.listing_id)
    scan_id = await _scan_listing(api, pub, made.listing_id)
    requested = await api.post(
        f"{SCANS}/{scan_id}/fix",
        json={"issue_keys": ["t03:title_missing_fit"]},
        headers=pub.world.headers(OWNER),
    )
    assert requested.status_code == 202, requested.text
    fix_id = requested.json()["fix"]["id"]
    await run_job(uuid.UUID(requested.json()["fix"]["job_id"]))
    fix = _fix(pub, fix_id)
    assert fix["state"] == "proposed" and fix["after_version_id"] is not None
    assert pub.listing(made.listing_id)["status"] == "needs_review"
    principal = pub.world.principal(REVIEWER)  # a second member (maker-checker)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        outcome = await approve_batch(
            uow,
            principal,
            [ReviewItem(made.listing_id, fix["after_version_id"], "approve")],
            http_key=str(uuid.uuid4()),
        )
    assert outcome.items[0].http_status == 200, outcome.items[0]
    assert _fix(pub, fix_id)["state"] == "approved"
    fixed = Made(made.listing_id, fix["after_version_id"], made.job_id)
    await publish_and_run(api, pub, fixed)
    assert pub.listing(made.listing_id)["status"] == "published"
    assert _fix(pub, fix_id)["state"] == "published"
    return made, sku, fix_id, f"{title}{FIXED}"


async def test_kuinn_fix_goes_proposed_approved_published_verified_live(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, sku, fix_id, new_title = await _published_fix(api, pub, world)
    world.titles[sku] = new_title  # the marketplace shows the fix
    await _sync(pub, made.listing_id)
    origins = [
        r[0]
        for r in pub.rows(
            "SELECT origin FROM listing_snapshots WHERE listing_id = %s ORDER BY created_at",
            [made.listing_id],
        )
    ]
    assert origins[-1] == "fix_verify"
    verify_job = pub.scalar(
        "SELECT id FROM job_runs WHERE kind = 'health_scan' AND payload_json->>'fix_id' = %s",
        [fix_id],
    )
    assert verify_job is not None
    # a second sync while the verify scan is queued queues no second scan (CD12)
    await _sync(pub, made.listing_id)
    assert (
        pub.scalar(
            "SELECT count(*) FROM job_runs WHERE kind = 'health_scan'"
            " AND payload_json->>'fix_id' = %s",
            [fix_id],
        )
        == 1
    )
    real = health_seam.call_evaluate_listing

    async def fixed_report(request: Any, credentials: Any) -> Any:
        """The stub's report of the fixed title: its missing-fit issue is gone."""
        report = await real(request, credentials)
        assert report is not None
        issues = [i for i in report.issues if "T03" not in i.check_ids]
        return report.model_copy(update={"issues": issues})

    monkeypatch.setattr(health_seam, "call_evaluate_listing", fixed_report)
    await run_job(verify_job)
    fix = _fix(pub, fix_id)
    assert fix["state"] == "verified_live" and fix["verify_scan_id"] is not None
    got = await api.get(f"/api/v1/listing-health/fixes/{fix_id}", headers=_read(pub))
    assert got.status_code == 200 and got.json()["state"] == "verified_live"
    assert got.json()["verify_score"] is not None


async def test_a_fix_the_marketplace_never_shows_is_verify_failed_after_the_window(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    made, _, fix_id, _ = await _published_fix(api, pub, world)
    await _sync(pub, made.listing_id)  # the old title still live: wait
    assert _fix(pub, fix_id)["state"] == "published"
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE optimization_versions SET published_at = now() - interval '73 hours'"
            " WHERE id = %s",
            [fix_id],
        )
    await _sync(pub, made.listing_id)
    assert _fix(pub, fix_id)["state"] == "verify_failed"
    rows = pub.rows(
        "SELECT source, error_code, severity, status, dedupe_key FROM listing_issues"
        " WHERE listing_id = %s AND error_code = 'FIX_VERIFY_FAILED'",
        [made.listing_id],
    )
    assert len(rows) == 1
    source, _code, severity, status, key = rows[0]
    assert (source, severity, status) == ("health", "warning", "open")
    assert key.endswith(f"|fix:{fix_id}")
    # B7: a later manual scan of the listing (its mirror closes only `check:` rows) keeps it open
    await _scan_listing(api, pub, made.listing_id)
    assert (
        pub.scalar(
            "SELECT status FROM listing_issues WHERE listing_id = %s"
            " AND error_code = 'FIX_VERIFY_FAILED'",
            [made.listing_id],
        )
        == "open"
    )
