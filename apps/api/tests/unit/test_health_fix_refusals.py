"""The fix request's three typed refusals (tech-lead doc v1.1 2.13: a refused fix never changes a
listing's status or approval).

- No `propose_fix` in the installed pipeline (`fix_seam.propose_fix_available`, the fix job's
  own lookup, once per process and off the event loop): `accept_fix` skips admission and, in the
  idempotency transaction, reads only the tenant-scoped scan (404 first), then refuses
  (`FixesUnavailableError`) before the admission refusal, the tenant generate lock and any
  listing read, lock or write; the route answers 409 `NOT_IMPLEMENTED` "Fixes are not available
  yet." (a routine answer, so a 4xx, never a 5xx or an unhandled error).
- Nothing Kuinn can rewrite or ask about: `NothingToFixError`, 422 `VALIDATION_FAILED` at
  `issue_keys` with "Nothing in this report can be fixed." as the message.
- A brought-in listing with an edit that is not published: `EditNotPublishedError`, 409
  `INVALID_STATUS_TRANSITION` that says to publish the edit first. It is always scanned live, so
  "scan again" would never help. Any other listing keeps `STALE_VERSION`.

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
from app.core.errors import ConflictError, InputError, NotFoundError
from app.services import health_fix_requests as fixes
from app.services import health_fix_rollback as rollback
from app.workers import fix_seam
from fastapi import FastAPI
from fastapi.testclient import TestClient
from mkos_schemas.codes import ErrorCode
from tests.api_requests import valid_request

FIX_OP = OPS["listing_health_scans_fix"]


@pytest.fixture(autouse=True)
def _fresh_lookup() -> Iterator[None]:
    """The lookup is cached per process: every test here starts and ends with it unset, so a
    patched pipeline never leaks a cached answer into another test."""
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
def test_a_pipeline_that_does_not_import_is_unavailable_and_logged(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    def broken(_name: str) -> Any:
        raise error("no pipeline at /secret/path")

    logged: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(importlib, "import_module", broken)
    monkeypatch.setattr(
        fix_seam.log, "error", lambda event, **kw: logged.append((event, kw)), raising=False
    )
    assert fix_seam.propose_fix_available() is False
    # the class only: never the message (it may carry a path or a setting's value)
    assert logged == [("health_fix.pipeline_import_failed", {"error_class": error.__name__})]


def test_the_lookup_runs_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def counted(name: str) -> Any:
        calls.append(name)
        return types.SimpleNamespace()  # a pipeline with no propose_fix

    monkeypatch.setattr(importlib, "import_module", counted)
    assert fix_seam.propose_fix_available() is False
    assert fix_seam.propose_fix_available() is False
    assert calls == ["mkos_pipeline"]


async def test_the_job_reads_the_same_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(mkos_pipeline, "propose_fix", raising=False)
    assert await fix_seam.call_propose_fix(object(), object()) is None  # type: ignore[arg-type]


# ---- the request: refused before anything is read or written ----


class _ScanOnly:
    """A unit of work that serves the scan read and fails the test on any other use: the
    refusal never takes the generate lock (`job_runs`) and never reads, locks, writes or moves
    the listing."""

    def __init__(self, scan: Any) -> None:
        self.used: list[str] = []

        async def get(_scan_id: uuid.UUID) -> Any:
            return scan

        self.health_scans = types.SimpleNamespace(get=get)

    def __getattr__(self, name: str) -> Any:
        self.used.append(name)
        raise AssertionError(f"the refused request used uow.{name}")


def _scan() -> Any:
    """A succeeded draft scan (any status would do: the refusal reads only its existence)."""
    return types.SimpleNamespace(
        id=uuid.uuid4(),
        status="succeeded",
        report={},
        listing_id=uuid.uuid4(),
        listing_version_id=uuid.uuid4(),
        snapshot_id=None,
    )


def _principal() -> Any:
    return types.SimpleNamespace(user_id=uuid.uuid4(), tenant_id=uuid.uuid4())


async def test_request_fix_refuses_right_after_the_scan_read() -> None:
    """A direct caller that states `available=False`: only the scan is read."""
    uow = _ScanOnly(_scan())
    with pytest.raises(fixes.FixesUnavailableError) as caught:
        await fixes.request_fix(uow, _principal(), "k", uuid.uuid4(), None, available=False)  # type: ignore[arg-type]
    assert uow.used == []
    assert caught.value.code is ErrorCode.NOT_IMPLEMENTED
    assert caught.value.message == "Fixes are not available yet."


async def test_request_fix_answers_404_first() -> None:
    """Tenant scoping first: a scan the caller cannot see reads as missing, propose_fix or not."""
    uow = _ScanOnly(None)
    with pytest.raises(NotFoundError):
        await fixes.request_fix(uow, _principal(), "k", uuid.uuid4(), None, available=False)  # type: ignore[arg-type]
    assert uow.used == []


def _accept_world(monkeypatch: pytest.MonkeyPatch, scan: Any) -> dict[str, Any]:
    """`accept_fix` with no `propose_fix`: admission, the admission refusal and `request_fix`
    fail the test if reached; the idempotency wrapper hands the handler a scan-only unit of
    work and records that its transaction did not complete."""
    import app.services.budget as budget
    import app.services.idempotency as idempotency

    seen: dict[str, Any] = {"completed": False}

    async def no_admit(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("admission ran for a refused fix")

    def no_refuse(*_a: Any, **_k: Any) -> None:
        raise AssertionError("the admission refusal ran before the availability refusal")

    async def no_request(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("request_fix ran for a refused fix")

    async def wrapper(
        _principal: Any, _key: str, _method: str, _path: str, _payload: bytes, handler: Any
    ) -> Any:
        seen["uow"] = uow
        result = await handler(object())
        seen["completed"] = True  # the key row is kept only when the handler returns
        return result

    uow = _ScanOnly(scan)
    monkeypatch.delattr(mkos_pipeline, "propose_fix", raising=False)
    monkeypatch.setattr(budget, "admit", no_admit)
    monkeypatch.setattr(budget, "refuse", no_refuse)
    monkeypatch.setattr(idempotency, "idempotent", wrapper)
    monkeypatch.setattr(fixes, "repositories_on", lambda *_a: uow)
    monkeypatch.setattr(fixes, "request_fix", no_request)
    return seen


async def test_accept_fix_refuses_before_admission_and_the_generate_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _accept_world(monkeypatch, _scan())
    with pytest.raises(fixes.FixesUnavailableError):
        await fixes.accept_fix(_principal(), "k", "/p", uuid.uuid4(), None)
    assert seen["uow"].used == []  # no generate lock, no listing read or write
    assert seen["completed"] is False  # the transaction rolls back: no idempotency key kept


async def test_accept_fix_answers_404_first_with_no_propose_fix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _accept_world(monkeypatch, None)
    with pytest.raises(NotFoundError):
        await fixes.accept_fix(_principal(), "k", "/p", uuid.uuid4(), None)
    assert seen["uow"].used == []
    assert seen["completed"] is False


def test_nothing_to_fix_is_a_typed_validation_error() -> None:
    error = fixes.NothingToFixError()
    assert isinstance(error, InputError)
    assert error.code is ErrorCode.VALIDATION_FAILED
    assert error.field == "issue_keys"
    assert error.detail == error.message == "Nothing in this report can be fixed."


def _base_uow(*, adopted: bool, digest: bytes = b"same") -> Any:
    """The current version is an edit (no fix wrote it); the live read is unchanged by default."""

    async def none(_version_id: uuid.UUID) -> None:
        return None

    async def rooted(_listing_id: uuid.UUID) -> bool:
        return adopted

    async def latest(_listing_id: uuid.UUID) -> Any:
        return types.SimpleNamespace(content_digest=digest)

    return types.SimpleNamespace(
        optimization_versions=types.SimpleNamespace(by_after_version=none),
        listings=types.SimpleNamespace(import_rooted=rooted),
        listing_snapshots=types.SimpleNamespace(latest_for_listing=latest),
    )


LIVE_READ: Any = types.SimpleNamespace(content_digest=b"same")


def _edited() -> Any:
    return types.SimpleNamespace(
        id=uuid.uuid4(), current_version_id=uuid.uuid4(), published_version_id=uuid.uuid4()
    )


@pytest.mark.parametrize("digest", [b"same", b"changed"])
async def test_an_edited_brought_in_listing_is_told_to_publish_first(digest: bytes) -> None:
    uow = _base_uow(adopted=True, digest=digest)
    with pytest.raises(fixes.EditNotPublishedError) as caught:
        await fixes._base(uow, _edited(), object(), LIVE_READ)
    assert "is not published yet. Publish it" in caught.value.message
    # a bulk request answers the item's code with the same sentence and goes on
    scan_id = uuid.uuid4()
    assert fixes._refused(scan_id, caught.value) == {
        "scan_id": scan_id,
        "error_code": ErrorCode.INVALID_STATUS_TRANSITION,
        "message": fixes.EDIT_NOT_PUBLISHED,
    }


async def test_any_other_edited_listing_is_told_to_scan_again() -> None:
    with pytest.raises(ConflictError) as caught:
        await fixes._base(_base_uow(adopted=False), _edited(), object(), LIVE_READ)
    assert caught.value.code is ErrorCode.STALE_VERSION
    assert fixes._refused(uuid.uuid4(), caught.value)["message"] is None  # the code says it all


async def test_a_brought_in_listing_with_no_edit_is_fixed_from_the_live_version() -> None:
    listing = _edited()
    listing.current_version_id = listing.published_version_id
    uow = _base_uow(adopted=True)
    assert await fixes._base(uow, listing, object(), LIVE_READ) == listing.published_version_id
    changed = _base_uow(adopted=True, digest=b"changed")
    with pytest.raises(ConflictError) as caught:  # a new read: here a new scan does help
        await fixes._base(changed, listing, object(), LIVE_READ)
    assert caught.value.code is ErrorCode.STALE_VERSION


def test_the_fix_op_declares_409_not_implemented() -> None:
    """The refusal is a declared 409 `NOT_IMPLEMENTED`; 501 stays the switch-off answer."""
    assert ErrorCode.NOT_IMPLEMENTED in FIX_OP.error_codes[409]
    assert FIX_OP.error_codes[501] == (ErrorCode.NOT_IMPLEMENTED,)
    assert ErrorCode.VALIDATION_FAILED in FIX_OP.error_codes[422]


# ---- the route: declared answers only ----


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


def test_an_unpublished_edit_is_409_with_its_message(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fixes, "accept_fix", _raising(fixes.EditNotPublishedError()))
    response = valid_request(FIX_OP).send(client)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["type"] == "INVALID_STATUS_TRANSITION"
    assert error["message"] == fixes.EDIT_NOT_PUBLISHED
    # the code has other causes: the details tell this one apart
    [detail] = error["details"]
    assert detail == {"loc": ["listing", "unpublished_edit"], "msg": fixes.EDIT_NOT_PUBLISHED}


def test_a_rollback_over_an_unpublished_edit_answers_the_same_409(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rollback, "accept_rollback", _raising(fixes.EditNotPublishedError()))
    response = valid_request(OPS["listing_health_fixes_rollback"]).send(client)
    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert (error["type"], error["message"]) == (
        "INVALID_STATUS_TRANSITION",
        fixes.EDIT_NOT_PUBLISHED,
    )
    [detail] = error["details"]
    assert detail == {"loc": ["listing", "unpublished_edit"], "msg": fixes.EDIT_NOT_PUBLISHED}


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
