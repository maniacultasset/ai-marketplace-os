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


# ---- v2-5 W2-A T33 (CD14): the adopted branch ignores every V2 switch ----


def test_publish_and_review_read_no_v2_switch() -> None:
    """The adopted publish branch and the D8 relaxation depend only on the root version origin;
    turning `LISTING_HEALTH_ENABLED` or `LISTING_HEALTH_ADOPT_ENABLED` off must not send a full
    update to a listing Kuinn did not create (guard: gating the branch on a switch fails here)."""
    from app.core.flags import V2_SWITCHES
    from app.services import review
    from app.services.listing_health import adopt
    from app.workers import publish

    for module in (publish, review, adopt):
        tree = ast.parse(inspect.getsource(module))
        for node in ast.walk(tree):  # docstrings may name the switches; code may not
            body = getattr(node, "body", None)
            first = body[0] if isinstance(body, list) and body else None
            docstring = (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            )
            if docstring and isinstance(body, list):
                body[0] = ast.Pass()
        code = ast.unparse(tree)
        assert "v2_feature_on" not in code, module.__name__
        for name in V2_SWITCHES:
            assert name not in code and name.lower() not in code, (module.__name__, name)


async def test_adopted_listing_with_every_switch_off_is_still_one_patch_of_the_diff() -> None:
    """Every V2 switch `off` (the default): a manual edit of an adopted listing publishes as one
    PATCH of its diff, and its gates still use the relaxation (`test_review_adopted_gates.py`)."""
    from app.core.config import get_settings
    from app.core.flags import V2_SWITCHES, v2_feature_on
    from tests.unit.test_publish_adopted_branch import CTX, SKU, _payload, _prep

    settings = get_settings()
    assert not any(v2_feature_on(name, CTX.tenant_id, settings) for name in V2_SWITCHES)  # type: ignore[arg-type]
    from app.workers import publish

    plan = publish._plan_new(CTX, _prep(("content.title",), applied=True), _payload())
    assert (plan.operation, plan.per_sku) == ("patch", {SKU: ("content.title",)})
