"""v2-5 T33 (AC17): the fix hooks never read the Listing Health switch (a fix that exists keeps
moving with its version when the switch is off), and with no fix row each makes one read and no
write. The routes' 501 under `off` and under `pilot` without the caller's tenant is proved over
HTTP in `tests/integration/test_health_fix_api.py` (guard-must-fail: a truthy read of the setting
answers 202 there)."""

from __future__ import annotations

import ast
import inspect
import types
import uuid
from typing import Any

import pytest
from app.services.listing_health import fixes, verify
from app.workers import health_fix_job


def test_the_fix_job_reads_the_switch() -> None:
    """The job itself asks `v2_feature_on` for its tenant (proved over the DB in
    `test_health_fix_api.py::test_switch_off_before_the_job_drafts_nothing`)."""
    assert "v2_feature_on(FLAG, ctx.tenant_id" in inspect.getsource(health_fix_job)


@pytest.mark.parametrize("module", [fixes, verify])
def test_the_fix_hooks_read_no_switch(module: types.ModuleType) -> None:
    tree = ast.parse(inspect.getsource(module))
    names = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    } | {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert "v2_feature_on" not in names and "app.core.flags" not in names
    assert "listing_health_enabled" not in inspect.getsource(module)


class _Fixes:
    def __init__(self) -> None:
        self.reads: list[str] = []
        self.writes: list[str] = []

    async def by_after_version(self, version_id: uuid.UUID) -> None:
        self.reads.append("by_after_version")

    async def open_for_listing(self, listing_id: uuid.UUID, **_: Any) -> None:
        self.reads.append("open_for_listing")

    async def get(self, fix_id: uuid.UUID) -> None:
        self.reads.append("get")

    async def move(self, *_: Any, **__: Any) -> bool:
        self.writes.append("move")
        return True


def _uow() -> Any:
    return types.SimpleNamespace(optimization_versions=_Fixes())


@pytest.mark.parametrize("hook", [fixes.on_approved, fixes.on_rejected, fixes.on_published])
async def test_version_hooks_with_no_fix_read_once(hook: Any) -> None:
    uow = _uow()
    assert await hook(uow, uuid.uuid4(), uuid.uuid4()) is False
    assert (uow.optimization_versions.reads, uow.optimization_versions.writes) == (
        ["by_after_version"],
        [],
    )


async def test_reconcile_with_no_fix_reads_once() -> None:
    uow = _uow()
    await fixes.reconcile(uow, types.SimpleNamespace(id=uuid.uuid4(), current_version_id=None))
    assert uow.optimization_versions.reads == ["open_for_listing"]
    assert uow.optimization_versions.writes == []


@pytest.mark.parametrize("status", ["failed", "dead_letter", "cancelled", "succeeded"])
async def test_job_failure_hook_ignores_other_jobs(status: str) -> None:
    uow = _uow()
    job = types.SimpleNamespace(id=uuid.uuid4(), status=status, payload_json={"mode": "sections"})
    assert await fixes.on_fix_job_failed(uow, job) is False
    assert uow.optimization_versions.reads == []
