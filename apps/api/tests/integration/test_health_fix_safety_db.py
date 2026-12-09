"""Tech-lead doc v1.1 2.13 over the database, as app_rw on the pipeline stub: the fix guard
(0046/06) against what the fix job writes, and the deferred fix's apply job.

- a fix with a `validation` event can no longer take the legacy `proposed -> approved` edge, and
  `validated` needs a passing event of its after-version;
- the apply job does not re-read the switch: switched off between the check and the apply, the
  checked fix is still drafted for a person;
- the residual window (design 0046 2.8 removed, reported): an apply job that crashes after the
  hand-over ends like any V1 generation (`failed/generation_failed`), its fix is rejected and the
  check job's spend stays metered.

The three-failed-rounds path is in `test_health_fix_api.py` and `test_health_fix_e2e_stub.py`.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from app.repositories.uow import tenant_uow

from .conftest import LOCAL_HOSTS
from .generation_support import GenWorld, gen_world
from .health_support import APPLY_JOB, fix_events, switch
from .review_support import run_job
from .test_health_fix_api import _fix, _fix_row, _job_of, _scanned, demo_defs

__all__ = ["demo_defs", "gen_world"]
pytestmark = [pytest.mark.allow_hosts(LOCAL_HOSTS), pytest.mark.stub_only]


@pytest.fixture(autouse=True)
def _on(monkeypatch: pytest.MonkeyPatch) -> None:
    switch(monkeypatch)


async def test_the_guard_keeps_a_checked_fix_off_the_legacy_edge(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str
) -> None:
    from app.core.errors import ConflictError
    from sqlalchemy.exc import DBAPIError

    made, scan_id = await _scanned(gen_world)
    fix_id = uuid.UUID((await _fix(api, gen_world, scan_id)).json()["fix"]["id"])
    tenant = gen_world.tenant("acme")
    async with tenant_uow(tenant) as uow:
        await uow.fix_events.add_event(
            fix_id,
            made.listing_id,
            "validation",
            round=1,
            validation={"passed": False, "checks": []},
            passed=False,
        )
    for to in ("approved", "validated"):
        # the unit of work maps the guard's refusal (GRD01) to a ConflictError, the raw
        # database error as its cause
        with pytest.raises(ConflictError, match="GRD01") as refused:
            async with tenant_uow(tenant) as uow:
                await uow.optimization_versions.move(
                    fix_id, from_states=["proposed"], to=to, at=datetime.now(UTC)
                )
        assert isinstance(refused.value.__cause__, DBAPIError)
        assert re.search(r"validated|approved", str(refused.value.__cause__))
    assert _fix_row(gen_world, str(fix_id))["state"] == "proposed"


async def test_the_apply_job_drafts_a_checked_fix_even_with_the_switch_off(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The listing left its status at hand-over: failing the apply job would move it to
    `failed`, so the switch is read by the check job only."""
    made, scan_id = await _scanned(gen_world)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    check = _job_of(gen_world, made.listing_id)
    await run_job(check)
    apply = gen_world.scalar(APPLY_JOB, [check])
    assert apply is not None
    assert gen_world.listing(made.listing_id)["status"] == "generating"
    switch(monkeypatch, "off")
    await run_job(apply)
    row = _fix_row(gen_world, fix["id"])
    assert row["state"] == "validated" and row["after"] is not None
    assert gen_world.listing(made.listing_id)["status"] in ("needs_review", "blocked")


async def test_an_apply_job_that_crashes_after_the_hand_over_is_the_reported_window(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accepted residual window (module docstring of `health_fix_job`): a crash of the apply
    job ends like a V1 generation. The fix is rejected, no version is drafted, the check job's
    model spend stays metered and its passing verdict stays in the history."""
    from app.workers import health_fix_job

    made, scan_id = await _scanned(gen_world)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    check = _job_of(gen_world, made.listing_id)
    await run_job(check)
    apply = gen_world.scalar(APPLY_JOB, [check])
    assert apply is not None

    async def crash(*_a: Any) -> Any:
        raise RuntimeError("worker crashed")

    monkeypatch.setattr(health_fix_job, "_run_apply", crash)
    await run_job(apply)
    assert gen_world.scalar("SELECT status FROM job_runs WHERE id = %s", [apply]) in (
        "failed",
        "dead_letter",
        "queued",  # a retryable crash may be queued again: the listing still waits
    )
    status = gen_world.scalar("SELECT status FROM job_runs WHERE id = %s", [apply])
    if status != "queued":
        assert _fix_row(gen_world, fix["id"])["state"] == "rejected"
        assert gen_world.listing(made.listing_id)["status"] == "failed"
    runs = gen_world.scalar(
        "SELECT count(*) FROM agent_runs WHERE job_id = %s AND run_reason = 'health_fix'",
        [check],
    )
    assert runs >= 1
    passes = [e for e in fix_events(gen_world, fix["id"]) if e["kind"] == "validation"]
    assert passes and passes[0]["passed"] is True and passes[0]["version_id"] is None


async def test_a_hand_over_that_cannot_queue_its_apply_job_moves_nothing(
    api: httpx.AsyncClient, gen_world: GenWorld, demo_defs: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The apply job is queued after the check job's terminal write, in the same transaction: a
    refusal there rolls the hand-over back whole. The check job fails, the fix is rejected, and
    the deferred listing keeps its status and approval."""
    from app.repositories.jobs import JobRunRepository

    made, scan_id = await _scanned(gen_world)
    before = gen_world.listing(made.listing_id)
    fix = (await _fix(api, gen_world, scan_id)).json()["fix"]
    check = _job_of(gen_world, made.listing_id)

    asked: list[Any] = []

    async def refused(_repo: Any, spec: Any) -> Any:
        asked.append(spec.payload)
        raise RuntimeError("enqueue refused")

    monkeypatch.setattr(JobRunRepository, "enqueue", refused)
    await run_job(check)
    [payload] = asked  # the hand-over reached the apply job's enqueue, after every check passed
    assert payload["fix_id"] == fix["id"] and payload["checked_event_id"]
    assert gen_world.scalar("SELECT status FROM job_runs WHERE id = %s", [check]) == "failed"
    assert gen_world.scalar(APPLY_JOB, [check]) is None
    assert _fix_row(gen_world, fix["id"])["state"] == "rejected"
    passes = [e for e in fix_events(gen_world, fix["id"]) if e["kind"] == "validation"]
    assert passes == []  # the passing verdict rolled back with the rest
    after = gen_world.listing(made.listing_id)
    assert after["status"] == before["status"] != "generating"
    assert after["approved_version_id"] == before["approved_version_id"]
