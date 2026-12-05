"""v2-2 T18 (B1, B9): the one `bulk_import` body routes on the payload's `op`.

No `op` is the spreadsheet import (unchanged); `import_draft` is the bulk draft driver; any other
op is a bug (`ValueError`), and neither body runs. `register_bodies()` registers exactly this
router for the kind, and keeps a body a test installed first."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from app.workers import import_jobs, registry
from app.workers.registry import JobContext, Outcome
from mkos_schemas.enums import JobKind


def ctx(payload: dict[str, Any]) -> JobContext:
    return JobContext(uuid.uuid4(), uuid.uuid4(), JobKind.BULK_IMPORT, "req", payload)


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    async def run_import(c: JobContext) -> Outcome:
        seen.append("import")
        return Outcome("succeeded")

    async def run_draft(c: JobContext) -> Outcome:
        seen.append("draft")
        return Outcome("succeeded")

    monkeypatch.setattr(import_jobs, "run_import", run_import)
    monkeypatch.setattr(import_jobs, "run_draft", run_draft)
    return seen


@pytest.mark.parametrize("payload", [{}, {"op": ""}, {"op": None}, {"retry": True}])
async def test_no_op_is_the_import(calls: list[str], payload: dict[str, Any]) -> None:
    await import_jobs.run_bulk_import_job(ctx(payload))
    assert calls == ["import"]


async def test_import_draft_is_the_driver(calls: list[str]) -> None:
    await import_jobs.run_bulk_import_job(ctx({"op": "import_draft", "batch_id": "x"}))
    assert calls == ["draft"]


@pytest.mark.parametrize("op", ["draft", "catalog_import", "IMPORT_DRAFT"])
async def test_an_unknown_op_runs_nothing(calls: list[str], op: str) -> None:
    with pytest.raises(ValueError, match="unknown bulk_import op"):
        await import_jobs.run_bulk_import_job(ctx({"op": op}))
    assert calls == []


def test_register_bodies_registers_the_router(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.workers.tasks import register_bodies

    saved = dict(registry.REGISTRY)
    try:
        registry.REGISTRY.clear()
        register_bodies()
        assert registry.body_for(JobKind.BULK_IMPORT) is import_jobs.run_bulk_import_job

        async def fake(c: JobContext) -> Outcome:
            return Outcome("succeeded")

        registry.REGISTRY.clear()
        registry.register(JobKind.BULK_IMPORT, fake)
        register_bodies()
        assert registry.body_for(JobKind.BULK_IMPORT) is fake
    finally:
        registry.REGISTRY.clear()
        registry.REGISTRY.update(saved)
