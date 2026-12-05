"""v2-2 T18 (AC3, AC4; B7): the driver's job-row check, its switch read and its actor.

The job must be an `import_draft` job whose entity is the payload's batch; the switch is read
with the job row's tenant; the actor is the requester's live membership with `listing:generate`
(none, or a reviewer, fails `PERMISSION_DENIED`), and nothing is sent in any refusal."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.config import get_settings
from app.services.bulk_draft import driver
from app.workers.errors import JobFailed
from app.workers.registry import JobContext, Outcome
from mkos_schemas.enums import JobKind

TENANT = uuid.UUID("6a0f1e2d-3c4b-4a59-8e7f-1a2b3c4d5e6f")
USER = uuid.uuid4()
BATCH = uuid.uuid4()


def ctx(**payload: Any) -> JobContext:
    body = {"op": "import_draft", "batch_id": str(BATCH), "marketplaces": ["amazon"]}
    body.update(payload)
    return JobContext(uuid.uuid4(), TENANT, JobKind.BULK_IMPORT, "req", body)


class World:
    def __init__(self) -> None:
        self.job = SimpleNamespace(
            entity_type="import_draft", entity_id=BATCH, tenant_id=TENANT, created_by=USER
        )
        self.role: str | None = "operator"
        self.drove = False


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Any:
    w = World()

    class _Jobs:
        async def get_by_id(self, _id: Any) -> Any:
            return w.job

        async def sent_in_batch(self, _id: Any) -> set[Any]:
            return set()

    @asynccontextmanager
    async def uow(*_: Any, **__: Any) -> Any:
        yield SimpleNamespace(job_runs=_Jobs())

    @asynccontextmanager
    async def session_uow(*_: Any, **__: Any) -> Any:
        yield object()

    class _Members:
        def __init__(self, _s: Any) -> None:
            pass

        async def probe(self, tenant: Any, user: Any) -> Any:
            if w.role is None:
                return None
            return SimpleNamespace(user_id=user, tenant_id=tenant, role=w.role, email="e@x.test")

    async def items(*_: Any) -> Any:
        from collections import Counter

        return [], Counter()

    async def drive(*_: Any) -> Any:
        w.drove = True
        return driver.Tally()

    monkeypatch.setattr(driver, "tenant_uow", uow)
    monkeypatch.setattr(driver, "unit_of_work", session_uow)
    monkeypatch.setattr(driver, "MembershipRepository", _Members)
    monkeypatch.setattr(driver, "_items", items)
    monkeypatch.setattr(driver, "drive", drive)
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    get_settings.cache_clear()
    yield w
    get_settings.cache_clear()


def code(exc: JobFailed) -> str:
    assert exc.report.error_code is not None
    return exc.report.error_code.value


async def test_operator_proceeds(world: World) -> None:
    outcome = await driver.run_draft(ctx())
    assert isinstance(outcome, Outcome) and outcome.status == "succeeded"
    assert world.drove
    assert outcome.result is not None and "import_id" not in outcome.result


@pytest.mark.parametrize(
    ("change", "payload"),
    [
        ({"entity_type": "import"}, {}),
        ({"entity_id": uuid.uuid4()}, {}),
        ({}, {"batch_id": "not-a-uuid"}),
        ({}, {"marketplaces": []}),
    ],
    ids=["entity_type", "entity_id", "bad_batch", "no_markets"],
)
async def test_a_mismatched_job_fails_and_sends_nothing(
    world: World, change: dict[str, Any], payload: dict[str, Any]
) -> None:
    for key, value in change.items():
        setattr(world.job, key, value)
    with pytest.raises(JobFailed) as caught:
        await driver.run_draft(ctx(**payload))
    assert code(caught.value) == "IMPORT_FAILED" and not world.drove


@pytest.mark.parametrize("role", [None, "reviewer", "admin"])
async def test_no_actor_is_permission_denied(world: World, role: str | None) -> None:
    world.role = role
    with pytest.raises(JobFailed) as caught:
        await driver.run_draft(ctx())
    assert code(caught.value) == "PERMISSION_DENIED" and not world.drove


async def test_no_requester_is_permission_denied(world: World) -> None:
    world.job.created_by = None
    with pytest.raises(JobFailed) as caught:
        await driver.run_draft(ctx())
    assert code(caught.value) == "PERMISSION_DENIED" and not world.drove


async def test_the_actor_carries_the_job_jti(world: World) -> None:
    job_id = uuid.uuid4()
    actor = await driver.actor_for(TENANT, USER, job_id)
    assert actor is not None and actor.jti == f"job:{job_id}" and actor.user_id == USER
