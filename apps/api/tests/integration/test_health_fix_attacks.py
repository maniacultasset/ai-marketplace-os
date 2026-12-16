"""v2-5 tester attacks on the Week 1 fix (AC6-AC10, AC16): the fix job's failure outcomes, a
redelivered fix job, a reviewer's reject, a refix after each, and a scan of a SKU Kuinn does not
hold, over HTTP as app_rw on the pipeline stub.

- AC7: the seam raising -> `INTERNAL_ERROR`; a `TimeoutError` -> `JOB_TIMEOUT`; an answer off its
  targets -> `GENERATION_FAILED` (after `MAX_FIX_ROUNDS` failed rounds) with no version and its
  run records kept (invariant 7). Each rejects the fix and the one-open-fix index never sticks
  (AC10). A raise or a timeout brought back no run record, so its reservation stays as the spend
  (design 0046, metering); the untrusted answer's records are the spend, so its reservation is
  zeroed, and so are a raise's that carries the records of the calls it paid for (`agent_runs`
  on the exception). An answer with no changes ends after one round with "Kuinn found nothing to
  change.", its records kept. The deferred listing never moves (DOC 2.13).
- AC8: a fix's apply job delivered again after it drafted (the wrapper drops the claim) writes no
  second version and leaves the fix, the listing and its status as the first delivery left them.
- AC9: a reviewer's reject of the fix version rejects the fix and keeps the reason as a
  `feedback` event (DOC 2.15).
- AC6 (Week 1): a snapshot with `listing_id` NULL and no Kuinn SKU match is 409
  `LISTING_NOT_IN_KUINN` and writes nothing.
- B14: a snapshot read on a new seller account that still names the Kuinn listing of a revoked
  account is 409 `LISTING_NOT_IN_KUINN` and writes nothing.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from . import factories as f
from .conftest import LOCAL_HOSTS
from .generation_support import CATEGORY, GenWorld, gen_world
from .health_support import (
    enqueue_scan,
    fix_events,
    live_snapshot,
    run_fix,
    seed_defs,
    switch,
)
from .review_support import Made, item, only_item, post_approve, run_job

__all__ = ["gen_world"]
pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]

OWNER, REVIEWER = "owner@acme.test", "reviewer@acme.test"
FIX_KEY = "t03:title_missing_fit"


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
    from .review_support import generated

    made = await generated(world)
    job, scan_id = await enqueue_scan(
        world.tenant("acme"), version=made.version_id, listing=made.listing_id
    )
    await run_job(job)
    assert world.scalar("SELECT status FROM health_scans WHERE id = %s", [scan_id]) == "succeeded"
    return made, scan_id


async def _fix(
    api: httpx.AsyncClient, world: GenWorld, scan_id: uuid.UUID, email: str = OWNER
) -> httpx.Response:
    return await api.post(
        f"/api/v1/listing-health/scans/{scan_id}/fix",
        json={"issue_keys": [FIX_KEY]},
        headers=world.headers(email, str(uuid.uuid4())),
    )


def _row(world: GenWorld, query: str, params: list[Any]) -> tuple[Any, ...]:
    got = world.conn.execute(query, params).fetchone()
    assert got is not None
    return tuple(got)


def _state(world: GenWorld, fix_id: str) -> tuple[Any, ...]:
    return _row(
        world, "SELECT state, after_version_id FROM optimization_versions WHERE id = %s", [fix_id]
    )


def _versions(world: GenWorld, listing: uuid.UUID) -> int:
    return int(
        world.scalar("SELECT count(*) FROM listing_versions WHERE listing_id = %s", [listing])
    )


def _seam(monkeypatch: pytest.MonkeyPatch, answer: Any) -> None:
    from app.workers import fix_seam

    monkeypatch.setattr(fix_seam, "call_propose_fix", answer)


async def _raises(*_a: Any) -> Any:
    raise RuntimeError("pipeline bug")


async def _times_out(*_a: Any) -> Any:
    raise TimeoutError


class _EngineError(RuntimeError):
    """An engine failure that reports the calls it paid for before it failed."""

    def __init__(self, agent_runs: list[Any]) -> None:
        super().__init__("judge failed")
        self.agent_runs = agent_runs


PAID: list[Any] = []  # the records the last `_raises_after_paid_calls` carried


async def _raises_after_paid_calls(request: Any, credentials: Any) -> Any:
    from mkos_pipeline.fix import propose_fix

    result = await propose_fix(request, credentials)
    assert result.agent_runs  # the stub's records: what a real engine pays for
    PAID[:] = list(result.agent_runs)
    raise _EngineError(list(result.agent_runs))


async def _off_target(request: Any, credentials: Any) -> Any:
    """The stub's own answer plus a change on a field the request never targeted."""
    from mkos_pipeline.fix import propose_fix
    from mkos_schemas.health import FixChange

    result = await propose_fix(request, credentials)
    stray = FixChange(
        field_path="content.description",
        before=request.listing.content.description,
        after="Rewritten without being asked.",
    )
    return result.model_copy(update={"changes": [*result.changes, stray]})


@pytest.mark.parametrize(
    ("answer", "code", "runs"),
    [
        (_raises, "INTERNAL_ERROR", False),
        (_raises_after_paid_calls, "INTERNAL_ERROR", True),
        (_times_out, "JOB_TIMEOUT", False),
        (_off_target, "GENERATION_FAILED", True),
    ],
    ids=["raise", "raise_with_runs", "timeout", "off_target"],
)
async def test_a_failed_fix_job_rejects_the_fix_and_the_listing_takes_a_new_fix(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    demo_defs: str,
    monkeypatch: pytest.MonkeyPatch,
    answer: Any,
    code: str,
    runs: bool,
) -> None:
    made, scan_id = await _scanned(gen_world)
    versions = _versions(gen_world, made.listing_id)
    before = gen_world.listing(made.listing_id)
    _seam(monkeypatch, answer)
    first = await _fix(api, gen_world, scan_id)
    assert first.status_code == 202, first.text
    fix = first.json()["fix"]
    job = uuid.UUID(fix["job_id"])
    await run_job(job)
    status, error, reserved = _row(
        gen_world, "SELECT status, error_code, cost_reserved_usd FROM job_runs WHERE id = %s", [job]
    )
    assert (status, error) == ("failed", code)
    assert (reserved == 0) is runs  # no run record came back: the reservation is the spend
    after = gen_world.listing(made.listing_id)
    for column in ("status", "status_reason", "approved_version_id", "current_version_id"):
        assert after[column] == before[column], column
    assert _state(gen_world, fix["id"]) == ("rejected", None)
    assert _versions(gen_world, made.listing_id) == versions  # no version drafted
    recorded = gen_world.scalar(
        "SELECT count(*) FROM agent_runs WHERE job_id = %s AND run_reason = 'health_fix'", [job]
    )
    assert (recorded > 0) is runs  # invariant 7: an untrusted answer keeps its records
    # the one-open-fix index never sticks: the same scan's base is still current
    _seam(monkeypatch, _raises)
    again = await _fix(api, gen_world, scan_id)
    assert again.status_code == 202, again.text
    assert again.json()["fix"]["id"] != fix["id"]


async def test_a_raise_with_run_records_meters_them_at_their_cost(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Forward-compatible metering: the records a raised `propose_fix` exception carries are
    stored like an answer's, at their own cost, and they replace the reservation as the spend."""
    from decimal import Decimal

    made, scan_id = await _scanned(gen_world)
    before = gen_world.listing(made.listing_id)
    _seam(monkeypatch, _raises_after_paid_calls)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    job = uuid.UUID(fix["job_id"])
    await run_job(job)
    status, error, reserved = _row(
        gen_world, "SELECT status, error_code, cost_reserved_usd FROM job_runs WHERE id = %s", [job]
    )
    assert (status, error, reserved) == ("failed", "INTERNAL_ERROR", 0)
    count, cost = _row(
        gen_world,
        "SELECT count(*), coalesce(sum(cost_usd), 0) FROM agent_runs"
        " WHERE job_id = %s AND run_reason = 'health_fix'",
        [job],
    )
    assert count == len(PAID) > 0
    assert cost == sum((Decimal(str(r.cost_usd)) for r in PAID), Decimal("0"))
    assert _state(gen_world, fix["id"]) == ("rejected", None)
    assert gen_world.listing(made.listing_id)["status"] == before["status"]


async def test_an_empty_proposal_ends_after_one_round_with_no_change(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer with no changes is final at once: one proposal, one failed `validation` event,
    the fix dropped with "Kuinn found nothing to change.", and the round's records metered (no
    retry is paid for the same answer)."""
    from app.workers import health_fix_job
    from mkos_pipeline.fix import propose_fix

    proposals: list[str] = []

    async def empty(request: Any, credentials: Any) -> Any:
        proposals.append(request.request_id)
        result = await propose_fix(request, credentials)
        return result.model_copy(update={"changes": []})

    made, scan_id = await _scanned(gen_world)
    versions = _versions(gen_world, made.listing_id)
    _seam(monkeypatch, empty)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    job = uuid.UUID(fix["job_id"])
    await run_job(job)
    assert len(proposals) == 1
    status, error, reserved, message = _row(
        gen_world,
        "SELECT status, error_code, cost_reserved_usd,"
        " error_report_json->'errors'->0->>'message' FROM job_runs WHERE id = %s",
        [job],
    )
    assert (status, error, reserved) == ("failed", "GENERATION_FAILED", 0)
    assert message == health_fix_job.NO_CHANGE == "Kuinn found nothing to change."
    rounds = [e for e in fix_events(gen_world, fix["id"]) if e["kind"] == "validation"]
    assert [(e["round"], e["passed"]) for e in rounds] == [(1, False)]
    recorded = gen_world.scalar(
        "SELECT count(*) FROM agent_runs WHERE job_id = %s AND run_reason = 'health_fix'", [job]
    )
    assert recorded > 0
    assert _state(gen_world, fix["id"]) == ("rejected", None)
    assert _versions(gen_world, made.listing_id) == versions


async def test_a_fix_job_delivered_again_after_it_drafted_writes_nothing(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    """AC8 (duplicate delivery): the apply job row is put back to `queued` after it drafted the
    version (a redelivery) and run again: the wrapper drops the claim, so no second version, the
    fix still names the first version, and the listing is still waiting in review (not
    `failed`)."""
    made, scan_id = await _scanned(gen_world)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    job = await run_fix(gen_world, uuid.UUID(fix["job_id"]))
    assert job is not None  # the apply job that drafted
    state, drafted = _state(gen_world, fix["id"])
    assert state == "validated" and drafted is not None
    before = gen_world.listing(made.listing_id)
    versions = _versions(gen_world, made.listing_id)
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        gen_world.conn.execute(
            "UPDATE job_runs SET status = 'queued', finished_at = NULL, started_at = NULL,"
            " lease_expires_at = NULL WHERE id = %s",
            [job],
        )
    await run_job(job)
    assert _versions(gen_world, made.listing_id) == versions
    assert _state(gen_world, fix["id"]) == ("validated", drafted)
    after = gen_world.listing(made.listing_id)
    for column in ("status", "status_reason", "current_version_id"):
        assert after[column] == before[column], column


async def test_a_reviewer_reject_of_the_fix_version_rejects_the_fix(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    made, scan_id = await _scanned(gen_world)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    await run_fix(gen_world, uuid.UUID(fix["job_id"]))
    _, drafted = _state(gen_world, fix["id"])
    mine = Made(made.listing_id, drafted, made.job_id)
    rejected = only_item(
        await post_approve(
            api,
            gen_world,
            REVIEWER,
            [item(mine, "reject", reason_code="poor_quality", feedback="No.")],
        )
    )
    assert rejected["http_status"] == 200, rejected
    assert _state(gen_world, fix["id"]) == ("rejected", drafted)
    [feedback] = [e for e in fix_events(gen_world, fix["id"]) if e["kind"] == "feedback"]
    assert (feedback["reason_code"], feedback["note"]) == ("poor_quality", "No.")
    assert feedback["version_id"] == drafted
    got = await api.get(
        f"/api/v1/listing-health/fixes/{fix['id']}",
        headers={k: v for k, v in gen_world.headers(OWNER).items() if k != "Idempotency-Key"},
    )
    assert got.status_code == 200 and got.json()["state"] == "rejected"
    # AI never approves: the drafted version carries no approval
    assert (
        gen_world.scalar("SELECT approved_at FROM listing_versions WHERE id = %s", [drafted])
        is None
    )


async def test_a_snapshot_kuinn_does_not_hold_is_listing_not_in_kuinn(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """AC6 (Week 1 fixture): a succeeded scan of a snapshot with `listing_id` NULL and a SKU no
    Kuinn listing item holds is 409 `LISTING_NOT_IN_KUINN`; nothing is written."""
    category = seed_defs(gen_world.conn)
    tenant = gen_world.tenant("acme")
    account = f.marketplace_account(gen_world.conn, tenant)
    holder = f.listing(gen_world.conn, tenant, marketplace_account_id=account, category=category)
    _listing, snapshot = live_snapshot(
        gen_world.conn,
        tenant,
        category=category,
        listing_id=holder,
        account=account,
        seller_sku=f"NOT-IN-KUINN-{uuid.uuid4().hex[:8]}",
    )
    job, scan_id = await enqueue_scan(tenant, snapshot=snapshot)
    await run_job(job)
    status = gen_world.scalar("SELECT status FROM health_scans WHERE id = %s", [scan_id])
    assert status == "succeeded", status
    # the stored read now names no Kuinn listing (an imported SKU), and no listing item holds it
    with gen_world.conn.transaction():
        gen_world.conn.execute("SET LOCAL session_replication_role = replica")
        gen_world.conn.execute(
            "UPDATE listing_snapshots SET listing_id = NULL WHERE id = %s", [snapshot]
        )
    fixes = "SELECT count(*) FROM optimization_versions"
    count = gen_world.scalar(fixes, [])
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["type"] == "LISTING_NOT_IN_KUINN"
    assert gen_world.scalar(fixes, []) == count


async def test_a_snapshot_on_another_seller_account_is_listing_not_in_kuinn(
    api: httpx.AsyncClient, gen_world: GenWorld
) -> None:
    """B14 (fix round 1, F6): the seller revoked account S1 and connected S2; a read on S2 whose
    `listing_id` still names the S1 listing is 409 `LISTING_NOT_IN_KUINN`: no fix row, no job,
    the S1 listing untouched."""
    category = seed_defs(gen_world.conn)
    tenant = gen_world.tenant("acme")
    s1 = f.marketplace_account(gen_world.conn, tenant)
    held = f.listing(gen_world.conn, tenant, marketplace_account_id=s1, category=category)
    gen_world.conn.execute(
        "UPDATE marketplace_accounts SET status = 'revoked', token_enc = NULL,"
        " kms_key_version = NULL, revoked_at = now() WHERE id = %s",
        [s1],
    )
    s2 = f.marketplace_account(gen_world.conn, tenant)
    _listing, snapshot = live_snapshot(
        gen_world.conn, tenant, category=category, listing_id=held, account=s2
    )
    job, scan_id = await enqueue_scan(tenant, snapshot=snapshot)
    await run_job(job)
    status = gen_world.scalar("SELECT status FROM health_scans WHERE id = %s", [scan_id])
    assert status == "succeeded", status
    fixes = "SELECT count(*) FROM optimization_versions WHERE listing_id = %s"
    jobs = "SELECT count(*) FROM job_runs WHERE listing_id = %s AND kind = 'listing_generate'"
    before = gen_world.listing(held)
    response = await _fix(api, gen_world, scan_id)
    assert response.status_code == 409, response.text
    assert response.json()["error"]["type"] == "LISTING_NOT_IN_KUINN"
    assert gen_world.scalar(fixes, [held]) == 0
    assert gen_world.scalar(jobs, [held]) == 0
    assert gen_world.listing(held)["status"] == before["status"]
