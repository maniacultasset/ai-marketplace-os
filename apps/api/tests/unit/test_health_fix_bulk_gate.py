"""Bulk "fix selected" is off whenever the single fix is off (v2-5 W2-C, T17).

The single fix is off in two ways, and bulk takes both:

- Listing Health closed for the caller's tenant: both routes call the router's one `_gate`
  (501 `NOT_IMPLEMENTED`; pinned for every closed value in `test_v2_flag_off_501.py`);
- the installed pipeline has no usable `propose_fix` (missing, not callable, or the pipeline does
  not import; `fix_seam.propose_fix_available`): `accept_fixes` refuses the whole request with
  `FixesUnavailableError` (409 `NOT_IMPLEMENTED` "Fixes are not available yet.") after the replay
  peek and before the admission, the generate lock or any scan read, so nothing is written.

The guard must fail: drop the availability check in `accept_fixes` and the admission spy here
sees a call; drop the router's `_gate` call and the derived-gate pin goes red.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import uuid
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import mkos_pipeline
import pytest
from app.api.v1.routers import listing_health as router
from app.api.v1.surface import OPS
from app.services import health_fix_requests as fixes
from app.workers import fix_seam
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import valid_request

BULK_OP = OPS["listing_health_fixes_create"]
PRINCIPAL: Any = SimpleNamespace(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())


@pytest.fixture(autouse=True)
def _fresh_lookup() -> Iterator[None]:
    fix_seam.propose_fix_available.cache_clear()
    yield
    fix_seam.propose_fix_available.cache_clear()


@pytest.fixture(autouse=True)
def _fixes_switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """`LISTING_HEALTH_FIXES_ENABLED` on, so each refusal here is the engine lookup's (the
    switch's own refusal is pinned in `test_health_fix_switch_gate.py`)."""
    from app.core.config import get_settings

    on = get_settings().model_copy(update={"listing_health_fixes_enabled": "on"})
    monkeypatch.setattr(fixes, "get_settings", lambda: on)


def _missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(mkos_pipeline, "propose_fix", raising=False)


def _not_callable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mkos_pipeline, "propose_fix", "not a function")


def _broken_import(monkeypatch: pytest.MonkeyPatch) -> None:
    real = importlib.import_module

    def broken(name: str, *a: Any, **k: Any) -> Any:
        if name == fix_seam.PIPELINE_MODULE:
            raise ImportError("broken pipeline")
        return real(name, *a, **k)

    monkeypatch.setattr(importlib, "import_module", broken)


OFF_WAYS: dict[str, Callable[[pytest.MonkeyPatch], None]] = {
    "propose_fix_missing": _missing,
    "propose_fix_not_callable": _not_callable,
    "pipeline_does_not_import": _broken_import,
}


@pytest.mark.parametrize("way", sorted(OFF_WAYS))
async def test_bulk_is_refused_whenever_the_single_fix_is(
    way: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.services.budget as budget
    import app.services.idempotency as idempotency

    OFF_WAYS[way](monkeypatch)
    assert fix_seam.propose_fix_available() is False  # the single fix is off this way too
    fix_seam.propose_fix_available.cache_clear()
    used: list[str] = []

    async def no_peek(*_a: Any, **_k: Any) -> None:
        used.append("peek")
        return None

    async def no_admit(*_a: Any, **_k: Any) -> Any:
        used.append("admit")
        raise AssertionError("admission ran for a refused bulk fix")

    async def no_idempotent(*_a: Any, **_k: Any) -> Any:
        used.append("idempotent")
        raise AssertionError("the bulk transaction opened for a refused bulk fix")

    monkeypatch.setattr(fixes, "_peek", no_peek)
    monkeypatch.setattr(budget, "admit", no_admit)
    monkeypatch.setattr(idempotency, "idempotent", no_idempotent)
    with pytest.raises(fixes.FixesUnavailableError):
        await fixes.accept_fixes(PRINCIPAL, "k", "/p", [fixes.FixItemIn(uuid.uuid4())])
    assert used == ["peek"]  # a stored replay is still answered; nothing else ran


async def test_a_stored_replay_is_answered_before_the_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _missing(monkeypatch)
    stored: dict[str, Any] = {"data": []}

    async def replay(*_a: Any, **_k: Any) -> dict[str, Any]:
        return stored

    monkeypatch.setattr(fixes, "_peek", replay)
    assert await fixes.accept_fixes(PRINCIPAL, "k", "/p", [fixes.FixItemIn(uuid.uuid4())]) is (
        stored
    )


async def test_request_fixes_unavailable_reads_nothing() -> None:
    class _NoUse:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"the refused bulk fix used uow.{name}")

    with pytest.raises(fixes.FixesUnavailableError):
        await fixes.request_fixes(
            _NoUse(),  # type: ignore[arg-type]
            PRINCIPAL,
            "k",
            [fixes.FixItemIn(uuid.uuid4())],
            available=False,
        )


def test_the_bulk_op_declares_the_single_fix_refusals() -> None:
    assert ErrorCode.NOT_IMPLEMENTED in BULK_OP.error_codes[409]
    assert BULK_OP.error_codes[501] == (ErrorCode.NOT_IMPLEMENTED,)
    assert ErrorCode.BATCH_TOO_LARGE in BULK_OP.error_codes[422]


def _gate_calls(fn: Any) -> list[str]:
    tree = ast.parse(inspect.getsource(fn).lstrip())
    return [
        str(node.args[1].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "_gate"
        and len(node.args) == 2
        and isinstance(node.args[1], ast.Constant)
    ]


def test_bulk_and_single_fix_share_the_router_gate() -> None:
    """One switch helper for both: bulk can never be opened by a switch the single fix lacks."""
    assert _gate_calls(router.listing_health_scans_fix) == ["listing_health_scans_fix"]
    assert _gate_calls(router.listing_health_fixes_create) == ["listing_health_fixes_create"]
    assert _gate_calls(router.listing_health_fixes_rollback) == ["listing_health_fixes_rollback"]


@pytest.fixture
def client(v1_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(router, "v2_feature_on", lambda *_a: True)
    with TestClient(v1_app, raise_server_exceptions=False) as c:
        yield c


def test_unavailable_bulk_is_409_not_implemented(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(*_a: Any, **_k: Any) -> Any:
        raise fixes.FixesUnavailableError()

    monkeypatch.setattr(fixes, "accept_fixes", refused)
    response = valid_request(BULK_OP).send(client)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["type"] == "NOT_IMPLEMENTED"
    assert error["message"] == "Fixes are not available yet."


def test_closed_health_switch_is_501_for_bulk(
    v1_app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(router, "v2_feature_on", lambda *_a: False)

    async def never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("bulk ran with Listing Health closed")

    monkeypatch.setattr(fixes, "accept_fixes", never)
    with TestClient(v1_app, raise_server_exceptions=False) as c:
        response = valid_request(BULK_OP).send(c)
    assert response.status_code == 501, response.text
