"""The fix request's two typed refusals (tech-lead doc v1.1 2.13: a refused fix never changes a
listing's status or approval).

- No `propose_fix` in the installed pipeline: `request_fix` refuses right after the tenant-scoped
  scan read, before the listing is read, locked or written (`FixesUnavailableError`), with the fix job's own lookup (`fix_seam.propose_fix_available`); the
  route answers 409 `NOT_IMPLEMENTED` "Fixes are not available yet.", never a 5xx.
- Nothing Kuinn can rewrite or ask about: `NothingToFixError`, 422 `VALIDATION_FAILED` at
  `issue_keys` with "Nothing in this report can be fixed." as the message.

Proved over HTTP and the database in `tests/integration/test_health_fix_api.py`.
"""

from __future__ import annotations

import importlib
import types
import uuid
from collections.abc import Iterator
from typing import Any

import mkos_pipeline
import pytest
from app.api.v1.routers import listing_health as router
from app.api.v1.surface import OPS
from app.core.errors import InputError, NotFoundError
from app.services import health_fix_requests as fixes
from app.workers import fix_seam
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import valid_request

FIX_OP = OPS["listing_health_scans_fix"]


# ---- the lookup: the fix job's own ----


@pytest.mark.stub_only  # the real pipeline has no propose_fix yet
def test_the_stub_pipeline_has_propose_fix() -> None:
    assert fix_seam.propose_fix_available() is True


def test_a_pipeline_without_propose_fix_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(mkos_pipeline, "propose_fix", raising=False)
    assert fix_seam.propose_fix_available() is False


def test_a_propose_fix_that_is_not_callable_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(mkos_pipeline, "propose_fix", "not a function")
    assert fix_seam.propose_fix_available() is False


@pytest.mark.parametrize("error", [ImportError, RuntimeError])
def test_a_pipeline_that_does_not_import_is_unavailable(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    def broken(_name: str) -> Any:
        raise error("no pipeline")

    monkeypatch.setattr(importlib, "import_module", broken)
    assert fix_seam.propose_fix_available() is False


async def test_the_job_reads_the_same_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(mkos_pipeline, "propose_fix", raising=False)
    assert await fix_seam.call_propose_fix(object(), object()) is None  # type: ignore[arg-type]


# ---- the request: refused before anything is read or written ----


class _ScanOnly:
    """A unit of work that serves the scan read and fails the test on any other use: the
    refusal never reads, locks, writes or moves the listing."""

    def __init__(self, scan: Any) -> None:
        self.used: list[str] = []

        async def get(_scan_id: uuid.UUID) -> Any:
            return scan

        self.health_scans = types.SimpleNamespace(get=get)

    def __getattr__(self, name: str) -> Any:
        self.used.append(name)
        raise AssertionError(f"the refused request used uow.{name}")


def _scan(status: str) -> Any:
    """A succeeded draft scan of a listing in `status` (the status is never read)."""
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        status="succeeded",
        report={},
        listing_id=uuid.uuid4(),
        listing_version_id=uuid.uuid4(),
        snapshot_id=None,
        listing_status=status,
    )


def _principal() -> Any:
    return types.SimpleNamespace(user_id=uuid.uuid4(), tenant_id=uuid.uuid4())


@pytest.mark.parametrize("status", ["blocked", "failed", "published", "approved", "validated"])
async def test_no_propose_fix_refuses_before_the_listing_is_read(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """Whatever the listing's status, only the scan is read: the listing (and its approval) is
    never loaded, locked, written or moved."""
    monkeypatch.delattr(mkos_pipeline, "propose_fix", raising=False)
    uow = _ScanOnly(_scan(status))
    with pytest.raises(fixes.FixesUnavailableError) as caught:
        await fixes.request_fix(uow, _principal(), f"k-{status}", uuid.uuid4(), None)  # type: ignore[arg-type]
    assert uow.used == []
    assert caught.value.code is ErrorCode.NOT_IMPLEMENTED
    assert caught.value.message == "Fixes are not available yet."


async def test_an_unknown_or_foreign_scan_is_404_on_any_pipeline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Tenant scoping first: a scan the caller cannot see reads as missing, propose_fix or not."""
    monkeypatch.delattr(mkos_pipeline, "propose_fix", raising=False)
    uow = _ScanOnly(None)
    with pytest.raises(NotFoundError):
        await fixes.request_fix(uow, _principal(), "k", uuid.uuid4(), None)  # type: ignore[arg-type]
    assert uow.used == []


def test_nothing_to_fix_is_a_typed_validation_error() -> None:
    error = fixes.NothingToFixError()
    assert isinstance(error, InputError)
    assert error.code is ErrorCode.VALIDATION_FAILED
    assert error.field == "issue_keys"
    assert error.detail == error.message == "Nothing in this report can be fixed."


def test_the_fix_op_declares_its_409_not_implemented() -> None:
    assert ErrorCode.NOT_IMPLEMENTED in FIX_OP.error_codes[409]
    assert ErrorCode.VALIDATION_FAILED in FIX_OP.error_codes[422]


# ---- the route: 4xx, never a 5xx ----


@pytest.fixture
def client(v1_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr(router, "v2_feature_on", lambda *_a: True)
    with TestClient(v1_app, raise_server_exceptions=False) as c:
        yield c


def _raising(error: Exception) -> Any:
    async def accept(*_a: Any, **_k: Any) -> Any:
        raise error

    return accept


def test_unavailable_is_409_not_implemented(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fixes, "accept_fix", _raising(fixes.FixesUnavailableError()))
    response = valid_request(FIX_OP).send(client)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["type"] == "NOT_IMPLEMENTED"
    assert error["message"] == "Fixes are not available yet."


def test_nothing_to_fix_is_422_with_its_message(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fixes, "accept_fix", _raising(fixes.NothingToFixError()))
    response = valid_request(FIX_OP).send(client)
    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["type"] == "VALIDATION_FAILED"
    assert error["message"] == "Nothing in this report can be fixed."
    [detail] = error["details"]
    assert detail == {"loc": ["body", "issue_keys"], "msg": "Nothing in this report can be fixed."}
