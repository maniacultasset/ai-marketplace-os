"""DOC 2.13 over the database, as app_rw, on the pipeline stub and the in-process fake
marketplace: `POST /listing-health/fixes/{fix_id}/rollback` puts back the text a sent fix replaced.

- a rollback is a new fix: it passes the four checks with no model writing text, waits for a
  second member, is published and is proved live by the next sync, as any fix;
- the fix it names never changes state. While that fix is still being proved live (`published`)
  the rollback is refused and its proof goes on; a rollback that is dropped, rejected or cancelled
  leaves it exactly as it was, and frees the listing for the next one;
- one rollback at a time: the second is `LISTING_BUSY`, also when both are asked for at once, and
  a late proof scan of the first fix never touches the rollback;
- a rollback can be rolled back;
- an edit that is not published yet refuses it, and a check no draft can be scored on does not
  drop it.

The stub's fix ends the title with " - stub fix" and its evaluator then leaves out the T03 issue,
so the earlier title brings T03 back: the problem that text always had, which a rollback allows.
"""

from __future__ import annotations

import asyncio
import types
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from app.repositories.uow import tenant_uow
from app.services.review import ReviewItem, approve_batch

from .conftest import LOCAL_HOSTS
from .generation_support import CATEGORY
from .health_support import SEED, enqueue_scan, fix_events, run_fix, switch
from .jobs_support import bad_token
from .products_support import bearer_for
from .publish_support import PubWorld, pub, publish_and_run
from .review_support import REVIEWER, Made, edited, run_job
from .test_health_fix_e2e_stub import (
    OWNER,
    _fix,
    _published_fix,
    _read,
    _scan_listing,
    demo_defs,
    world,
)
from .test_health_fix_publish import _make_import_rooted
from .test_status_sync_job import _sync
from .test_status_sync_snapshots import SnapshotReads

pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]
__all__ = ["demo_defs", "pub", "world"]

FIXES = "/api/v1/listing-health/fixes"
ADMIN = "admin@acme.test"
KEPT = (
    "status",
    "status_reason",
    "approved_version_id",
    "current_version_id",
    "published_version_id",
    "live_version_id",
)


async def _rollback(
    api: httpx.AsyncClient,
    pub: PubWorld,
    fix_id: Any,
    email: str = OWNER,
    key: str | None = None,
) -> httpx.Response:
    headers = pub.world.headers(email, key or str(uuid.uuid4()))
    return await api.post(f"{FIXES}/{fix_id}/rollback", headers=headers)


def _refusal(response: httpx.Response) -> tuple[str, list[str] | None]:
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    details = error.get("details") or []
    return error["type"], details[0]["loc"] if details else None


def _verify_job(pub: PubWorld, fix_id: str) -> uuid.UUID:
    job: uuid.UUID | None = pub.scalar(
        "SELECT id FROM job_runs WHERE kind = 'health_scan' AND payload_json->>'fix_id' = %s",
        [fix_id],
    )
    assert job is not None
    return job


def _title(pub: PubWorld, version: Any) -> str:
    return str(
        pub.scalar(
            "SELECT content_json #>> '{content,title}' FROM listing_versions WHERE id = %s",
            [version],
        )
    )


def _fixes(pub: PubWorld, listing: uuid.UUID) -> int:
    return int(
        pub.scalar("SELECT count(*) FROM optimization_versions WHERE listing_id = %s", [listing])
    )


async def _prove(pub: PubWorld, world: SnapshotReads, sku: str, made: Made, fix_id: str) -> None:
    """The marketplace shows the fix's title: the next sync and its scan prove it live."""
    world.titles[sku] = _title(pub, _fix(pub, fix_id)["after_version_id"])
    await _sync(pub, made.listing_id)
    await run_job(_verify_job(pub, fix_id))
    assert _fix(pub, fix_id)["state"] == "verified_live"


async def _live_fix(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> tuple[Made, str, str]:
    """A fix proved live: (made, sku, fix id)."""
    made, sku, fix_id, _title_now = await _published_fix(api, pub, world)
    await _prove(pub, world, sku, made, fix_id)
    return made, sku, fix_id


async def _decide(pub: PubWorld, listing: uuid.UUID, version: Any, decision: str) -> None:
    principal = pub.world.principal(REVIEWER)  # a second member (maker-checker)
    extra = {} if decision == "approve" else {"reason_code": "poor_quality", "feedback": "No."}
    async with tenant_uow(principal.tenant_id, user_id=principal.user_id) as uow:
        outcome = await approve_batch(
            uow,
            principal,
            [ReviewItem(listing, version, decision, **extra)],  # type: ignore[arg-type]
            http_key=str(uuid.uuid4()),
        )
    assert outcome.items[0].http_status == 200, outcome.items[0]


async def _drafted(api: httpx.AsyncClient, pub: PubWorld, fix_id: str) -> tuple[str, Any]:
    """A rollback of `fix_id` that passed its checks: (its id, its version)."""
    asked = await _rollback(api, pub, fix_id)
    assert asked.status_code == 202, asked.text
    back = asked.json()["fix"]
    assert await run_fix(pub, uuid.UUID(back["job_id"])) is not None
    row = _fix(pub, back["id"])
    assert row["state"] == "validated" and row["after_version_id"] is not None
    return back["id"], row["after_version_id"]


async def _publish(api: httpx.AsyncClient, pub: PubWorld, made: Made, version: Any) -> None:
    await _decide(pub, made.listing_id, version, "approve")
    await publish_and_run(api, pub, Made(made.listing_id, version, made.job_id))


async def _get(api: httpx.AsyncClient, pub: PubWorld, fix_id: str) -> dict[str, Any]:
    got = await api.get(f"{FIXES}/{fix_id}", headers=_read(pub))
    assert got.status_code == 200, got.text
    return dict(got.json())


@pytest.mark.endpoint("listing_health_fixes_rollback", case="success")
async def test_a_rollback_goes_through_the_checks_a_person_and_the_proof(
    api: httpx.AsyncClient,
    pub: PubWorld,
    world: SnapshotReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.workers import fix_seam

    made, sku, fix_id = await _live_fix(api, pub, world)
    was, listing = _fix(pub, fix_id), pub.listing(made.listing_id)
    before = _title(pub, was["before_version_id"])

    async def never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a rollback asks no model for text")

    monkeypatch.setattr(fix_seam, "call_propose_fix", never)
    asked = await _rollback(api, pub, fix_id)
    assert asked.status_code == 202, asked.text
    body = asked.json()
    assert (body["asks"], body["skipped"]) == ([], [])
    back = body["fix"]
    assert (back["state"], back["rollback_of"]) == ("proposed", fix_id)
    # nothing moved yet: not the listing, not the fix it names
    assert {c: pub.listing(made.listing_id)[c] for c in KEPT} == {c: listing[c] for c in KEPT}
    assert _fix(pub, fix_id) == was
    assert (await _get(api, pub, fix_id))["rolled_back_by"] is None

    sent = len(pub.submissions(made.listing_id))
    assert await run_fix(pub, uuid.UUID(back["job_id"])) is not None
    row = _fix(pub, back["id"])
    assert row["state"] == "validated"
    assert _title(pub, row["after_version_id"]) == before
    events = fix_events(pub, back["id"])
    [request] = [e for e in events if e["kind"] == "request"]
    assert (request["reason_code"], request["version_id"]) == ("rollback", was["after_version_id"])
    checks = [e for e in events if e["kind"] == "validation"][-1]["validation"]["checks"]
    assert [(c["check"], c["outcome"]) for c in checks] == [
        ("deterministic", "passed"),
        ("marketplace", "passed"),
        ("rescore", "passed"),
        ("regression", "passed"),
    ]
    # a person decides, and only then is anything sent
    assert pub.listing(made.listing_id)["status"] == "needs_review"
    assert len(pub.submissions(made.listing_id)) == sent
    assert (await _get(api, pub, fix_id))["rolled_back_by"] is None
    await _publish(api, pub, made, row["after_version_id"])
    assert len(pub.submissions(made.listing_id)) > sent
    assert (await _get(api, pub, fix_id))["rolled_back_by"] == back["id"]
    await _prove(pub, world, sku, made, back["id"])
    assert _fix(pub, fix_id) == was  # to the byte, from the request to the end

    history = await api.get(f"{FIXES}/{back['id']}/history", headers=_read(pub))
    assert [e["rollback_of"] for e in history.json()["events"] if e["kind"] == "request"] == [
        fix_id
    ]
    again = await _rollback(api, pub, fix_id)
    assert _refusal(again) == ("INVALID_STATUS_TRANSITION", ["fix", "already_back"])


async def test_a_fix_still_being_proved_live_refuses_and_its_proof_goes_on(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    made, sku, fix_id, new_title = await _published_fix(api, pub, world)
    was = _fix(pub, fix_id)
    refused = await _rollback(api, pub, fix_id)
    assert _refusal(refused) == ("INVALID_STATUS_TRANSITION", ["fix", "still_checking"])
    assert _fix(pub, fix_id) == was and _fixes(pub, made.listing_id) == 1
    world.titles[sku] = new_title
    await _sync(pub, made.listing_id)
    # its proof scan is queued: still refused, and the scan ends as it always would
    refused = await _rollback(api, pub, fix_id)
    assert _refusal(refused) == ("INVALID_STATUS_TRANSITION", ["fix", "still_checking"])
    await run_job(_verify_job(pub, fix_id))
    assert _fix(pub, fix_id)["state"] == "verified_live"
    assert (await _rollback(api, pub, fix_id)).status_code == 202


async def test_a_fix_the_marketplace_never_showed_can_be_rolled_back(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    """`verify_failed`, with its queued proof scan ending late: the scan changes neither fix."""
    made, sku, fix_id, new_title = await _published_fix(api, pub, world)
    world.titles[sku] = new_title
    await _sync(pub, made.listing_id)
    late = _verify_job(pub, fix_id)
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE optimization_versions SET published_at = now() - interval '73 hours'"
            " WHERE id = %s",
            [fix_id],
        )
    await _sync(pub, made.listing_id)
    assert _fix(pub, fix_id)["state"] == "verify_failed"
    # a scan of its own of the latest read: asked over the API it could be the late one, reused
    latest = pub.scalar(
        "SELECT id FROM listing_snapshots WHERE listing_id = %s"
        " ORDER BY fetched_at DESC, created_at DESC LIMIT 1",
        [made.listing_id],
    )
    scan_job, _scan = await enqueue_scan(pub.world.tenant("acme"), snapshot=latest)
    await run_job(scan_job)
    asked = await _rollback(api, pub, fix_id)
    assert asked.status_code == 202, asked.text
    back = asked.json()["fix"]
    was = _fix(pub, fix_id), _fix(pub, back["id"])
    await run_job(late)
    assert (_fix(pub, fix_id), _fix(pub, back["id"])) == was
    assert (await _get(api, pub, fix_id))["verify_failed_reason"] == "not_live"


@pytest.mark.parametrize("end", ["dropped", "cancelled", "rejected"])
async def test_a_rollback_that_does_not_go_out_changes_nothing(
    api: httpx.AsyncClient,
    pub: PubWorld,
    world: SnapshotReads,
    monkeypatch: pytest.MonkeyPatch,
    end: str,
) -> None:
    from app.services import jobs
    from app.services.listing_health import fix_checks as fc

    made, _sku, fix_id = await _live_fix(api, pub, world)
    was, listing = _fix(pub, fix_id), pub.listing(made.listing_id)
    if end == "rejected":
        back, version = await _drafted(api, pub, fix_id)
        await _decide(pub, made.listing_id, version, "reject")
    else:
        asked = await _rollback(api, pub, fix_id)
        assert asked.status_code == 202, asked.text
        back, job = asked.json()["fix"]["id"], uuid.UUID(asked.json()["fix"]["job_id"])
        if end == "cancelled":
            path = f"/api/v1/jobs/{job}/cancel"
            await jobs.cancel(pub.world.principal(OWNER), job, str(uuid.uuid4()), path)
        else:
            why = "s02:bullets_thin: a new medium issue."
            with monkeypatch.context() as patched:
                patched.setattr(
                    fc,
                    "rollback_checks",
                    lambda *_a, **_k: [fc.passed("rescore"), fc.failed("regression", [why])],
                )
                assert await run_fix(pub, job) is None
            assert pub.scalar(
                "SELECT error_report_json->'errors'->0->>'message' FROM job_runs WHERE id = %s",
                [job],
            ).startswith(fc.UNSAFE_ROLLBACK)
        # nothing was drafted, so the published listing never moved
        after = pub.listing(made.listing_id)
        assert {c: after[c] for c in KEPT} == {c: listing[c] for c in KEPT}
    assert _fix(pub, back)["state"] == "rejected"
    assert _fix(pub, fix_id) == was
    read = await _get(api, pub, fix_id)
    assert (read["state"], read["rolled_back_by"]) == ("verified_live", None)
    assert (await _get(api, pub, back))["rollback_of"] == fix_id
    for column in ("published_version_id", "live_version_id"):
        assert pub.listing(made.listing_id)[column] == listing[column], column
    # and the listing is free for another try, from the text that is live: after a reject the
    # listing's current version is the rejected one, which already holds the earlier text
    again = await _rollback(api, pub, fix_id)
    assert again.status_code == 202, again.text
    assert again.json()["fix"]["before_version_id"] == str(was["after_version_id"])


@pytest.mark.endpoint("listing_health_fixes_rollback", case="conflict")
async def test_two_rollbacks_at_once_start_one(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    made, _sku, fix_id = await _live_fix(api, pub, world)
    key = f"back-{uuid.uuid4()}"
    answers = await asyncio.gather(
        _rollback(api, pub, fix_id, key=key), _rollback(api, pub, fix_id)
    )
    assert sorted(a.status_code for a in answers) == [202, 409]
    [busy] = [a for a in answers if a.status_code == 409]
    assert _refusal(busy)[0] == "LISTING_BUSY"
    assert _fixes(pub, made.listing_id) == 2  # the fix and one rollback
    # a later one while it waits, and a replay of the key that won (or a new try of the one that
    # lost, which stored nothing)
    assert _refusal(await _rollback(api, pub, fix_id))[0] == "LISTING_BUSY"
    replay = await _rollback(api, pub, fix_id, key=key)
    if answers[0].status_code == 202:
        assert (replay.status_code, replay.json()) == (202, answers[0].json())
    else:
        assert _refusal(replay)[0] == "LISTING_BUSY"
    assert _fixes(pub, made.listing_id) == 2


async def test_a_rollback_can_be_rolled_back(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    made, sku, fix_id = await _live_fix(api, pub, world)
    fixed_title = _title(pub, _fix(pub, fix_id)["after_version_id"])
    back, version = await _drafted(api, pub, fix_id)
    not_sent = await _rollback(api, pub, back)
    assert _refusal(not_sent) == ("INVALID_STATUS_TRANSITION", ["fix", "not_sent"])
    await _publish(api, pub, made, version)
    waiting = await _rollback(api, pub, back)
    assert _refusal(waiting) == ("INVALID_STATUS_TRANSITION", ["fix", "still_checking"])
    # the first fix is not the one waited for, but its rollback still holds the listing
    assert _refusal(await _rollback(api, pub, fix_id))[0] == "LISTING_BUSY"
    await _prove(pub, world, sku, made, back)
    was = _fix(pub, fix_id), _fix(pub, back)
    again, redone = await _drafted(api, pub, back)
    assert _title(pub, redone) == fixed_title
    await _publish(api, pub, made, redone)
    await _prove(pub, world, sku, made, again)
    assert (_fix(pub, fix_id), _fix(pub, back)) == was
    assert (await _get(api, pub, again))["rollback_of"] == back
    assert (await _get(api, pub, back))["rolled_back_by"] == again


async def test_text_changed_after_the_fix_is_never_replaced(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    made, _sku, fix_id = await _live_fix(api, pub, world)
    version = _fix(pub, fix_id)["after_version_id"]
    await edited(api, pub.world, Made(made.listing_id, version, made.job_id))
    refused = await _rollback(api, pub, fix_id)
    assert _refusal(refused) == ("INVALID_STATUS_TRANSITION", ["fix", "text_changed"])
    assert _fixes(pub, made.listing_id) == 1


@pytest.mark.parametrize("adopted", [False, True])
async def test_an_edit_of_another_field_must_be_published_first(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads, adopted: bool
) -> None:
    """A rollback on top of the edit would send it too. Scanning again changes nothing: a listing
    made in Kuinn is then scanned as the edit, a brought-in one as its live copy."""
    made, _sku, fix_id = await _live_fix(api, pub, world)
    if adopted:
        _make_import_rooted(pub, made.listing_id)
    was = _fix(pub, fix_id)
    content = pub.scalar(
        "SELECT content_json->'content' FROM listing_versions WHERE id = %s",
        [was["after_version_id"]],
    )
    response = await api.patch(
        f"/api/v1/listings/{made.listing_id}/content",
        headers={
            **bearer_for(pub.world, OWNER),
            "If-Match": f'"{was["after_version_id"]}"',
        },
        json={
            "content": {
                "title": content["title"],
                "bullets": content["bullets"],
                "description": f"{content['description']} It washes well.",
            }
        },
    )
    assert response.status_code == 200, response.text
    listing = pub.listing(made.listing_id)
    for _ in range(2):
        refused = await _rollback(api, pub, fix_id)
        assert _refusal(refused) == (
            "INVALID_STATUS_TRANSITION",
            ["listing", "unpublished_edit"],
        )
        await _scan_listing(api, pub, made.listing_id)
    after = pub.listing(made.listing_id)
    assert {c: after[c] for c in KEPT} == {c: listing[c] for c in KEPT}
    assert _fix(pub, fix_id) == was and _fixes(pub, made.listing_id) == 1


async def test_a_check_only_a_live_listing_can_be_scored_on_does_not_drop_it(
    api: httpx.AsyncClient,
    pub: PubWorld,
    world: SnapshotReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The real engine scores A06 from the marketplace's product type, which no draft carries; the
    stub gives it a fixed score everywhere. Here the stub reads the product type as well."""
    from mkos_pipeline import health as stub

    from . import factories as f

    # the demo definitions (`seed_defs`) hold no A06; `demo_defs` removes the category's rows after
    seeded = SEED["checks"][0]
    f.insert(
        pub.conn,
        "evaluation_checks",
        marketplace="amazon",
        category=CATEGORY,
        checks_version=SEED["checks_version"],
        check_id="A06",
        dimension="A",
        name="Right category and product type",
        weight=10,
        check_type="code",
        hard_gate=True,
        required_inputs=["product_type", "category_pack"],
        effective_from=seeded["effective_from"],
        is_current=True,
    )
    real = stub._result

    def result(check: Any, request: Any, *args: Any, **kw: Any) -> Any:
        if check.check_id == "A06" and request.listing.product_type is None:
            return stub._unmeasured(check, "The listing names no product type")
        return real(check, request, *args, **kw)

    monkeypatch.setattr(stub, "_result", result)
    made, _sku, fix_id = await _live_fix(api, pub, world)

    def a06(scan_id: Any) -> Any:
        return pub.scalar(
            "SELECT result FROM health_check_results WHERE scan_id = %s AND check_id = 'A06'",
            [scan_id],
        )

    row = _fix(pub, fix_id)
    # the fake's read before the first scan names no product type; the proof's read does
    assert [a06(row[c]) for c in ("after_scan_id", "verify_scan_id")] == ["no_data", "score"]
    await _drafted(api, pub, fix_id)
    assert pub.listing(made.listing_id)["status"] == "needs_review"


async def test_a_locked_field_and_a_switch_off_refuse_and_write_nothing(
    api: httpx.AsyncClient,
    pub: PubWorld,
    world: SnapshotReads,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made, _sku, fix_id = await _live_fix(api, pub, world)
    was = _fix(pub, fix_id)
    with pub.conn.transaction():
        pub.conn.execute("SET LOCAL session_replication_role = replica")
        pub.conn.execute(
            "UPDATE listings SET locked_paths = %s WHERE id = %s",
            [["content.title"], made.listing_id],
        )
    refused = await _rollback(api, pub, fix_id)
    assert _refusal(refused) == ("INVALID_STATUS_TRANSITION", ["fix", "locked"])
    switch(monkeypatch, "on", fixes="off")
    assert _refusal(await _rollback(api, pub, fix_id))[0] == "NOT_IMPLEMENTED"
    switch(monkeypatch, "off")
    assert (await _rollback(api, pub, fix_id)).status_code == 501
    assert _fix(pub, fix_id) == was and _fixes(pub, made.listing_id) == 1


async def test_a_rollback_with_no_check_of_the_current_text_asks_for_a_scan(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    """The live copy was read again since the last scan and differs, so no scan describes it."""
    from . import factories as f

    made, _sku, fix_id = await _live_fix(api, pub, world)
    account = pub.scalar(
        "SELECT marketplace_account_id FROM listings WHERE id = %s", [made.listing_id]
    )
    f.listing_snapshot(
        pub.conn,
        pub.world.tenant("acme"),
        account,
        listing_id=made.listing_id,
        fetched_at=datetime.now(UTC),
    )
    assert _refusal(await _rollback(api, pub, fix_id))[0] == "STALE_VERSION"
    assert _fixes(pub, made.listing_id) == 1


# ---- the endpoint matrix ----


@pytest.mark.endpoint("listing_health_fixes_rollback", case="wrong_tenant")
async def test_another_tenants_fix_is_404(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    made, _sku, fix_id = await _live_fix(api, pub, world)
    was = _fix(pub, fix_id)
    response = await _rollback(api, pub, fix_id, email="owner@bharat.test")
    assert response.status_code == 404, response.text
    assert _fix(pub, fix_id) == was and _fixes(pub, made.listing_id) == 1


@pytest.mark.endpoint("listing_health_fixes_rollback", case="not_found")
async def test_an_unknown_fix_is_404(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    assert (await _rollback(api, pub, uuid.uuid4())).status_code == 404


@pytest.mark.endpoint("listing_health_fixes_rollback", case="validation")
async def test_a_bad_fix_id_is_422(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    response = await _rollback(api, pub, "not-a-uuid")
    assert response.status_code == 422
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"


@pytest.mark.endpoint("listing_health_fixes_rollback", case="wrong_role")
async def test_an_admin_cannot_ask_for_a_rollback(
    api: httpx.AsyncClient, pub: PubWorld, world: SnapshotReads
) -> None:
    assert (await _rollback(api, pub, uuid.uuid4(), email=ADMIN)).status_code == 403


@pytest.mark.endpoint("listing_health_fixes_rollback", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient) -> None:
    response = await api.post(
        f"{FIXES}/{uuid.uuid4()}/rollback", headers={"Idempotency-Key": "k-1"}
    )
    assert response.status_code == 401


@pytest.mark.endpoint("listing_health_fixes_rollback", case="invalid_token", variant="expired")
@pytest.mark.endpoint(
    "listing_health_fixes_rollback", case="invalid_token", variant="bad_signature"
)
@pytest.mark.endpoint("listing_health_fixes_rollback", case="invalid_token", variant="wrong_typ")
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, pub: PubWorld, variant: str) -> None:
    shim = types.SimpleNamespace(world=pub.world, tenant=pub.world.tenant)
    headers = bad_token(shim, variant)  # type: ignore[arg-type]
    response = await api.post(
        f"{FIXES}/{uuid.uuid4()}/rollback", headers={**headers, "Idempotency-Key": "k-2"}
    )
    assert response.status_code == 401
