"""v2-5 T15, T16, T19-T22, T32 (AC6-AC9, AC15-AC17): a fix of a Kuinn draft over HTTP, as app_rw,
on the pipeline stub.

`POST /listing-health/scans/{scan_id}/fix`: 202 with a `proposed` fix and a waiting generate job;
the worker drafts a `regeneration` version (parent the base, only the changed paths, the
requester its maker) with an after-scan, the listing waits in review; a second member approves
(the fix `approved`), the requester cannot (`MAKER_CHECKER_VIOLATION`); a second request while a
fix is open is 409 `LISTING_BUSY`; a stale scan 409 `STALE_VERSION`; an unknown issue key 422;
a replay answers the stored body; 401/403/404/501 as the matrix says.
`GET /listing-health/fixes/{fix_id}`: the fix with its scores; another tenant's fix is 404.
Week 1 v1.1 (DOC 2.13): a fix on a listing that is `validated` (as `generated` leaves it) is
deferred: the listing stays as it is while the check job runs the four safety checks; a pass
hands the fix to its apply job (`run_fix` runs both), which drafts the version and moves the fix
`validated`. `GET .../fixes/{fix_id}/history` and `GET .../listings/{listing_id}/fix-history`
read the fix events."""

from __future__ import annotations

import types
import uuid
from collections.abc import Iterator
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .generation_support import CATEGORY, GenWorld, gen_world
from .health_support import enqueue_scan, fix_events, restamp, run_fix, seed_defs, switch
from .jobs_support import bad_token
from .review_support import Made, generated, item, only_item, post_approve, run_job

__all__ = ["gen_world"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

OWNER, REVIEWER, ADMIN = "owner@acme.test", "reviewer@acme.test", "admin@acme.test"
FIX_KEY = "t03:title_missing_fit"
LIST = "/api/v1/listing-health/fixes"


@pytest.fixture
def demo_defs(gen_world: GenWorld) -> Iterator[str]:
    seed_defs(gen_world.conn, CATEGORY)
    yield CATEGORY
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        for table in ("evaluation_checks", "evaluation_dimensions"):
            gen_world.conn.execute(
                f"DELETE FROM {table} WHERE marketplace = 'amazon' AND category = %s",  # noqa: S608
                [CATEGORY],
            )


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> None:
    switch(monkeypatch)


async def _scanned(world: GenWorld) -> tuple[Made, uuid.UUID]:
    made = await generated(world)
    job, scan_id = await enqueue_scan(
        world.tenant("acme"), version=made.version_id, listing=made.listing_id
    )
    await run_job(job)
    assert world.scalar("SELECT status FROM health_scans WHERE id = %s", [scan_id]) == "succeeded"
    return made, scan_id


def _read(world: GenWorld, email: str = OWNER) -> dict[str, str]:
    out = world.headers(email)
    out.pop("Idempotency-Key", None)
    return out


async def _fix(
    api: httpx.AsyncClient,
    world: GenWorld,
    scan_id: uuid.UUID,
    body: Any = None,
    email: str = OWNER,
    key: str | None = None,
) -> httpx.Response:
    url = f"/api/v1/listing-health/scans/{scan_id}/fix"
    return await api.post(url, json=body, headers=world.headers(email, key))


def _reworded(title: str, n: int) -> str:
    """Round `n`'s wording of the same unsupported claim (the golden suggested title): no new
    word and never longer, so no length cap or other rule can trip before the claim check, and
    no round repeats an earlier one's changes."""
    variants = (title, title.rsplit(" | ", 1)[0], title.replace(" Set ", " ", 1))
    assert len(set(variants)) == len(variants), title
    return variants[(n - 1) % len(variants)]


def _one(world: GenWorld, query: str, params: list[Any]) -> tuple[Any, ...]:
    row = world.conn.execute(query, params).fetchone()
    assert row is not None
    return tuple(row)


def _fix_row(world: GenWorld, fix_id: str) -> dict[str, Any]:
    row = world.conn.execute(
        "SELECT state, after_version_id, after_scan_id, before_version_id"
        " FROM optimization_versions WHERE id = %s",
        [fix_id],
    ).fetchone()
    assert row is not None
    return dict(zip(("state", "after", "after_scan", "before"), row, strict=True))


def _assert_rescored(world: GenWorld, listing: uuid.UUID, fix_id: str) -> None:
    """A drafted fix carries a trusted re-score: one `fix_verify` scan of its after version, the
    one its `after_scan_id` names (the fix path re-scores with no schema report, the recheck
    report and an unsaved version id)."""
    row = _fix_row(world, fix_id)
    assert row["after"] is not None and row["after_scan"] is not None
    scans = world.conn.execute(
        "SELECT id, listing_version_id FROM health_scans"
        " WHERE listing_id = %s AND reason = 'fix_verify'",
        [listing],
    ).fetchall()
    assert [tuple(s) for s in scans] == [(row["after_scan"], row["after"])]


def _dec(value: Any, places: str) -> Decimal | None:
    """A report number as its numeric column stores it (PostgreSQL rounds half away from zero)."""
    if value is None:
        return None
    return Decimal(str(value)).quantize(Decimal(places), rounding=ROUND_HALF_UP)


def _assert_fix_tags(world: GenWorld, listing: uuid.UUID, job: uuid.UUID) -> None:
    """0046 (lane 1b): the fix's records (its proposal and its re-score) are `fix`, with the
    listing's marketplace and its product's SKU, and no `product_id`."""
    market, sku = _one(
        world,
        "SELECT l.marketplace, p.sku FROM listings l JOIN products p ON p.id = l.product_id"
        " AND p.tenant_id = l.tenant_id WHERE l.id = %s",
        [listing],
    )
    tags = world.conn.execute(
        "SELECT DISTINCT marketplace, feature, sku, product_id FROM agent_runs"
        " WHERE job_id = %s AND run_reason = 'health_fix'",
        [job],
    ).fetchall()
    assert [tuple(t) for t in tags] == [(market, "fix", sku, None)]


def _rescore_summary(world: GenWorld, scan_id: uuid.UUID) -> dict[str, Any]:
    """0046 (lane 1b): the re-score's summary columns, checked against its own report."""
    cur = world.conn.execute(
        "SELECT content_band, compliance_score, compliance_state, compliance_coverage,"
        " category_pack_version, report FROM health_scans WHERE id = %s",
        [scan_id],
    )
    found = cur.fetchone()
    assert found is not None
    row = dict(zip([d.name for d in cur.description or ()], found, strict=True))
    report = row["report"]
    section = report["compliance_status"]
    assert row["content_band"] == report["content_quality"]["band"]
    assert row["compliance_state"] == section["state"]
    assert row["compliance_coverage"] == _dec(section["coverage"], "0.0001")
    assert row["compliance_score"] == _dec(section.get("score"), "0.01")
    return row


def _fixes(world: GenWorld, listing: uuid.UUID) -> int:
    return int(
        world.scalar("SELECT count(*) FROM optimization_versions WHERE listing_id = %s", [listing])
    )


def _history(fix_id: Any) -> str:
    return f"/api/v1/listing-health/fixes/{fix_id}/history"


def _listing_history(listing_id: Any) -> str:
    return f"/api/v1/listing-health/listings/{listing_id}/fix-history"


def _job_of(world: GenWorld, listing: uuid.UUID) -> uuid.UUID:
    job: uuid.UUID = world.scalar(
        "SELECT id FROM job_runs WHERE listing_id = %s AND kind = 'listing_generate'"
        " ORDER BY queued_at DESC LIMIT 1",
        [listing],
    )
    return job


def clean_title(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stub's fix with a plain "Straight Fit" title (the change the scan's issue asks for)."""
    from app.workers import fix_seam
    from mkos_pipeline.fix import propose_fix

    async def clean(request: Any, credentials: Any) -> Any:
        result = await propose_fix(request, credentials)
        changes = [
            (
                c.model_copy(update={"after": f"{c.before} Straight Fit"})
                if c.field_path == "content.title"
                else c
            )
            for c in result.changes
        ]
        return result.model_copy(update={"changes": changes})

    monkeypatch.setattr(fix_seam, "call_propose_fix", clean)


@pytest.mark.stub_only
async def test_a_fix_that_fails_its_checks_three_times_is_dropped_and_moves_nothing(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DOC 2.13 (D15 before it): a rewrite that states an unsupported claim on the changed title
    (the golden report's suggested title says "Organic") fails the deterministic check in every
    round. After `MAX_FIX_ROUNDS` the fix is dropped with "couldn't fix this safely" and why; the
    deferred listing keeps its status, reason, approval and current version, no version is
    drafted, and every round's model spend stays metered. Each round words the claim a little
    differently: a round that repeats an earlier one ends the rounds (the next test)."""
    from app.services.listing_health.fix_checks import MAX_FIX_ROUNDS, UNSAFE
    from app.workers import fix_seam
    from mkos_pipeline.fix import propose_fix

    proposed: list[str] = []

    async def claim(request: Any, credentials: Any) -> Any:
        result = await propose_fix(request, credentials)
        (issue,) = [i for i in request.report.issues if i.issue_key == FIX_KEY]
        proposed.append(request.request_id)
        after = _reworded(issue.fix.suggested_value, len(proposed))
        changes = [c.model_copy(update={"after": after}) for c in result.changes]
        return result.model_copy(update={"changes": changes})

    monkeypatch.setattr(fix_seam, "call_propose_fix", claim)
    made, scan_id = await _scanned(gen_world)
    before = gen_world.listing(made.listing_id)
    versions = gen_world.count("listing_versions", "listing_id = %s", [made.listing_id])
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 202, response.text
    fix_id = response.json()["fix"]["id"]
    assert "changes" not in response.json()["fix"]
    job = _job_of(gen_world, made.listing_id)
    assert await run_fix(gen_world, job) is None  # no hand-over
    status, code, message = _one(
        gen_world,
        "SELECT status, error_code, error_report_json->'errors'->0->>'message'"
        " FROM job_runs WHERE id = %s",
        [job],
    )
    assert (status, code) == ("failed", "GENERATION_FAILED")
    assert message.startswith(f"{UNSAFE}: Title: ")
    assert _fix_row(gen_world, fix_id)["state"] == "rejected"
    after = gen_world.listing(made.listing_id)
    for column in ("status", "status_reason", "approved_version_id", "current_version_id"):
        assert after[column] == before[column], column
    assert gen_world.count("listing_versions", "listing_id = %s", [made.listing_id]) == versions
    rounds = [e for e in fix_events(gen_world, fix_id) if e["kind"] == "validation"]
    assert [e["round"] for e in rounds] == list(range(1, MAX_FIX_ROUNDS + 1))
    assert all(e["passed"] is False and e["version_id"] is None for e in rounds)
    assert all(e["validation"]["checks"][0]["outcome"] == "failed" for e in rounds)
    runs = gen_world.scalar(
        "SELECT count(*) FROM agent_runs WHERE job_id = %s AND run_reason = 'health_fix'", [job]
    )
    assert runs >= MAX_FIX_ROUNDS  # a dropped fix's spend stays metered
    # the stored reasons keep the paths the engine reads; the history words them for the seller
    assert all(
        e["validation"]["checks"][0]["reasons"][0].startswith("content.title: ") for e in rounds
    )
    told = (await api.get(_history(fix_id), headers=_read(gen_world))).json()["events"]
    reasons = [e["checks"][0]["reasons"] for e in told if e["kind"] == "validation"]
    assert len(reasons) == MAX_FIX_ROUNDS
    assert all(r and all(t.startswith("Title: ") for t in r) for r in reasons), reasons
    one = await api.get(f"/api/v1/listing-health/fixes/{fix_id}", headers=_read(gen_world))
    assert one.json()["changes"] == []  # no version was written


@pytest.mark.stub_only
async def test_a_retry_that_repeats_a_failed_round_ends_the_rounds(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same unsupported claim every round: round 2 repeats round 1's changes, so it runs no
    check and the fix is dropped at once with round 1's reasons; no third round is paid for and
    the listing keeps its status, reason and approval."""
    from app.services.listing_health.fix_checks import UNSAFE
    from app.workers import fix_seam
    from app.workers.health_fix_job import REPEATED
    from mkos_pipeline.fix import propose_fix

    async def claim(request: Any, credentials: Any) -> Any:
        result = await propose_fix(request, credentials)
        (issue,) = [i for i in request.report.issues if i.issue_key == FIX_KEY]
        changes = [
            c.model_copy(update={"after": issue.fix.suggested_value}) for c in result.changes
        ]
        return result.model_copy(update={"changes": changes})

    monkeypatch.setattr(fix_seam, "call_propose_fix", claim)
    made, scan_id = await _scanned(gen_world)
    before = gen_world.listing(made.listing_id)
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 202, response.text
    fix_id = response.json()["fix"]["id"]
    job = _job_of(gen_world, made.listing_id)
    assert await run_fix(gen_world, job) is None
    status, code, message = _one(
        gen_world,
        "SELECT status, error_code, error_report_json->'errors'->0->>'message'"
        " FROM job_runs WHERE id = %s",
        [job],
    )
    assert (status, code) == ("failed", "GENERATION_FAILED")
    assert message.startswith(f"{UNSAFE}: Title: ")
    rounds = [e for e in fix_events(gen_world, fix_id) if e["kind"] == "validation"]
    assert [e["round"] for e in rounds] == [1, 2]
    assert rounds[1]["validation"]["checks"][0]["reasons"] == [REPEATED]
    after = gen_world.listing(made.listing_id)
    for column in ("status", "status_reason", "approved_version_id", "current_version_id"):
        assert after[column] == before[column], column
    assert _fix_row(gen_world, fix_id)["state"] == "rejected"


@pytest.mark.stub_only
@pytest.mark.endpoint("listing_health_scans_fix", case="success")
@pytest.mark.endpoint("listing_health_fixes_get", case="success")
async def test_fix_drafts_a_version_a_second_member_approves(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    made, scan_id = await _scanned(gen_world)
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 202, response.text
    body = response.json()
    fix = body["fix"]
    assert fix["state"] == "proposed" and fix["before_version_id"] == str(made.version_id)
    skipped = {s["issue_key"]: s["reason"] for s in body["skipped"]}
    assert skipped.get("k01:main_keyword_bullets") == "below_threshold"  # a low issue, unnamed
    before = gen_world.listing(made.listing_id)
    # deferred (`generated` leaves it validated): nothing moves before the checks pass
    assert before["status"] in ("validated", "needs_review")
    job = _job_of(gen_world, made.listing_id)
    assert fix["job_id"] == str(job)
    apply = await run_fix(gen_world, job)
    assert apply is not None
    for ran in (job, apply):
        status, code = _one(
            gen_world, "SELECT status, error_code FROM job_runs WHERE id = %s", [ran]
        )
        assert (status, code) == ("succeeded", None)
    row = _fix_row(gen_world, fix["id"])
    assert row["state"] == "validated" and row["after"] is not None
    assert gen_world.scalar(
        "SELECT validated_at FROM optimization_versions WHERE id = %s", [fix["id"]]
    )
    events = fix_events(gen_world, fix["id"])
    [request] = [e for e in events if e["kind"] == "request"]
    assert request["prior_status"] == before["status"]
    assert request["prior_approved_version_id"] == before["approved_version_id"]
    passes = [e for e in events if e["kind"] == "validation" and e["passed"]]
    assert [e["version_id"] for e in passes] == [None, row["after"]]  # check job, apply job
    assert passes[1]["reason_code"] == "fix_applied"
    assert [e["to_state"] for e in events if e["kind"] == "state"] == ["proposed", "validated"]
    _assert_rescored(gen_world, made.listing_id, fix["id"])
    listing = gen_world.listing(made.listing_id)
    assert listing["current_version_id"] == row["after"]
    assert listing["status"] in ("needs_review", "blocked")
    origin, parent, paths, maker = _one(
        gen_world,
        "SELECT origin, parent_version_id, changed_paths, generated_by_user_id"
        " FROM listing_versions WHERE id = %s",
        [row["after"]],
    )
    assert (origin, parent, paths) == ("regeneration", made.version_id, ["content.title"])
    assert maker == gen_world.user(OWNER)
    runs = gen_world.scalar(
        "SELECT count(*) FROM agent_runs WHERE job_id = %s AND run_reason = 'health_fix'", [job]
    )
    assert runs >= 1
    _assert_fix_tags(gen_world, made.listing_id, job)
    # the re-score's request carries the shipped pack of the category (engine 0.13.0)
    assert _rescore_summary(gen_world, row["after_scan"])["category_pack_version"] == 1
    got = await api.get(f"/api/v1/listing-health/fixes/{fix['id']}", headers=_read(gen_world))
    assert got.status_code == 200, got.text
    view = got.json()
    assert view["changed_paths"] == ["content.title"] and view["after_version_id"] == str(
        row["after"]
    )
    assert view["before_score"] is not None
    old, new = (
        _one(
            gen_world,
            "SELECT content_json->'content'->>'title' FROM listing_versions WHERE id = %s",
            [version],
        )[0]
        for version in (made.version_id, row["after"])
    )
    assert old != new
    assert view["changes"] == [{"path": "content.title", "before": old, "after": new}]
    issues = gen_world.conn.execute(
        "SELECT source, field_path, error_code, severity FROM listing_issues"
        " WHERE listing_id = %s AND status = 'open'",
        [made.listing_id],
    ).fetchall()
    assert listing["status"] == "needs_review", (listing["status_reason"], issues)
    # the requester made the version: maker-checker refuses them, a second member approves
    mine = Made(made.listing_id, row["after"], job)
    own = only_item(await post_approve(api, gen_world, OWNER, [item(mine)]))
    assert own["error"]["error_code"] == "MAKER_CHECKER_VIOLATION"
    assert _fix_row(gen_world, fix["id"])["state"] == "validated"
    approved = only_item(await post_approve(api, gen_world, REVIEWER, [item(mine)]))
    assert approved["http_status"] == 200, approved
    assert _fix_row(gen_world, fix["id"])["state"] == "approved"


@pytest.mark.stub_only
async def test_w3c14_a_fix_rescore_records_the_released_fixture_pack(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """W3C-14: the scan and the re-score build through the shipped pack index; with a fixture
    index that releases v3 of the listing's category, both scan rows store 3. (A pack released
    after the scan refuses the fix: `test_health_fix_base_inputs.py`.)"""
    from tests.unit.test_health_pack_version import released

    released(monkeypatch, CATEGORY)
    made, scan_id = await _scanned(gen_world)
    assert _rescore_summary(gen_world, scan_id)["category_pack_version"] == 3
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 202, response.text
    job = _job_of(gen_world, made.listing_id)
    assert await run_fix(gen_world, job) is not None
    row = _fix_row(gen_world, response.json()["fix"]["id"])
    assert row["after_scan"] is not None
    assert _rescore_summary(gen_world, row["after_scan"])["category_pack_version"] == 3


@pytest.mark.stub_only
async def test_a_fix_rescore_stores_its_request_pack_version(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """0046 (lane 1b): the re-score's scan row stores the category pack version its request
    carried (made to send 2 here; the builder sends none until a pack is released)."""
    from app.services.listing_health.builder import build_draft_health_listing as real
    from app.workers import health_fix_job

    def packed(*args: Any, **kwargs: Any) -> Any:
        health, ref = real(*args, **kwargs)
        return health.model_copy(update={"category_pack_version": 2}), ref

    monkeypatch.setattr(health_fix_job, "build_draft_health_listing", packed)
    made, scan_id = await _scanned(gen_world)
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 202, response.text
    job = _job_of(gen_world, made.listing_id)
    assert await run_fix(gen_world, job) is not None  # the check hands over, the apply drafts
    row = _fix_row(gen_world, response.json()["fix"]["id"])
    assert row["after_scan"] is not None
    assert _rescore_summary(gen_world, row["after_scan"])["category_pack_version"] == 2
    _assert_fix_tags(gen_world, made.listing_id, job)


@pytest.mark.stub_only
async def test_a_second_fix_while_one_is_open_is_busy(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    _made, scan_id = await _scanned(gen_world)
    assert (await _fix(api, gen_world, scan_id)).status_code == 202
    again = await _fix(api, gen_world, scan_id)
    assert again.status_code == 409
    assert again.json()["error"]["type"] in ("LISTING_BUSY", "STALE_VERSION")


@pytest.mark.stub_only
async def test_a_failed_fix_job_rejects_the_fix_and_frees_the_listing(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import fix_seam

    async def gone(*_a: Any) -> None:
        return None

    monkeypatch.setattr(fix_seam, "call_propose_fix", gone)
    made, scan_id = await _scanned(gen_world)
    before = gen_world.listing(made.listing_id)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    job = _job_of(gen_world, made.listing_id)
    await run_job(job)
    status, code, reserved = _one(
        gen_world, "SELECT status, error_code, cost_reserved_usd FROM job_runs WHERE id = %s", [job]
    )
    assert (status, code, reserved) == ("failed", "GENERATION_FAILED", 0)
    assert _fix_row(gen_world, fix["id"]) == {
        "state": "rejected",
        "after": None,
        "after_scan": None,
        "before": made.version_id,
    }
    # DOC 2.13: a failed fix never moves a deferred listing (no `failed/generation_failed`)
    after = gen_world.listing(made.listing_id)
    for column in ("status", "status_reason", "approved_version_id", "current_version_id"):
        assert after[column] == before[column], column


@pytest.mark.stub_only
@pytest.mark.parametrize("cause", ["unavailable", "failed", "untrusted"])
async def test_an_unscored_fix_drafts_no_version(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    demo_defs: str,
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
) -> None:
    """Tech-lead doc v1.1 2.13: a fix with no trusted re-score fails closed. The job fails with a
    sentence the seller reads, the fix is `rejected` with its before version kept, the base stays
    current and no version a person could approve is written."""
    from app.workers import health_fix_job, health_seam

    made, scan_id = await _scanned(gen_world)  # the before-scan uses the real stub evaluator
    judge_cost = Decimal("0.004200")
    if cause == "untrusted":
        from datetime import UTC, datetime

        from mkos_schemas.agent import AgentRunRecord

        evaluate = health_seam.call_evaluate_listing

        async def with_judge_record(*args: Any) -> Any:
            # the stub pays for no call (`agent_runs=[]`): the re-score carries one judge record
            now = datetime.now(UTC)
            record = AgentRunRecord(
                id=uuid.uuid4(),
                tenant_id=uuid.uuid4(),
                request_id="req-judge",
                agent_name="health",
                trigger="evaluate",
                model_used="judge-model",
                cost_usd=judge_cost,
                status="completed",
                started_at=now,
                created_at=now,
            )
            report = await evaluate(*args)
            assert report is not None
            return report.model_copy(update={"agent_runs": [record]})

        monkeypatch.setattr(health_seam, "call_evaluate_listing", with_judge_record)
        monkeypatch.setattr(health_fix_job, "check_report", lambda *_a, **_k: "forced")
    else:

        async def down(*_a: Any) -> Any:
            if cause == "failed":
                raise RuntimeError("evaluator down")
            return None

        monkeypatch.setattr(health_seam, "call_evaluate_listing", down)
    versions = gen_world.count("listing_versions", "listing_id = %s", [made.listing_id])
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    job = _job_of(gen_world, made.listing_id)
    await run_job(job)
    status, code, reserved, message = _one(
        gen_world,
        "SELECT status, error_code, cost_reserved_usd,"
        " error_report_json->'errors'->0->>'message' FROM job_runs WHERE id = %s",
        [job],
    )
    # a raised re-score brought back no run record: its reservation stays as the spend
    assert (status, code, reserved == 0) == ("failed", "GENERATION_FAILED", cause != "failed")
    assert message == health_fix_job.UNSCORED
    # an untrusted re-score's judge record is stored (metered, never a score); a raise with no
    # records and an unavailable score store none. The one failed round's event counts every
    # stored record, the proposal's and the re-score's.
    judged, spent = _one(
        gen_world,
        "SELECT count(*) FILTER (WHERE cost_usd = %s), coalesce(sum(cost_usd), 0) FROM agent_runs"
        " WHERE job_id = %s AND run_reason = 'health_fix'",
        [judge_cost, job],
    )
    assert judged == (1 if cause == "untrusted" else 0)
    [round_] = [e for e in fix_events(gen_world, fix["id"]) if e["kind"] == "validation"]
    assert round_["cost_usd"] == spent
    assert _fix_row(gen_world, fix["id"]) == {
        "state": "rejected",
        "after": None,
        "after_scan": None,
        "before": made.version_id,
    }
    listing = gen_world.listing(made.listing_id)
    assert listing["current_version_id"] == made.version_id
    assert gen_world.count("listing_versions", "listing_id = %s", [made.listing_id]) == versions
    scans = gen_world.count(
        "health_scans", "listing_id = %s AND reason = 'fix_verify'", [made.listing_id]
    )
    assert scans == 0


@pytest.mark.stub_only
async def test_a_stale_scan_is_409(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    from .review_support import edited

    made, scan_id = await _scanned(gen_world)
    await edited(api, gen_world, made)  # a newer version is current
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 409
    assert response.json()["error"]["type"] == "STALE_VERSION"
    assert _fixes(gen_world, made.listing_id) == 0


_NOTHING_WRITTEN = (
    "SELECT (SELECT count(*) FROM job_runs WHERE tenant_id = %s),"
    " (SELECT count(*) FROM idempotency_keys WHERE tenant_id = %s),"
    " (SELECT count(*) FROM audit_log WHERE tenant_id = %s),"
    " (SELECT count(*) FROM human_tasks WHERE tenant_id = %s),"
    " (SELECT count(*) FROM fix_events WHERE tenant_id = %s),"
    " (SELECT count(*) FROM review_decisions WHERE tenant_id = %s),"
    " (SELECT count(*) FROM optimization_versions WHERE tenant_id = %s)"
)


async def _any_scan(world: GenWorld) -> tuple[Made, uuid.UUID]:
    """A generated listing and a finished scan of it, on any engine: the refusal below reads
    only that the scan is visible, never its result, so a scan that fails on the real engine
    still serves."""
    made = await generated(world)
    job, scan_id = await enqueue_scan(
        world.tenant("acme"), version=made.version_id, listing=made.listing_id
    )
    await run_job(job)
    status = world.scalar("SELECT status FROM health_scans WHERE id = %s", [scan_id])
    assert status in ("succeeded", "failed"), status
    return made, scan_id


def _approved(world: GenWorld, listing_id: uuid.UUID, status: str) -> None:
    """`status` with the current version as the approved one (a test arrangement only, the
    `set_status` way), so the approval pointer the refusal must keep is not null."""
    with world.conn.transaction():
        world.conn.execute("SET LOCAL session_replication_role = replica")
        world.conn.execute(
            "UPDATE listings SET status = %s, status_reason = NULL,"
            " approved_version_id = current_version_id WHERE id = %s",
            [status, listing_id],
        )


@pytest.mark.parametrize(
    "status", ["blocked", "failed", "published", "validated", "needs_review", "approved"]
)
async def test_no_propose_fix_is_409_and_nothing_moves(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    demo_defs: str,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
) -> None:
    """A pipeline pin without `propose_fix`: 409 `NOT_IMPLEMENTED` "Fixes are not available yet."
    before anything is written. The listing keeps its status, reason and approval; no fix, fix
    event, job, question, review decision, audit row or idempotency key is written (DOC 2.13: a
    refused fix moves nothing). Engine-independent: not `stub_only`."""
    import mkos_pipeline
    from app.workers import fix_seam

    from .generation_support import set_status

    made, scan_id = await _any_scan(gen_world)
    if status == "approved":
        _approved(gen_world, made.listing_id, status)
        assert gen_world.listing(made.listing_id)["approved_version_id"] is not None
    else:
        set_status(gen_world, made.listing_id, status)
    tenant = [gen_world.tenant("acme")] * 7
    before = gen_world.listing(made.listing_id)
    was = _one(gen_world, _NOTHING_WRITTEN, tenant)
    monkeypatch.delattr(mkos_pipeline, "propose_fix", raising=False)  # a real pin has none
    fix_seam.propose_fix_available.cache_clear()  # the lookup is cached per process
    try:
        response = await _fix(api, gen_world, scan_id, {"issue_keys": [FIX_KEY]})
    finally:
        fix_seam.propose_fix_available.cache_clear()  # recomputed once the patch is undone
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["type"] == "NOT_IMPLEMENTED"
    assert error["message"] == "Fixes are not available yet."
    after = gen_world.listing(made.listing_id)
    for column in ("status", "status_reason", "approved_version_id", "current_version_id"):
        assert after[column] == before[column], column
    assert _one(gen_world, _NOTHING_WRITTEN, tenant) == was


@pytest.mark.parametrize("fixes", ["off", "pilot"])
async def test_fixes_switch_off_is_409_and_nothing_moves(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    demo_defs: str,
    monkeypatch: pytest.MonkeyPatch,
    fixes: str,
) -> None:
    """`LISTING_HEALTH_FIXES_ENABLED` off, or `pilot` without the caller's tenant, with Listing
    Health on and `propose_fix` installed: the no-`propose_fix` refusal (409 `NOT_IMPLEMENTED`
    "Fixes are not available yet."), nothing written, the listing as it was, and the tenant
    capability false. Engine-independent: not `stub_only`."""
    made, scan_id = await _any_scan(gen_world)
    switch(monkeypatch, "on", str(uuid.uuid4()), fixes=fixes)
    tenant = [gen_world.tenant("acme")] * 7
    before = gen_world.listing(made.listing_id)
    was = _one(gen_world, _NOTHING_WRITTEN, tenant)
    response = await _fix(api, gen_world, scan_id, {"issue_keys": [FIX_KEY]})
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["type"] == "NOT_IMPLEMENTED"
    assert error["message"] == "Fixes are not available yet."
    after = gen_world.listing(made.listing_id)
    for column in ("status", "status_reason", "approved_version_id", "current_version_id"):
        assert after[column] == before[column], column
    assert _one(gen_world, _NOTHING_WRITTEN, tenant) == was
    # a foreign or missing scan is still a 404 first
    missing = await _fix(api, gen_world, uuid.uuid4(), {"issue_keys": [FIX_KEY]})
    assert missing.status_code == 404, missing.text
    me = await api.get("/api/v1/tenants/me", headers=_read(gen_world))
    assert me.json()["capabilities"]["listing_health_fixes_enabled"] is False


@pytest.mark.stub_only
async def test_fixes_switch_pilot_with_the_tenant_is_202(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`pilot` with the caller's tenant in `V2_PILOT_TENANT_IDS` (Listing Health on for all): the
    fix is accepted, and the tenant capability says so."""
    made, scan_id = await _scanned(gen_world)
    switch(monkeypatch, "on", str(gen_world.tenant("acme")), fixes="pilot")
    response = await _fix(api, gen_world, scan_id, {"issue_keys": [FIX_KEY]})
    assert response.status_code == 202, response.text
    assert response.json()["fix"] is not None
    assert _fixes(gen_world, made.listing_id) == 1
    me = await api.get("/api/v1/tenants/me", headers=_read(gen_world))
    assert me.json()["capabilities"]["listing_health_fixes_enabled"] is True


@pytest.mark.stub_only
async def test_fixes_switch_off_before_the_job_drafts_nothing(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fix check job reads `LISTING_HEALTH_FIXES_ENABLED` for its tenant: switched off
    between the request and the job (Listing Health still on), it reserves nothing, calls no
    model, drafts no version, and the fix is rejected (a queued fix fails closed)."""
    from app.workers import fix_seam

    calls: list[Any] = []

    async def spy(*args: Any) -> None:
        calls.append(args)

    made, scan_id = await _scanned(gen_world)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    switch(monkeypatch, "on", fixes="off")
    monkeypatch.setattr(fix_seam, "call_propose_fix", spy)
    job = _job_of(gen_world, made.listing_id)
    await run_job(job)
    assert calls == []
    status, code, reserved = _one(
        gen_world, "SELECT status, error_code, cost_reserved_usd FROM job_runs WHERE id = %s", [job]
    )
    assert (status, code, reserved) == ("failed", "GENERATION_FAILED", 0)
    assert _fix_row(gen_world, fix["id"])["state"] == "rejected"


@pytest.mark.stub_only
@pytest.mark.endpoint("listing_health_scans_fix", case="validation")
@pytest.mark.parametrize(
    "body", [{"issue_keys": []}, {"issue_keys": ["t99:nope"]}, {"issue_keys": [FIX_KEY], "x": 1}]
)
async def test_bad_issue_keys_are_422(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, body: Any
) -> None:
    made, scan_id = await _scanned(gen_world)
    response = await _fix(api, gen_world, scan_id, body)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["type"] == "VALIDATION_FAILED"
    assert gen_world.listing(made.listing_id)["status"] != "generating"


@pytest.mark.stub_only
@pytest.mark.endpoint("listing_health_scans_fix", case="conflict")
async def test_replay_and_key_reuse(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    _made, scan_id = await _scanned(gen_world)
    key = f"fix-{uuid.uuid4()}"
    first = await _fix(api, gen_world, scan_id, {"issue_keys": [FIX_KEY]}, key=key)
    again = await _fix(api, gen_world, scan_id, {"issue_keys": [FIX_KEY]}, key=key)
    assert first.status_code == again.status_code == 202, first.text
    assert again.json() == first.json()
    assert _fixes(gen_world, _made.listing_id) == 1
    reused = await _fix(api, gen_world, scan_id, None, key=key)
    assert reused.status_code == 409
    assert reused.json()["error"]["type"] == "IDEMPOTENCY_KEY_REUSED"


@pytest.mark.endpoint("listing_health_scans_fix", case="wrong_role")
async def test_admin_cannot_request_a_fix(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    response = await _fix(api, gen_world, uuid.uuid4(), email=ADMIN)
    assert response.status_code == 403


@pytest.mark.endpoint("listing_health_scans_fix", case="not_found")
@pytest.mark.endpoint("listing_health_fixes_get", case="not_found")
@pytest.mark.endpoint("listing_health_fix_history", case="not_found")
@pytest.mark.endpoint("listing_health_listing_fix_history", case="not_found")
async def test_unknown_ids_are_404(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    assert (await _fix(api, gen_world, uuid.uuid4())).status_code == 404
    got = await api.get(f"/api/v1/listing-health/fixes/{uuid.uuid4()}", headers=_read(gen_world))
    assert got.status_code == 404
    for url in (_history(uuid.uuid4()), _listing_history(uuid.uuid4())):
        got = await api.get(url, headers=_read(gen_world))
        assert got.status_code == 404, url


@pytest.mark.stub_only
@pytest.mark.endpoint("listing_health_scans_fix", case="wrong_tenant")
@pytest.mark.endpoint("listing_health_fixes_get", case="wrong_tenant")
@pytest.mark.endpoint("listing_health_fixes_list", case="wrong_tenant")
@pytest.mark.endpoint("listing_health_fix_history", case="wrong_tenant")
@pytest.mark.endpoint("listing_health_listing_fix_history", case="wrong_tenant")
async def test_another_tenants_scan_and_fix_are_404(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    _made, scan_id = await _scanned(gen_world)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    bharat = "owner@bharat.test"
    assert (await _fix(api, gen_world, scan_id, email=bharat)).status_code == 404
    got = await api.get(
        f"/api/v1/listing-health/fixes/{fix['id']}", headers=_read(gen_world, bharat)
    )
    assert got.status_code == 404
    for url in (_history(fix["id"]), _listing_history(_made.listing_id)):
        assert (await api.get(url, headers=_read(gen_world))).status_code == 200, url
        assert (await api.get(url, headers=_read(gen_world, bharat))).status_code == 404, url
    listed = await api.get(LIST, headers=_read(gen_world, bharat))
    assert listed.status_code == 200 and fix["id"] not in {d["id"] for d in listed.json()["data"]}


@pytest.mark.endpoint("listing_health_scans_fix", case="missing_auth")
@pytest.mark.endpoint("listing_health_fixes_get", case="missing_auth")
@pytest.mark.endpoint("listing_health_fixes_list", case="missing_auth")
@pytest.mark.endpoint("listing_health_fix_history", case="missing_auth")
@pytest.mark.endpoint("listing_health_listing_fix_history", case="missing_auth")
async def test_missing_auth(api: httpx.AsyncClient) -> None:
    response = await api.post(
        f"/api/v1/listing-health/scans/{uuid.uuid4()}/fix", headers={"Idempotency-Key": "k-1"}
    )
    assert response.status_code == 401
    assert (await api.get(f"/api/v1/listing-health/fixes/{uuid.uuid4()}")).status_code == 401
    assert (await api.get(LIST)).status_code == 401
    assert (await api.get(_history(uuid.uuid4()))).status_code == 401
    assert (await api.get(_listing_history(uuid.uuid4()))).status_code == 401


@pytest.mark.endpoint("listing_health_scans_fix", case="invalid_token", variant="expired")
@pytest.mark.endpoint("listing_health_scans_fix", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("listing_health_scans_fix", case="invalid_token", variant="wrong_typ")
@pytest.mark.endpoint("listing_health_fixes_get", case="invalid_token", variant="expired")
@pytest.mark.endpoint("listing_health_fixes_get", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("listing_health_fixes_get", case="invalid_token", variant="wrong_typ")
@pytest.mark.endpoint("listing_health_fixes_list", case="invalid_token", variant="expired")
@pytest.mark.endpoint("listing_health_fixes_list", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("listing_health_fixes_list", case="invalid_token", variant="wrong_typ")
@pytest.mark.endpoint("listing_health_fix_history", case="invalid_token", variant="expired")
@pytest.mark.endpoint("listing_health_fix_history", case="invalid_token", variant="bad_signature")
@pytest.mark.endpoint("listing_health_fix_history", case="invalid_token", variant="wrong_typ")
@pytest.mark.endpoint("listing_health_listing_fix_history", case="invalid_token", variant="expired")
@pytest.mark.endpoint(
    "listing_health_listing_fix_history", case="invalid_token", variant="bad_signature"
)
@pytest.mark.endpoint(
    "listing_health_listing_fix_history", case="invalid_token", variant="wrong_typ"
)
@pytest.mark.parametrize("variant", ["expired", "bad_signature", "wrong_typ"])
async def test_invalid_token(api: httpx.AsyncClient, gen_world: GenWorld, variant: str) -> None:
    shim = types.SimpleNamespace(world=gen_world, tenant=gen_world.tenant)
    headers = bad_token(shim, variant)  # type: ignore[arg-type]
    response = await api.post(
        f"/api/v1/listing-health/scans/{uuid.uuid4()}/fix",
        headers={**headers, "Idempotency-Key": "k-2"},
    )
    assert response.status_code == 401
    got = await api.get(f"/api/v1/listing-health/fixes/{uuid.uuid4()}", headers=headers)
    assert got.status_code == 401
    assert (await api.get(LIST, headers=headers)).status_code == 401
    assert (await api.get(_history(uuid.uuid4()), headers=headers)).status_code == 401
    assert (await api.get(_listing_history(uuid.uuid4()), headers=headers)).status_code == 401


@pytest.mark.endpoint("listing_health_fixes_get", case="validation")
@pytest.mark.endpoint("listing_health_fix_history", case="validation")
@pytest.mark.endpoint("listing_health_listing_fix_history", case="validation")
async def test_bad_fix_id_is_422(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    got = await api.get("/api/v1/listing-health/fixes/not-a-uuid", headers=_read(gen_world))
    assert got.status_code == 422
    for url in (_history("not-a-uuid"), _listing_history("not-a-uuid")):
        assert (await api.get(url, headers=_read(gen_world))).status_code == 422, url


@pytest.mark.parametrize(("value", "pilot"), [("off", ""), ("pilot", "")])
async def test_switch_off_is_501_with_no_fix(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    demo_defs: str,
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    pilot: str,
) -> None:
    made, scan_id = await _scanned(gen_world)
    switch(monkeypatch, value, pilot or str(uuid.uuid4()))
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 501
    assert _fixes(gen_world, made.listing_id) == 0


@pytest.mark.stub_only
async def test_an_edit_supersedes_a_drafted_fix(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    """T23 (D14, CD9): a seller edit after the fix drafted its version rejects the fix, and the
    listing can take a new fix."""
    from .review_support import edited

    made, scan_id = await _scanned(gen_world)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    await run_fix(gen_world, _job_of(gen_world, made.listing_id))
    drafted = _fix_row(gen_world, fix["id"])["after"]
    assert drafted is not None
    await edited(api, gen_world, Made(made.listing_id, drafted, made.job_id))
    assert _fix_row(gen_world, fix["id"])["state"] == "rejected"
    assert _fixes(gen_world, made.listing_id) == 1
    # DOC 2.15: the seller's edit of the fix in review is kept in the fix's history
    [edit] = [e for e in fix_events(gen_world, fix["id"]) if e["kind"] == "seller_edit"]
    current = gen_world.listing(made.listing_id)["current_version_id"]
    assert edit["version_id"] == current and edit["changed_paths"]
    # the listing moved on; the fix still reads its own old and new text
    got = await api.get(f"/api/v1/listing-health/fixes/{fix['id']}", headers=_read(gen_world))
    assert got.json()["after_version_id"] == str(drafted) != str(current)
    [change] = got.json()["changes"]
    assert change["path"] == "content.title" and change["before"] != change["after"]
    assert change["after"] == gen_world.scalar(
        "SELECT content_json->'content'->>'title' FROM listing_versions WHERE id = %s", [drafted]
    )
    listed = await api.get("/api/v1/listing-health/fixes", headers=_read(gen_world))
    assert [f["id"] for f in listed.json()["data"]] == [fix["id"]]
    assert "changes" not in listed.json()["data"][0]  # the single read only


@pytest.mark.stub_only
async def test_switch_off_before_the_job_drafts_nothing(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fix job reads `LISTING_HEALTH_ENABLED` for its tenant: switched off between the
    request and the job, it reserves nothing, calls no model, drafts no version, and the fix is
    rejected (guard-must-fail: drop the job's check and a version is drafted)."""
    from app.workers import fix_seam

    calls: list[Any] = []

    async def spy(*args: Any) -> None:
        calls.append(args)

    made, scan_id = await _scanned(gen_world)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    switch(monkeypatch, "pilot", str(uuid.uuid4()))
    monkeypatch.setattr(fix_seam, "call_propose_fix", spy)
    job = _job_of(gen_world, made.listing_id)
    await run_job(job)
    assert calls == []
    status, code, reserved = _one(
        gen_world, "SELECT status, error_code, cost_reserved_usd FROM job_runs WHERE id = %s", [job]
    )
    assert (status, code, reserved) == ("failed", "GENERATION_FAILED", 0)
    assert _fix_row(gen_world, fix["id"])["state"] == "rejected"


@pytest.mark.stub_only
async def test_a_bullet_stating_an_unbacked_critical_fact_is_asked_first(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    """B10 `[fix-drop-claim]` on the request path (fix round 1, F4): the draft's bullet says
    "cotton", the product has no fabric_type and the template's fabric_type values include
    Cotton, so a fix of a bullets issue asks for fabric_type and does not target the bullet: no
    fix row, no job, the listing unchanged."""
    import json

    made, scan_id = await _scanned(gen_world)
    content = gen_world.scalar(
        "SELECT content_json FROM listing_versions WHERE id = %s", [made.version_id]
    )
    bullets = content["content"]["bullets"]
    product = gen_world.scalar("SELECT product_id FROM listings WHERE id = %s", [made.listing_id])
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        # the bullet states the fact; the seller never gave it
        gen_world.conn.execute(
            "UPDATE listing_versions SET content_json = jsonb_set(content_json,"
            " '{content,bullets,0}', to_jsonb(%s::text)) WHERE id = %s",
            [f"Soft cotton fabric. {bullets[0]}"[:200], made.version_id],
        )
        gen_world.conn.execute(
            "UPDATE products SET attributes = attributes - 'fabric_type' WHERE id = %s", [product]
        )
        report = gen_world.scalar("SELECT report FROM health_scans WHERE id = %s", [scan_id])
        issue = dict(report["issues"][0])
        issue.update(issue_key="s02:bullets_thin", check_ids=["S02"], fix=None)
        report["issues"] = [issue, *report["issues"]]
        gen_world.conn.execute(
            "UPDATE health_scans SET report = %s::jsonb WHERE id = %s",
            [json.dumps(report), scan_id],
        )
    before = gen_world.listing(made.listing_id)
    response = await _fix(api, gen_world, scan_id, {"issue_keys": ["s02:bullets_thin"]})
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["fix"] is None
    assert [(a["issue_key"], a["task_id"] is not None) for a in body["asks"]] == [
        ("s02:bullets_thin", True)
    ]
    # the question keeps its scan, issue and checks, so its answer can be tied to the check
    [task] = [a["task_id"] for a in body["asks"]]
    assert gen_world.scalar(
        "SELECT reason FROM audit_log WHERE entity_type = 'product' AND entity_id = %s"
        " AND action = 'product.health_question_asked'",
        [product],
    ) == (f"task={task} scan={scan_id} issue=s02:bullets_thin checks=S02")
    assert _fixes(gen_world, made.listing_id) == 0
    assert gen_world.listing(made.listing_id)["status"] == before["status"]


@pytest.mark.stub_only
async def test_an_issue_the_report_leaves_to_the_seller_starts_no_fix(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    """Prod, 24 Dec: a "wrong fact" issue (T06 with S07, effort 2) is the seller's to settle. The
    202 names it as a question: no fix row, no job, the listing unchanged."""
    import json

    made, scan_id = await _scanned(gen_world)
    report = gen_world.scalar("SELECT report FROM health_scans WHERE id = %s", [scan_id])
    issue = dict(report["issues"][0])
    issue.update(
        issue_key="wrong_fact",
        root_cause="wrong_fact",
        check_ids=["S07", "T06"],
        effort=2,
        fix=None,
    )
    report["issues"] = [issue, *report["issues"]]
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        gen_world.conn.execute(
            "UPDATE health_scans SET report = %s::jsonb WHERE id = %s",
            [json.dumps(report), scan_id],
        )
    before = gen_world.listing(made.listing_id)
    response = await _fix(api, gen_world, scan_id, {"issue_keys": ["wrong_fact"]})
    assert response.status_code == 202, response.text
    assert response.json() == {
        "fix": None,
        "asks": [{"issue_key": "wrong_fact", "check_ids": ["S07", "T06"], "task_id": None}],
        "skipped": [],
    }
    assert _fixes(gen_world, made.listing_id) == 0
    assert gen_world.listing(made.listing_id)["status"] == before["status"]


@pytest.mark.stub_only
async def test_a_field_label_or_a_short_word_in_a_bullet_is_not_a_claim(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    """Fix round 2 (B10 false claims) on the request path: with fabric_type, size and country of
    origin unbacked, a bullet "Net Quantity: 1 N, men's fit, made to last in it" and a
    description "... room to move in it." state none of them ("Net Quantity" is the net_quantity label, not the fabric Net; "s", "in", "it" are not a
    size or a country code), so the bullet is a fix target and a fix is accepted."""
    import json

    made, scan_id = await _scanned(gen_world)
    product = gen_world.scalar("SELECT product_id FROM listings WHERE id = %s", [made.listing_id])
    template = gen_world.scalar(
        "SELECT t.attributes FROM listings l JOIN category_templates t"
        " ON t.marketplace = l.marketplace AND t.category = l.category AND t.is_current"
        " WHERE l.id = %s",
        [made.listing_id],
    )
    assert "Net" in template["specs"]["fabric_type"]["allowed_values"]
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        gen_world.conn.execute(
            "UPDATE listing_versions SET content_json = jsonb_set(content_json,"
            " '{content,bullets}', %s::jsonb) WHERE id = %s",
            [json.dumps(["Net Quantity: 1 N, men's fit, made to last in it"]), made.version_id],
        )
        gen_world.conn.execute(  # the seeded description says "cotton", a real claim
            "UPDATE listing_versions SET content_json = jsonb_set(content_json,"
            " '{content,description}', to_jsonb(%s::text)) WHERE id = %s",
            ["A kurta set for everyday wear, with room to move in it.", made.version_id],
        )
        gen_world.conn.execute(
            "UPDATE products SET attributes = attributes - 'fabric_type' - 'size' WHERE id = %s",
            [product],
        )
        report = gen_world.scalar("SELECT report FROM health_scans WHERE id = %s", [scan_id])
        issue = dict(report["issues"][0])
        issue.update(issue_key="s02:bullets_thin", check_ids=["S02"], fix=None)
        report["issues"] = [issue, *report["issues"]]
        gen_world.conn.execute(
            "UPDATE health_scans SET report = %s::jsonb WHERE id = %s",
            [json.dumps(report), scan_id],
        )
    await restamp(gen_world, gen_world.tenant("acme"), scan_id)
    response = await _fix(api, gen_world, scan_id, {"issue_keys": ["s02:bullets_thin"]})
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["asks"] == []
    assert body["fix"] is not None
    assert _fixes(gen_world, made.listing_id) == 1


# ---- fix round 1, F5: `GET /listing-health/fixes` (AC15) ----


@pytest.mark.endpoint("listing_health_fixes_list", case="validation")
async def test_fix_list_bad_queries_are_422(api: httpx.AsyncClient, gen_world: GenWorld) -> None:
    for query in ("?state=nope", "?listing_id=not-a-uuid", "?limit=0"):
        got = await api.get(LIST + query, headers=_read(gen_world))
        assert got.status_code == 422, query


@pytest.mark.stub_only
@pytest.mark.endpoint("listing_health_fixes_list", case="success")
async def test_fix_list_newest_first_with_filters_and_cursor(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.workers import fix_seam

    async def gone(*_a: Any) -> None:
        return None

    # two listings: the first fix rejected by its failed job, the second proposed
    with monkeypatch.context() as patched:
        patched.setattr(fix_seam, "call_propose_fix", gone)
        made, scan_id = await _scanned(gen_world)
        first = (await _fix(api, gen_world, scan_id)).json()["fix"]
        await run_job(_job_of(gen_world, made.listing_id))
    _other, other_scan = await _scanned(gen_world)
    third = (await _fix(api, gen_world, other_scan)).json()["fix"]
    assert _fix_row(gen_world, first["id"])["state"] == "rejected"
    mine = await api.get(f"{LIST}?listing_id={made.listing_id}", headers=_read(gen_world))
    assert mine.status_code == 200, mine.text
    assert [d["id"] for d in mine.json()["data"]] == [first["id"]]
    assert mine.json()["data"][0]["before_score"] is not None
    proposed = await api.get(f"{LIST}?state=proposed", headers=_read(gen_world))
    ids = [d["id"] for d in proposed.json()["data"]]
    assert third["id"] in ids and first["id"] not in ids
    assert all(d["state"] == "proposed" for d in proposed.json()["data"])
    # newest first, one per page, the cursor walks on
    page1 = (await api.get(f"{LIST}?limit=1", headers=_read(gen_world))).json()
    assert page1["page"]["has_more"] is True and page1["data"][0]["id"] == third["id"]
    cursor = page1["page"]["next_cursor"]
    page2 = (await api.get(f"{LIST}?limit=1&cursor={cursor}", headers=_read(gen_world))).json()
    assert page2["data"][0]["id"] == first["id"]


@pytest.mark.stub_only
async def test_fix_list_reads_a_page_in_a_fixed_number_of_queries(
    gen_world: GenWorld, demo_defs: str, api: httpx.AsyncClient
) -> None:
    """No N+1: the page's scores, versions and warnings are one query each, so a page of 1 and
    a page of 2 cost the same."""
    from app.repositories.uow import tenant_uow
    from app.services.listing_health.fixes import list_fixes
    from sqlalchemy import event

    for _ in range(2):
        _made, scan_id = await _scanned(gen_world)
        fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
        await run_fix(gen_world, uuid.UUID(fix["job_id"]))
    counts = []
    for limit in (1, 2):
        async with tenant_uow(gen_world.tenant("acme")) as uow:
            seen: list[str] = []
            sync = uow.optimization_versions.db.sync_session.get_bind()

            def count(*args: Any, seen: list[str] = seen) -> None:
                seen.append(args[2])

            event.listen(sync, "before_cursor_execute", count)
            try:
                rows, _more = await list_fixes(
                    uow, listing_id=None, state="validated", after=None, limit=limit
                )
            finally:
                event.remove(sync, "before_cursor_execute", count)
            assert len(rows) == limit
            counts.append(len(seen))
    assert counts[0] == counts[1], counts


async def test_fix_list_switch_off_is_501(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch, "off")
    assert (await api.get(LIST, headers=_read(gen_world))).status_code == 501


# ---- Week 1 v1.1 (DOC 2.13, 2.15, M5-02): the fix history ----


@pytest.mark.stub_only
@pytest.mark.endpoint("listing_health_fix_history", case="success")
@pytest.mark.endpoint("listing_health_listing_fix_history", case="success")
async def test_the_fix_history_reads_every_event_oldest_first(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    """A drafted fix's history: the state moves (written by the log triggers), the request with
    the listing's status and approval at request time, the passing round (its four checks; the
    stub marketplace has no dry run, so `not_validated`) and, after a reviewer's reject, the
    feedback row with the reason code and words. The listing's history holds the same events."""
    made, scan_id = await _scanned(gen_world)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    await run_fix(gen_world, uuid.UUID(fix["job_id"]))
    drafted = _fix_row(gen_world, fix["id"])["after"]
    mine = Made(made.listing_id, drafted, made.job_id)
    rejected = only_item(
        await post_approve(
            api,
            gen_world,
            REVIEWER,
            [item(mine, "reject", reason_code="poor_quality", feedback="  Too salesy.  ")],
        )
    )
    assert rejected["http_status"] == 200, rejected
    got = await api.get(_history(fix["id"]), headers=_read(gen_world))
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["fix_id"] == fix["id"] and body["listing_id"] == str(made.listing_id)
    events = body["events"]
    assert [e["seq"] for e in events] == sorted(e["seq"] for e in events)
    kinds = [e["kind"] for e in events]
    assert {"state", "request", "validation", "feedback"} <= set(kinds)
    assert [e["to_state"] for e in events if e["kind"] == "state"] == [
        "proposed",
        "validated",
        "rejected",
    ]
    [request] = [e for e in events if e["kind"] == "request"]
    assert request["prior_status"] in ("validated", "needs_review")
    assert FIX_KEY in request["issue_keys"]
    passed = [e for e in events if e["kind"] == "validation" and e["passed"]]
    assert passed and [c["check"] for c in passed[0]["checks"]] == [
        "deterministic",
        "marketplace",
        "rescore",
        "regression",
    ]
    assert passed[0]["checks"][1]["outcome"] == "not_validated"
    [feedback] = [e for e in events if e["kind"] == "feedback"]
    assert feedback["reason_code"] == "poor_quality" and feedback["note"] == "Too salesy."
    assert feedback["version_id"] == str(drafted)
    assert "changes" not in passed[0] and "report" not in passed[0]  # content stays out
    listing = await api.get(_listing_history(made.listing_id), headers=_read(gen_world))
    assert listing.status_code == 200, listing.text
    assert listing.json()["fix_id"] is None and listing.json()["truncated"] is False
    assert [e["id"] for e in listing.json()["events"]] == [e["id"] for e in events]


async def test_the_fix_history_switch_off_is_501(
    api: httpx.AsyncClient, gen_world: GenWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    switch(monkeypatch, "off")
    for url in (_history(uuid.uuid4()), _listing_history(uuid.uuid4())):
        assert (await api.get(url, headers=_read(gen_world))).status_code == 501, url
