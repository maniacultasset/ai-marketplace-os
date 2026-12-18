"""0052: a rejected Listing Health fix puts its listing back as it was, over the database as
app_rw on the pipeline stub.

A fix on a `blocked` or `failed` listing moves it to `generating` at request. When the fix job
ends without a version (`failed`, `dead_letter` or `cancelled`), the terminal hook puts back the
status and reason the fix's `request` row recorded (`fix_not_applied`), writes one
`listing.fix_not_applied` audit row and rejects the fix; it never ends in
`failed/generation_failed`. A fix that passes still drafts its version, and a plain generation
that fails still ends in `failed/generation_failed`. The staff repair
`listings restore-fix-state` puts back listings the old hook had already failed, once.
"""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world, make_generating, set_status
from .health_support import fix_events, run_fix, switch
from .jobs_support import job_row
from .review_support import run_job
from .test_health_fix_api import OWNER, _fix, _fix_row, _job_of, _scanned, demo_defs

__all__ = ["demo_defs", "gen_world"]
pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]

STAFF = "ops@kuinn.test"
PRIORS = [
    ("blocked", "validation_errors"),
    ("blocked", "human_task_open"),
    ("failed", "publish_failed"),
]


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> None:
    switch(monkeypatch)


def _no_fix(monkeypatch: pytest.MonkeyPatch) -> None:
    """The engine answers nothing: the check job fails with GENERATION_FAILED."""
    from app.workers import fix_seam

    async def gone(*_a: Any) -> None:
        return None

    monkeypatch.setattr(fix_seam, "call_propose_fix", gone)


async def _requested(
    api: httpx.AsyncClient, world: GenWorld, status: str, reason: str
) -> tuple[uuid.UUID, str, uuid.UUID]:
    """A scanned listing put in `status/reason`, then a fix asked for: (listing, fix, job)."""
    made, scan_id = await _scanned(world)
    set_status(world, made.listing_id, status, reason)
    response = await _fix(api, world, scan_id)
    assert response.status_code == 202, response.text
    assert world.listing(made.listing_id)["status"] == "generating"
    return made.listing_id, response.json()["fix"]["id"], _job_of(world, made.listing_id)


def _state(world: GenWorld, listing_id: uuid.UUID) -> tuple[str, str | None, str]:
    row = world.listing(listing_id)
    return row["status"], row["status_reason"], row["last_event"]


def _audits(world: GenWorld, listing_id: uuid.UUID) -> list[tuple[Any, ...]]:
    rows = world.conn.execute(
        "SELECT actor_type, job_id, after FROM audit_log"
        " WHERE action = 'listing.fix_not_applied' AND entity_id = %s ORDER BY occurred_at",
        [listing_id],
    ).fetchall()
    return [tuple(r) for r in rows]


@pytest.mark.parametrize(("status", "reason"), PRIORS)
async def test_a_rejected_fix_puts_the_listing_back(
    api: httpx.AsyncClient,
    gen_world: GenWorld,
    demo_defs: str,
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    reason: str,
) -> None:
    _no_fix(monkeypatch)
    listing_id, fix_id, job = await _requested(api, gen_world, status, reason)
    await run_job(job)
    row = job_row(gen_world.conn, job)
    assert (row["status"], row["error_code"]) == ("failed", "GENERATION_FAILED")
    assert _state(gen_world, listing_id) == (status, reason, "fix_not_applied")
    assert _fix_row(gen_world, fix_id)["state"] == "rejected"
    assert _fix_row(gen_world, fix_id)["after"] is None
    (request,) = [e for e in fix_events(gen_world, fix_id) if e["kind"] == "request"]
    assert (request["prior_status"], request["prior_status_reason"]) == (status, reason)
    ((actor, audit_job, after),) = _audits(gen_world, listing_id)
    assert (actor, audit_job) == ("system", job)
    assert after == {"status": status, "status_reason": reason}
    # the listing is free for the next fix
    assert (
        gen_world.count(
            "optimization_versions", "listing_id = %s AND state = 'proposed'", [listing_id]
        )
        == 0
    )


async def test_a_cancelled_fix_puts_the_listing_back(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    from app.services import jobs

    listing_id, fix_id, job = await _requested(api, gen_world, "blocked", "validation_errors")
    path = f"/api/v1/jobs/{job}/cancel"
    await jobs.cancel(gen_world.principal(OWNER), job, str(uuid.uuid4()), path)
    assert job_row(gen_world.conn, job)["status"] == "cancelled"
    assert _state(gen_world, listing_id) == ("blocked", "validation_errors", "fix_not_applied")
    assert _fix_row(gen_world, fix_id)["state"] == "rejected"


async def test_a_dead_lettered_fix_puts_the_listing_back(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    from app.workers.periodic import reap_once

    listing_id, fix_id, job = await _requested(api, gen_world, "blocked", "human_task_open")
    gen_world.conn.execute(
        "UPDATE job_runs SET status = 'running', attempt = max_attempts, started_at = now(), "
        "lease_expires_at = now() - interval '1 minute' WHERE id = %s",
        [job],
    )
    await reap_once()
    assert job_row(gen_world.conn, job)["status"] == "dead_letter"
    assert _state(gen_world, listing_id) == ("blocked", "human_task_open", "fix_not_applied")
    assert _fix_row(gen_world, fix_id)["state"] == "rejected"


async def test_a_fix_that_passes_still_drafts_its_version(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    """The pipeline stub's own fix (the one `test_fix_drafts_a_version_a_second_member_approves`
    drafts): its re-score improves, so the checks pass."""
    listing_id, fix_id, job = await _requested(api, gen_world, "blocked", "validation_errors")
    await run_fix(gen_world, job)
    assert job_row(gen_world.conn, job)["status"] == "succeeded"
    status, _reason, event = _state(gen_world, listing_id)
    assert event != "fix_not_applied" and status in ("validated", "needs_review", "blocked")
    assert _fix_row(gen_world, fix_id)["after"] is not None
    assert _audits(gen_world, listing_id) == []


async def test_a_plain_generation_that_fails_still_ends_failed(gen_world: GenWorld) -> None:
    from app.services import jobs

    accepted = await make_generating(gen_world)
    path = f"/api/v1/jobs/{accepted.job_id}/cancel"
    principal = gen_world.principal("operator@acme.test")
    await jobs.cancel(principal, accepted.job_id, str(uuid.uuid4()), path)
    assert _state(gen_world, accepted.listing_id) == (
        "failed",
        "generation_failed",
        "generation_failed",
    )


async def test_the_repair_puts_back_only_listings_a_rejected_fix_failed(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.cli import run_restore_fix_state
    from app.services import generation_hooks, jobs

    async def old_hook(*_a: Any) -> bool:
        return False  # the hook before 0052

    _no_fix(monkeypatch)
    monkeypatch.setattr(generation_hooks, "_restore_after_fix", old_hook)
    hit, fix_id, job = await _requested(api, gen_world, "blocked", "validation_errors")
    await run_job(job)
    assert _state(gen_world, hit) == ("failed", "generation_failed", "generation_failed")
    plain = await make_generating(gen_world)
    path = f"/api/v1/jobs/{plain.job_id}/cancel"
    await jobs.cancel(
        gen_world.principal("operator@acme.test"), plain.job_id, str(uuid.uuid4()), path
    )
    assert _state(gen_world, plain.listing_id)[0] == "failed"
    tenant = gen_world.tenant("acme")

    assert await run_restore_fix_state(tenant, STAFF, apply=False) == 0
    assert _state(gen_world, hit) == ("failed", "generation_failed", "generation_failed")
    assert _audits(gen_world, hit) == []

    assert await run_restore_fix_state(tenant, STAFF, apply=True) == 0
    assert _state(gen_world, hit) == ("blocked", "validation_errors", "fix_not_applied")
    assert _state(gen_world, plain.listing_id) == (
        "failed",
        "generation_failed",
        "generation_failed",
    )
    ((actor, audit_job, after),) = _audits(gen_world, hit)
    assert (actor, audit_job) == ("staff", job)
    assert after == {"status": "blocked", "status_reason": "validation_errors"}
    assert _fix_row(gen_world, fix_id)["state"] == "rejected"

    # a rerun finds nothing left
    assert await run_restore_fix_state(tenant, STAFF, apply=True) == 0
    assert len(_audits(gen_world, hit)) == 1


async def test_the_repair_walks_back_through_chained_failed_fixes(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two fixes asked for before 0052: the first failed the blocked listing, so the second
    recorded `failed/generation_failed` and failed it again. The repair puts back the first
    fix's prior, with the newest job as actor and one audit row."""
    from app.cli import run_restore_fix_state
    from app.services import generation_hooks

    async def old_hook(*_a: Any) -> bool:
        return False  # the hook before 0052

    _no_fix(monkeypatch)
    monkeypatch.setattr(generation_hooks, "_restore_after_fix", old_hook)
    made, scan_id = await _scanned(gen_world)
    set_status(gen_world, made.listing_id, "blocked", "validation_errors")
    jobs: list[uuid.UUID] = []
    for _ in range(2):
        response = await _fix(api, gen_world, scan_id)
        assert response.status_code == 202, response.text
        jobs.append(_job_of(gen_world, made.listing_id))
        await run_job(jobs[-1])
        assert _state(gen_world, made.listing_id) == (
            "failed",
            "generation_failed",
            "generation_failed",
        )
    second = response.json()["fix"]["id"]
    (request,) = [e for e in fix_events(gen_world, second) if e["kind"] == "request"]
    assert (request["prior_status"], request["prior_status_reason"]) == (
        "failed",
        "generation_failed",
    )

    tenant = gen_world.tenant("acme")
    assert await run_restore_fix_state(tenant, STAFF, apply=True) == 0
    assert _state(gen_world, made.listing_id) == ("blocked", "validation_errors", "fix_not_applied")
    ((actor, audit_job, after),) = _audits(gen_world, made.listing_id)
    assert (actor, audit_job) == ("staff", jobs[-1])
    assert after == {"status": "blocked", "status_reason": "validation_errors"}

    assert await run_restore_fix_state(tenant, STAFF, apply=True) == 0
    assert len(_audits(gen_world, made.listing_id)) == 1
