"""0052 `fix_restore.prior_state` without a database: only a `health_fix` check job that ended
without a version, whose fix's `request` row recorded a `blocked` or `failed` state with a
reason, gives a state to put back. Everything else keeps the V1 `failed/generation_failed` move."""

from __future__ import annotations

import types
import uuid
from typing import Any

import pytest
from app.services.listing_health.fix_restore import PriorState, prior_state

FIX = uuid.uuid4()
JOB = uuid.uuid4()


class _Fixes:
    def __init__(self, fix: Any) -> None:
        self.fix = fix

    async def get(self, fix_id: uuid.UUID) -> Any:
        return self.fix if fix_id == FIX else None


class _Events:
    def __init__(self, request: Any) -> None:
        self.request = request

    async def request_of(self, fix_id: uuid.UUID) -> Any:
        return self.request if fix_id == FIX else None


def _uow(*, after: uuid.UUID | None = None, request: Any = "default") -> Any:
    if request == "default":
        request = _request()
    fix = types.SimpleNamespace(after_version_id=after)
    return types.SimpleNamespace(optimization_versions=_Fixes(fix), fix_events=_Events(request))


def _request(
    status: str = "blocked", reason: str | None = "validation_errors", job: Any = JOB
) -> Any:
    return types.SimpleNamespace(prior_status=status, prior_status_reason=reason, job_run_id=job)


def _job(status: str = "failed", **payload: Any) -> Any:
    body = {"mode": "health_fix", "fix_id": str(FIX), **payload}
    return types.SimpleNamespace(id=JOB, status=status, payload_json=body)


@pytest.mark.parametrize("status", ["failed", "dead_letter", "cancelled"])
async def test_every_end_without_a_version_puts_back(status: str) -> None:
    got = await prior_state(_uow(), _job(status))
    assert got == PriorState("blocked", "validation_errors")


async def test_a_failed_listing_puts_back_its_reason() -> None:
    uow = _uow(request=_request("failed", "publish_failed"))
    assert await prior_state(uow, _job()) == PriorState("failed", "publish_failed")


@pytest.mark.parametrize(
    ("uow", "job"),
    [
        (_uow(), _job("succeeded")),
        (_uow(), _job("running")),
        (_uow(), _job(mode="auto_fix")),
        (_uow(), types.SimpleNamespace(id=JOB, status="failed", payload_json={})),
        (_uow(), _job(fix_id="not-a-uuid")),
        (_uow(), _job(fix_id=str(uuid.uuid4()))),  # no such fix
        (_uow(), _job(checked_event_id=str(uuid.uuid4()))),  # a deferred fix's apply job
        (_uow(after=uuid.uuid4()), _job()),  # the fix drafted a version
        (_uow(request=None), _job()),  # a legacy fix with no request row
        (_uow(request=_request(job=uuid.uuid4())), _job()),  # another job's request
        (_uow(request=_request("needs_review", None)), _job()),  # a deferred listing
        (_uow(request=_request("approved", None)), _job()),
        (_uow(request=_request("unknown", None)), _job()),
        (_uow(request=_request("blocked", None)), _job()),  # no reason recorded
    ],
)
async def test_anything_else_keeps_the_v1_move(uow: Any, job: Any) -> None:
    assert await prior_state(uow, job) is None


# `repair_tenant` over chained fixes: a fix asked for after an earlier failed fix recorded the
# old hook's `failed/generation_failed`, so the repair walks back to the first other prior.

LISTING = uuid.uuid4()


class _World:
    """Generate jobs newest first, each a `health_fix` job with its own fix and request."""

    def __init__(self, jobs: list[tuple[str, tuple[str, str] | None]]) -> None:
        self.jobs: list[Any] = []
        self.fixes: dict[uuid.UUID, Any] = {}
        self.requests: dict[uuid.UUID, Any] = {}
        for mode, prior in jobs:
            job_id, fix_id = uuid.uuid4(), uuid.uuid4()
            body = {"mode": mode, "fix_id": str(fix_id)}
            self.jobs.append(types.SimpleNamespace(id=job_id, status="failed", payload_json=body))
            self.fixes[fix_id] = types.SimpleNamespace(after_version_id=None)
            if prior is not None:
                self.requests[fix_id] = types.SimpleNamespace(
                    prior_status=prior[0], prior_status_reason=prior[1], job_run_id=job_id
                )
        self.listing = types.SimpleNamespace(
            id=LISTING,
            tenant_id=uuid.uuid4(),
            status="failed",
            status_reason="generation_failed",
            last_event="generation_failed",
            paused_at=None,
            archived_at=None,
        )
        self.moves: list[dict[str, Any]] = []
        self.audits: list[dict[str, Any]] = []

    def uow(self) -> Any:
        world = self

        class Listings:
            async def generation_failed_ids(self) -> list[uuid.UUID]:
                return [LISTING]

            async def get_for_update(self, listing_id: uuid.UUID) -> Any:
                return world.listing if listing_id == LISTING else None

            async def generate_job_ids(self, listing_id: uuid.UUID, *, limit: int) -> list[Any]:
                return [j.id for j in world.jobs][:limit] if listing_id == LISTING else []

            async def move(self, listing: Any, **kw: Any) -> Any:
                world.moves.append(kw)
                listing.status, listing.status_reason = kw["to"], kw["reason"]
                listing.last_event = kw["event"]
                return listing

        class Jobs:
            async def get_by_id(self, job_id: uuid.UUID) -> Any:
                return next((j for j in world.jobs if j.id == job_id), None)

        class Fixes:
            async def get(self, fix_id: uuid.UUID) -> Any:
                return world.fixes.get(fix_id)

        class Events:
            async def request_of(self, fix_id: uuid.UUID) -> Any:
                return world.requests.get(fix_id)

        class Audit:
            async def write(self, **kw: Any) -> None:
                world.audits.append(kw)

        return types.SimpleNamespace(
            listings=Listings(),
            job_runs=Jobs(),
            optimization_versions=Fixes(),
            fix_events=Events(),
            audit=Audit(),
        )


OLD = ("failed", "generation_failed")
BLOCKED = ("blocked", "validation_errors")


async def _repair(world: _World, *, apply: bool = True) -> Any:
    from app.services.listing_health.fix_restore import repair_tenant

    return await repair_tenant(world.uow(), staff_email="ops@kuinn.test", apply=apply)


def _restored_to(world: _World, prior: tuple[str, str]) -> None:
    (move,) = world.moves
    assert (move["to"], move["reason"], move["event"]) == (*prior, "fix_not_applied")
    assert move["actor"].job_id == world.jobs[0].id  # the newest job
    (audit,) = world.audits
    assert (audit["actor_type"], audit["job_id"]) == ("staff", world.jobs[0].id)


async def test_a_single_fix_is_put_back() -> None:
    world = _World([("health_fix", BLOCKED)])
    counts = await _repair(world)
    assert (counts.restored, counts.skipped) == ([LISTING], 0)
    _restored_to(world, BLOCKED)


async def test_two_chained_fixes_put_back_the_first_fix_prior() -> None:
    world = _World([("health_fix", OLD), ("health_fix", BLOCKED)])
    counts = await _repair(world)
    assert (counts.restored, counts.skipped) == ([LISTING], 0)
    _restored_to(world, BLOCKED)
    # a rerun changes nothing
    again = await _repair(world)
    assert (again.restored, again.skipped) == ([], 1)
    assert len(world.moves) == len(world.audits) == 1


async def test_three_chained_fixes_reach_a_failed_prior() -> None:
    world = _World([("health_fix", OLD), ("health_fix", OLD), ("health_fix", ("failed", "x"))])
    await _repair(world)
    _restored_to(world, ("failed", "x"))


async def test_the_dry_run_writes_nothing() -> None:
    world = _World([("health_fix", OLD), ("health_fix", BLOCKED)])
    counts = await _repair(world, apply=False)
    assert counts.restored == [LISTING]
    assert world.moves == world.audits == []
    assert world.listing.status == "failed"


@pytest.mark.parametrize(
    "jobs",
    [
        [("health_fix", OLD), ("auto_fix", BLOCKED)],  # a plain generate job breaks the chain
        [("health_fix", OLD), ("health_fix", None)],  # a legacy fix with no request row
        [("auto_fix", None), ("health_fix", BLOCKED)],  # the newest job is not a fix
        [("health_fix", OLD)],  # nothing older to put back
        [("health_fix", OLD)] * 5 + [("health_fix", BLOCKED)],  # past the chain bound
        [],
    ],
)
async def test_a_broken_chain_is_skipped(jobs: list[tuple[str, tuple[str, str] | None]]) -> None:
    world = _World(jobs)
    counts = await _repair(world)
    assert (counts.restored, counts.skipped) == ([], 1)
    assert world.moves == world.audits == []
