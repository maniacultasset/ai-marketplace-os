"""v2-5 T37/T38 (AC9-AC13, AC20; Kuinn draft path): end to end on the pipeline stub and the
in-process fake marketplace, as app_rw.

A published Kuinn listing is synced (a `status_sync` snapshot), scanned through the API, fixed
(`POST .../fix`; the listing stays `published` with its approval while the check job runs the four
safety checks, tech-lead doc v1.1 2.13), the check job passes and hands the fix to its apply job,
which drafts a version (the fix `validated`), a second member approves it (the fix `approved`),
it is published to the fake (the fix `published`), and the next sync records a forced
`fix_verify` snapshot:

- the marketplace shows the fix -> a verify scan is queued; its end marks the fix
  `verified_live` when the targeted check no longer fails. On the stub alone: the stub evaluator
  leaves out its golden T03 "missing fit" issue for a title the stub fix rewrote (it ends with
  " - stub fix"), so the verify scan clears the target with nothing patched;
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

from .conftest import LOCAL_HOSTS
from .generation_support import CATEGORY
from .health_support import assert_scan_builds_again, fix_events, run_fix, seed_defs, switch
from .publish_support import PubWorld, pub, publish_and_run
from .review_support import REVIEWER, Made, run_job
from .test_status_sync_issues import _published
from .test_status_sync_job import _sku, _sync
from .test_status_sync_snapshots import SnapshotReads

pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]
__all__ = ["pub"]

OWNER = "owner@acme.test"
SCANS = "/api/v1/listing-health/scans"
FIXED = " - stub fix"  # the stub propose_fix title suffix


def _reworded(title: str, n: int) -> str:
    """Round `n`'s wording of the same unsupported claim (the golden suggested title): no new
    word and never longer, so no length cap or other rule can trip before the claim check, and
    no round repeats an earlier one's changes."""
    variants = (title, title.rsplit(" | ", 1)[0], title.replace(" Set ", " ", 1))
    assert len(set(variants)) == len(variants), title
    return variants[(n - 1) % len(variants)]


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
    """Listing Health on for the API, the scan and fix workers and the sync; the stub's own fix
    (the title with " - stub fix"); the fix check's dry run on the fake."""
    import app.workers.adapters as adapters
    import app.workers.status_sync as sync_worker
    from app.workers import fix_market

    async def fake_adapter(*_a: Any, **_k: Any) -> Any:
        return pub.fake

    settings = switch(monkeypatch)
    reads = SnapshotReads(pub, monkeypatch)
    monkeypatch.setattr(sync_worker, "get_settings", lambda: settings)
    # the fix check's marketplace dry run (`fix_market`) opens the account's adapter itself: the
    # same in-process fake the publish and the sync use (no SP-API endpoint in tests)
    monkeypatch.setattr(adapters, "open_adapter", fake_adapter)
    # asked only while its switch is on (`fix_market._stopped`); CI runs with it off
    asks = settings.model_copy(update={"amazon_validation_preview_enabled": True})
    monkeypatch.setattr(fix_market, "get_settings", lambda: asks)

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
    before = pub.listing(made.listing_id)
    assert before["status"] == "published" and before["approved_version_id"] is not None
    [request] = [e for e in fix_events(pub, fix_id) if e["kind"] == "request"]
    assert request["prior_status"] == "published"
    assert request["prior_approved_version_id"] == before["approved_version_id"]
    check_job = uuid.UUID(requested.json()["fix"]["job_id"])
    apply_job = await run_fix(pub, check_job)
    assert apply_job is not None  # every check passed: the fix was handed over
    fix = _fix(pub, fix_id)
    assert fix["state"] == "validated" and fix["after_version_id"] is not None
    assert fix["validated_at"] is not None
    passes = [e for e in fix_events(pub, fix_id) if e["kind"] == "validation" and e["passed"]]
    assert passes and passes[-1]["version_id"] == fix["after_version_id"]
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
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    """TL:753 Done-when on the stub and the fake, nothing patched: proposed -> approved ->
    published -> verified_live."""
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
    await run_job(verify_job)
    fix = _fix(pub, fix_id)
    assert fix["state"] == "verified_live" and fix["verify_scan_id"] is not None
    got = await api.get(f"/api/v1/listing-health/fixes/{fix_id}", headers=_read(pub))
    assert got.status_code == 200 and got.json()["state"] == "verified_live"
    assert got.json()["verify_score"] is not None
    # the targeted issue was in the before scan and is gone from the verify scan
    fix = _fix(pub, fix_id)
    keys = "SELECT report->'issues' FROM health_scans WHERE id = %s"
    before = [i["issue_key"] for i in pub.scalar(keys, [fix["before_scan_id"]])]
    after = [i["issue_key"] for i in pub.scalar(keys, [fix["verify_scan_id"]])]
    assert "t03:title_missing_fit" in before and "t03:title_missing_fit" not in after


async def test_a_live_listing_with_a_title_over_75_is_published_fixed_and_published_again(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Amazon still takes up to 200 characters, so over 75 only warns: the draft is approved and
    published, and a fix of the live listing is neither refused for the length its title already
    had nor cut to 75."""
    from app.workers import generation
    from mkos_pipeline import run_listing_pipeline as real

    long = (
        "Cotton Kurta Set for Women with Straight Fit and Round Neck in Navy for Daily Office Wear"
    )
    assert 75 < len(long) < 200 - len(FIXED)

    async def titled(ctx: Any, deps: Any) -> Any:
        result = await real(ctx, deps)
        listing = result.listing
        assert listing is not None
        content = listing.content.model_copy(update={"title": long})
        return result.model_copy(
            update={"listing": listing.model_copy(update={"content": content})}
        )

    monkeypatch.setattr(generation, "run_listing_pipeline", titled)
    made, _, fix_id, new_title = await _published_fix(api, pub, world)
    assert new_title == f"{long}{FIXED}"
    stored = pub.scalar(
        "SELECT content_json #>> '{content,title}' FROM listing_versions WHERE id = %s",
        [_fix(pub, fix_id)["after_version_id"]],
    )
    assert stored == new_title
    first = pub.scalar(
        "SELECT error_report_json FROM validation_runs WHERE listing_version_id = %s"
        " AND source = 'rules_engine' ORDER BY created_at LIMIT 1",
        [made.version_id],
    )
    assert [e["severity"] for e in first["errors"] if e["field"] == "content.title"] == ["warning"]


@pytest.mark.parametrize("asks", [True, False], ids=["check_on", "check_off"])
async def test_a_fix_goes_through_and_says_when_the_marketplace_was_not_asked(
    api: httpx.AsyncClient,
    pub: PubWorld,
    world: SnapshotReads,
    monkeypatch: pytest.MonkeyPatch,
    asks: bool,
) -> None:
    """`AMAZON_VALIDATION_PREVIEW_ENABLED` off, as in production, on a listing that is on a seller
    account: the marketplace is never asked, the fix still passes, is approved and published, and
    its history says why there was no marketplace check. On: the same path asks once."""
    from app.core.config import get_settings
    from app.workers import fix_market

    settings = get_settings().model_copy(update={"amazon_validation_preview_enabled": asks})
    monkeypatch.setattr(fix_market, "get_settings", lambda: settings)
    asked: list[Any] = []
    validate = pub.fake.validate

    async def recorded(item: Any, **kw: Any) -> Any:
        asked.append(item)
        return await validate(item, **kw)

    monkeypatch.setattr(pub.fake, "validate", recorded)
    made, _, fix_id, _ = await _published_fix(api, pub, world)  # validated, approved, published

    assert pub.listing(made.listing_id)["marketplace_account_id"] is not None
    assert len(asked) == (1 if asks else 0)
    got = await api.get(f"/api/v1/listing-health/fixes/{fix_id}/history", headers=_read(pub))
    assert got.status_code == 200, got.text
    # the passing round is stored twice: when it was checked, and when its draft was saved
    rounds = [e for e in got.json()["events"] if e["kind"] == "validation"]
    assert [(e["round"], e["passed"]) for e in rounds] == [(1, True), (1, True)]
    off = ("not_validated", ["The marketplace's own check is not switched on yet."])
    for event in rounds:
        checks = {c["check"]: (c["outcome"], c["reasons"]) for c in event["checks"]}
        assert (checks["marketplace"] == off) is not asks, checks
        others = ("deterministic", "rescore", "regression")
        assert all(checks[name][0] == "passed" for name in others), checks


async def test_a_snapshot_scan_and_its_fixs_after_scan_build_again(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    """Both bases a next fix can have: the request built again has the scan's stored digest."""
    _made, _, fix_id, _title = await _published_fix(api, pub, world)
    fix = _fix(pub, fix_id)
    before = "SELECT snapshot_id FROM health_scans WHERE id = %s"
    assert pub.scalar(before, [fix["before_scan_id"]]) is not None
    tenant = pub.world.tenant("acme")
    await assert_scan_builds_again(tenant, fix["before_scan_id"])
    await assert_scan_builds_again(tenant, fix["after_scan_id"])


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
    got = await api.get(f"/api/v1/listing-health/fixes/{fix_id}", headers=_read(pub))
    assert got.status_code == 200 and got.json()["verify_failed_reason"] == "not_live"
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


async def test_after_a_rejected_fix_a_new_fix_builds_on_the_published_version(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    """PLAN D23 (AC9): a reviewer rejects the fix's version (the fix `rejected`, the listing
    `blocked/rejected` with its published and live versions unchanged); a new fix of the same
    snapshot scan is accepted, built on the published version, and its version's parent is it."""
    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    reads = world
    reads.titles[sku] = str(
        pub.scalar(
            "SELECT content_json #>> '{content,title}' FROM listing_versions WHERE id = %s",
            [made.version_id],
        )
    )
    await _sync(pub, made.listing_id)
    scan_id = await _scan_listing(api, pub, made.listing_id)
    url = f"{SCANS}/{scan_id}/fix"
    first = await api.post(url, json=None, headers=pub.world.headers(OWNER))
    assert first.status_code == 202, first.text
    fix_id = first.json()["fix"]["id"]
    await run_fix(pub, uuid.UUID(first.json()["fix"]["job_id"]))
    drafted = _fix(pub, fix_id)["after_version_id"]
    before = pub.listing(made.listing_id)
    principal = pub.world.principal(REVIEWER)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        outcome = await approve_batch(
            uow,
            principal,
            [
                ReviewItem(
                    made.listing_id, drafted, "reject", reason_code="poor_quality", feedback="No."
                )
            ],
            http_key=str(uuid.uuid4()),
        )
    assert outcome.items[0].http_status == 200, outcome.items[0]
    assert _fix(pub, fix_id)["state"] == "rejected"
    after = pub.listing(made.listing_id)
    assert (after["status"], after["status_reason"]) == ("blocked", "rejected")
    for column in ("published_version_id", "live_version_id", "marketplace_state"):
        assert after[column] == before[column], column
    second = await api.post(url, json=None, headers=pub.world.headers(OWNER, str(uuid.uuid4())))
    assert second.status_code == 202, second.text
    again = second.json()["fix"]
    assert again["before_version_id"] == str(made.version_id)  # the published version
    await run_fix(pub, uuid.UUID(again["job_id"]))  # blocked: the V1 regenerate path, one job
    new_version = _fix(pub, again["id"])["after_version_id"]
    parent = pub.scalar(
        "SELECT parent_version_id FROM listing_versions WHERE id = %s", [new_version]
    )
    assert parent == made.version_id


async def test_a_never_published_draft_fix_goes_to_verified_live(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    """The e2e script's path (fix round 1, F7): a draft that was never published is scanned as
    a draft, fixed, approved by a second member, published for the first time with the fix's
    version, and the first sync verifies it live, on the stub and the fake, nothing patched."""
    from .review_support import generated

    made = await generated(pub.world)
    scan_id = await _scan_listing(api, pub, made.listing_id)
    assert pub.scalar("SELECT snapshot_id FROM health_scans WHERE id = %s", [scan_id]) is None
    requested = await api.post(
        f"{SCANS}/{scan_id}/fix",
        json={"issue_keys": ["t03:title_missing_fit"]},
        headers=pub.world.headers(OWNER),
    )
    assert requested.status_code == 202, requested.text
    fix_id = requested.json()["fix"]["id"]
    await run_fix(pub, uuid.UUID(requested.json()["fix"]["job_id"]))
    drafted = _fix(pub, fix_id)["after_version_id"]
    principal = pub.world.principal(REVIEWER)
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        outcome = await approve_batch(
            uow,
            principal,
            [ReviewItem(made.listing_id, drafted, "approve")],
            http_key=str(uuid.uuid4()),
        )
    assert outcome.items[0].http_status == 200, outcome.items[0]
    await publish_and_run(api, pub, Made(made.listing_id, drafted, made.job_id))
    assert pub.listing(made.listing_id)["published_version_id"] == drafted
    assert _fix(pub, fix_id)["state"] == "published"
    sku = _sku(pub, made.listing_id)  # the marketplace SKU exists from the first publish on
    world.titles[sku] = str(
        pub.scalar(
            "SELECT content_json #>> '{content,title}' FROM listing_versions WHERE id = %s",
            [drafted],
        )
    )
    await _sync(pub, made.listing_id)
    verify_job = pub.scalar(
        "SELECT id FROM job_runs WHERE kind = 'health_scan' AND payload_json->>'fix_id' = %s",
        [fix_id],
    )
    assert verify_job is not None
    await run_job(verify_job)
    got = await api.get(f"/api/v1/listing-health/fixes/{fix_id}", headers=_read(pub))
    assert got.status_code == 200 and got.json()["state"] == "verified_live", got.text


async def test_a_fix_that_fails_its_checks_leaves_the_published_listing_alone(
    api: httpx.AsyncClient,
    pub: PubWorld,
    world: SnapshotReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DOC 2.13 (design 0046 2.8 removed): a fix on a published listing whose rewrite fails the
    deterministic check every round is dropped; the listing keeps `published`, its reason, its
    approved, published and live versions, and the spend of every round stays metered."""
    from app.services.listing_health.fix_checks import MAX_FIX_ROUNDS, UNSAFE
    from app.workers import fix_seam
    from mkos_pipeline.fix import propose_fix

    proposed: list[str] = []

    async def claim(request: Any, credentials: Any) -> Any:
        # each round words the claim differently: a repeated round would end the rounds early
        result = await propose_fix(request, credentials)
        (issue,) = [i for i in request.report.issues if i.issue_key == "t03:title_missing_fit"]
        proposed.append(request.request_id)
        after = _reworded(issue.fix.suggested_value, len(proposed))
        changes = [c.model_copy(update={"after": after}) for c in result.changes]
        return result.model_copy(update={"changes": changes})

    made = await _published(api, pub)
    sku = _sku(pub, made.listing_id)
    world.titles[sku] = str(
        pub.scalar(
            "SELECT content_json #>> '{content,title}' FROM listing_versions WHERE id = %s",
            [made.version_id],
        )
    )
    await _sync(pub, made.listing_id)
    scan_id = await _scan_listing(api, pub, made.listing_id)
    monkeypatch.setattr(fix_seam, "call_propose_fix", claim)
    before = pub.listing(made.listing_id)
    requested = await api.post(
        f"{SCANS}/{scan_id}/fix",
        json={"issue_keys": ["t03:title_missing_fit"]},
        headers=pub.world.headers(OWNER),
    )
    assert requested.status_code == 202, requested.text
    fix_id = requested.json()["fix"]["id"]
    job = uuid.UUID(requested.json()["fix"]["job_id"])
    assert await run_fix(pub, job) is None
    message = pub.scalar(
        "SELECT error_report_json->'errors'->0->>'message' FROM job_runs WHERE id = %s", [job]
    )
    assert message.startswith(UNSAFE)
    assert _fix(pub, fix_id)["state"] == "rejected"
    after = pub.listing(made.listing_id)
    for column in (
        "status",
        "status_reason",
        "approved_version_id",
        "current_version_id",
        "published_version_id",
        "live_version_id",
    ):
        assert after[column] == before[column], column
    rounds = [e for e in fix_events(pub, fix_id) if e["kind"] == "validation"]
    assert len(rounds) == MAX_FIX_ROUNDS and not any(e["passed"] for e in rounds)
    runs = pub.scalar(
        "SELECT count(*) FROM agent_runs WHERE job_id = %s AND run_reason = 'health_fix'", [job]
    )
    assert runs >= MAX_FIX_ROUNDS
