"""v2-2 T18 (B1, B9): the one `bulk_import` body routes on the payload's `op`.

No `op` is the spreadsheet import (unchanged); `import_draft` is the bulk draft driver;
`catalog_import` is the catalog import (v2-1 T22); `competitor_refresh` is the competitor
refresh (v2-6 W3CA-25); any other op is a bug (`ValueError`), and no
body runs. `register_bodies()` registers exactly this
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

    async def run_catalog_import(c: JobContext) -> Outcome:
        seen.append("catalog")
        return Outcome("succeeded")

    monkeypatch.setattr(import_jobs, "run_import", run_import)
    monkeypatch.setattr(import_jobs, "run_draft", run_draft)

    async def run_competitor_refresh(c: JobContext) -> Outcome:
        seen.append("competitor")
        return Outcome("succeeded")

    monkeypatch.setattr(import_jobs, "run_catalog_import", run_catalog_import)
    monkeypatch.setattr(import_jobs, "run_competitor_refresh", run_competitor_refresh)
    return seen


@pytest.mark.parametrize("payload", [{}, {"op": ""}, {"op": None}, {"retry": True}])
async def test_no_op_is_the_import(calls: list[str], payload: dict[str, Any]) -> None:
    await import_jobs.run_bulk_import_job(ctx(payload))
    assert calls == ["import"]


async def test_import_draft_is_the_driver(calls: list[str]) -> None:
    await import_jobs.run_bulk_import_job(ctx({"op": "import_draft", "batch_id": "x"}))
    assert calls == ["draft"]


async def test_catalog_import_is_the_catalog_import(calls: list[str]) -> None:
    await import_jobs.run_bulk_import_job(
        ctx({"op": "catalog_import", "marketplace_account_id": str(uuid.uuid4())})
    )
    assert calls == ["catalog"]


async def test_competitor_refresh_is_the_competitor_refresh(calls: list[str]) -> None:
    await import_jobs.run_bulk_import_job(
        ctx(
            {
                "op": "competitor_refresh",
                "listing_id": str(uuid.uuid4()),
                "marketplace_account_id": str(uuid.uuid4()),
            }
        )
    )
    assert calls == ["competitor"]


@pytest.mark.parametrize(
    "op",
    [
        "draft",
        "catalog",
        "CATALOG_IMPORT",
        "IMPORT_DRAFT",
        "comptitor_refresh",
        "COMPETITOR_REFRESH",
        "competitor",
        "fee_estimate",
    ],
)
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


# ---- v2-1 T22 consumers: the spreadsheet import hooks never act on another bulk_import job ----


class _NoSession:
    """Any use is a test failure: a hook that reads or writes for a non-import job goes red."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the import hook touched the session ({name})")


@pytest.mark.parametrize("entity_type", ["catalog_import", "import_draft", "competitor_refresh"])
async def test_import_hooks_do_nothing_for_other_bulk_import_jobs(entity_type: str) -> None:
    from types import SimpleNamespace

    from app.services.imports import hooks

    job: Any = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        entity_type=entity_type,
        entity_id=uuid.uuid4(),
        status="succeeded",
        error_report_json=None,
    )
    await hooks.import_terminal_hook(_NoSession(), job, Outcome("succeeded"))
    await hooks.import_requeue_hook(_NoSession(), job, job)


async def test_import_hooks_act_on_a_spreadsheet_import(monkeypatch: pytest.MonkeyPatch) -> None:
    """The control: the same call on an `import` job reaches the repositories."""
    from types import SimpleNamespace

    from app.services.imports import hooks

    seen: list[str] = []

    class Rows:
        def __init__(self, *_a: Any) -> None:
            pass

        async def totals(self, *_a: Any) -> dict[str, int]:
            seen.append("totals")
            return {}

    class Imports:
        def __init__(self, *_a: Any) -> None:
            pass

        async def finish(self, *_a: Any, **_k: Any) -> None:
            seen.append("finish")

    monkeypatch.setattr(hooks, "ImportRowRepository", Rows)
    monkeypatch.setattr(hooks, "ImportRepository", Imports)
    job: Any = SimpleNamespace(
        id=uuid.uuid4(),
        tenant_id=uuid.uuid4(),
        entity_type="import",
        entity_id=uuid.uuid4(),
        status="succeeded",
        error_report_json=None,
    )
    await hooks.import_terminal_hook(object(), job, Outcome("succeeded"))
    assert seen == ["totals", "finish"]


# ---- v2-6 W3CA-25: the competitor refresh payload ----


def _refresh(**extra: Any) -> dict[str, Any]:
    return {
        "op": "competitor_refresh",
        "listing_id": str(uuid.uuid4()),
        "marketplace_account_id": str(uuid.uuid4()),
        **extra,
    }


def test_refresh_payload_round_trips_with_its_op() -> None:
    from app.workers.payloads import CompetitorRefreshPayload, dump

    raw = _refresh()
    payload = CompetitorRefreshPayload.model_validate(raw)
    assert dump(payload) == {"v": 1, **raw, "product_id": None}


def test_a_products_refresh_payload_names_no_listing() -> None:
    from app.workers.payloads import CompetitorRefreshPayload

    raw = {k: v for k, v in _refresh(product_id=str(uuid.uuid4())).items() if k != "listing_id"}
    payload = CompetitorRefreshPayload.model_validate(raw)
    assert payload.listing_id is None and str(payload.product_id) == raw["product_id"]


@pytest.mark.parametrize(
    "raw",
    [
        _refresh(price="499"),
        _refresh(seller_id="A3X"),
        {k: v for k, v in _refresh().items() if k != "op"},
        {k: v for k, v in _refresh().items() if k != "listing_id"},
        {k: v for k, v in _refresh().items() if k != "marketplace_account_id"},
        _refresh(op="catalog_import"),
        _refresh(listing_id="not-a-uuid"),
    ],
)
def test_refresh_payload_refuses_extra_missing_or_wrong_keys(raw: dict[str, Any]) -> None:
    from app.workers.payloads import CompetitorRefreshPayload
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        CompetitorRefreshPayload.model_validate(raw)


async def test_refresh_body_fails_a_payload_with_an_extra_key() -> None:
    from app.workers import market_data
    from app.workers.errors import JobFailed
    from mkos_schemas.codes import ErrorCode

    with pytest.raises(JobFailed) as caught:
        await market_data.run_competitor_refresh(ctx(_refresh(price="499")))
    assert caught.value.report.error_code is ErrorCode.INTERNAL_ERROR


@pytest.mark.parametrize("value", ["off", "false", ""])
async def test_refresh_body_stops_with_the_switch_off(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    from app.core.config import get_settings
    from app.workers import market_data

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")
    monkeypatch.setenv("COMPETITORS_ENABLED", value or "off")
    get_settings.cache_clear()
    try:
        out = await market_data.run_competitor_refresh(ctx(_refresh()))
    finally:
        get_settings.cache_clear()
    assert out.status == "succeeded"
    assert out.result == {"op": "competitor_refresh", "stopped": "switch_off"}


async def test_refresh_body_stops_when_listing_health_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Competitors are ANDed with Listing Health (the v2-6 family rule)."""
    from app.core.config import get_settings
    from app.workers import market_data

    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "off")
    monkeypatch.setenv("COMPETITORS_ENABLED", "on")
    get_settings.cache_clear()
    try:
        out = await market_data.run_competitor_refresh(ctx(_refresh()))
    finally:
        get_settings.cache_clear()
    assert out.result == {"op": "competitor_refresh", "stopped": "switch_off"}
