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
