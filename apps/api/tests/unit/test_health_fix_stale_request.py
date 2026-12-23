"""A fix request on a scan that no longer holds is refused before anything is written
(`health_fix_requests.stale_scans`): the seller reads "scan again", never a fix that stops later.
Over HTTP and the database: `tests/integration/test_health_fix_base_inputs_db.py`."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.errors import ConflictError
from app.services import health_fix_requests as fixes
from app.services.listing_health import base_scan
from app.services.listing_health import report_fields as rf
from app.services.listing_health.base_scan import StaleScanError
from app.services.rules_loader import RuleLoadError
from app.workers import health_seam
from mkos_schemas.codes import ErrorCode
from mkos_schemas.health import HealthReport

TENANT = uuid.uuid4()
OK, STALE, NO_RULES, FAILED, MISSING = (uuid.uuid4() for _ in range(5))


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    seen: list[uuid.UUID] = []

    async def get(scan_id: uuid.UUID) -> Any:
        if scan_id == MISSING:
            return None
        return SimpleNamespace(id=scan_id, status="failed" if scan_id == FAILED else "succeeded")

    @asynccontextmanager
    async def uow(_tenant: uuid.UUID) -> AsyncIterator[Any]:
        yield SimpleNamespace(health_scans=SimpleNamespace(get=get))

    async def truth(_uow: Any, scan: Any, engine: str | None, **_k: Any) -> None:
        assert engine == "health-1"
        seen.append(scan.id)
        if scan.id == STALE:
            raise StaleScanError("input_digest")
        if scan.id == NO_RULES:
            raise RuleLoadError("no rules")

    monkeypatch.setattr(fixes, "tenant_uow", uow)
    monkeypatch.setattr(base_scan, "base_truth", truth)
    monkeypatch.setattr(health_seam, "engine_version", lambda: "health-1")
    return seen


async def test_only_a_scan_that_no_longer_holds_is_named(asked: list[uuid.UUID]) -> None:
    ids = [OK, STALE, NO_RULES, FAILED, MISSING, STALE]
    assert await fixes.stale_scans(TENANT, ids) == {STALE}
    assert asked == [OK, STALE, NO_RULES]  # each once; a failed or missing scan is not built


async def test_an_unknown_engine_leaves_it_to_the_job(
    asked: list[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health_seam, "engine_version", lambda: None)
    assert await fixes.stale_scans(TENANT, [STALE]) == frozenset()
    assert asked == []


async def test_a_long_request_stops_checking_after_its_time(
    asked: list[uuid.UUID], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fixes, "STALE_CHECK_S", 0.0)
    assert await fixes.stale_scans(TENANT, [STALE, OK]) == {STALE}
    assert asked == [STALE]  # the first is always checked


@pytest.mark.parametrize("targets", [("content.title",), ()])
async def test_a_stale_scan_refuses_a_fix_before_any_write(
    targets: tuple[str, ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a fix is refused: questions alone need no judged base, so they are still asked."""
    listing = SimpleNamespace(
        id=uuid.uuid4(),
        product_id=uuid.uuid4(),
        marketplace_account_id=uuid.uuid4(),
        locked_paths=(),
        status="validated",
    )
    scan = SimpleNamespace(id=STALE, status="succeeded", report={})
    written: list[str] = []

    async def answer(value: Any) -> Any:
        return value

    async def deliver(*_a: Any) -> list[Any]:
        written.append("asks")
        return []

    uow = SimpleNamespace(
        health_scans=SimpleNamespace(get=lambda _i: answer(scan)),
        listings=SimpleNamespace(get_for_update=lambda _i: answer(listing)),
        optimization_versions=SimpleNamespace(open_for_listing=lambda *_a, **_k: answer(None)),
        listing_versions=SimpleNamespace(get=lambda *_a: answer(SimpleNamespace(content_json={}))),
        product_facts=SimpleNamespace(critical_keys=lambda: answer(())),
    )
    plan = SimpleNamespace(targets=targets, asks=("ask",), skipped=(), issue_keys=("t:1",))
    monkeypatch.setattr(fixes, "_listing_of", lambda *_a: answer((listing.id, None)))
    monkeypatch.setattr(fixes, "_gate", lambda _l: None)
    monkeypatch.setattr(fixes, "reconcile", lambda *_a: answer(None))
    monkeypatch.setattr(fixes, "_base", lambda *_a: answer(uuid.uuid4()))
    monkeypatch.setattr(fixes, "_claims", lambda *_a: answer(lambda _p: None))
    monkeypatch.setattr(fixes, "plan_fix", lambda *_a, **_k: plan)
    monkeypatch.setattr(fixes, "deliver_asks", deliver)
    monkeypatch.setattr(HealthReport, "model_validate", lambda _r: SimpleNamespace())
    monkeypatch.setattr(rf, "issues", lambda _r: [])
    principal: Any = SimpleNamespace(tenant_id=TENANT, user_id=uuid.uuid4())
    call = fixes.request_fix(
        uow,  # type: ignore[arg-type]
        principal,
        "k",
        STALE,
        None,
        available=True,
        stale={STALE},
    )
    if not targets:
        assert (await call)[0]["fix"] is None
        assert written == ["asks"]
        return
    with pytest.raises(ConflictError) as refused:
        await call
    assert refused.value.code is ErrorCode.STALE_VERSION
    assert written == []
