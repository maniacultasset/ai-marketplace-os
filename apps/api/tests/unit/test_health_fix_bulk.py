"""v2-5 W2-C T17 + T6 (AC14; CD8): `request_fixes` and the bulk API models, without a database.
`request_fix` and the scan reads are faked; each item's savepoint is recorded."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from app.api.v1.schemas.listing_health import HealthFixBatchIn, HealthFixBatchOut
from app.core.errors import ConflictError, InputError, NotFoundError
from app.services import health_fix_requests as hfr
from app.services.generation import ItemAccepted
from mkos_schemas.codes import ErrorCode
from pydantic import ValidationError

PRINCIPAL: Any = SimpleNamespace(tenant_id=uuid.uuid4(), user_id=uuid.uuid4())


async def _bulk(*args: Any) -> tuple[dict[str, Any], list[ItemAccepted]]:
    """`request_fixes` with `propose_fix` installed (the single fix is on)."""
    return await hfr.request_fixes(*args, available=True)


class _Savepoint:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def __aenter__(self) -> None:
        self.log.append("begin")

    async def __aexit__(self, exc_type: Any, *_: Any) -> bool:
        self.log.append("rollback" if exc_type else "release")
        return False


class _Uow:
    def __init__(self, scans: dict[uuid.UUID, uuid.UUID]) -> None:
        self.savepoints: list[str] = []
        self.scans = scans  # scan id -> listing id (absent: not this tenant's)
        self.session = SimpleNamespace(begin_nested=lambda: _Savepoint(self.savepoints))
        self.health_scans = self

    async def get(self, scan_id: uuid.UUID) -> Any:
        listing = self.scans.get(scan_id)
        return None if listing is None else SimpleNamespace(id=scan_id, listing=listing)


def _install(monkeypatch: pytest.MonkeyPatch, refuse: dict[uuid.UUID, Exception]) -> list[Any]:
    calls: list[Any] = []

    async def listing_of(_uow: Any, scan: Any) -> tuple[uuid.UUID, None]:
        return scan.listing, None

    async def request_fix(
        uow: Any,
        principal: Any,
        key: str,
        scan_id: uuid.UUID,
        keys: Any,
        *,
        available: bool,
        stale: Any,
    ) -> tuple[dict[str, Any], ItemAccepted | None]:
        assert available is True
        calls.append((scan_id, keys))
        if scan_id in refuse:
            raise refuse[scan_id]
        listing = uow.scans[scan_id]
        fix = {"id": f"fix-{scan_id}"}
        return {"fix": fix}, ItemAccepted(job_id=uuid.uuid4(), listing_id=listing)

    monkeypatch.setattr(hfr, "_listing_of", listing_of)
    monkeypatch.setattr(hfr, "request_fix", request_fix)
    return calls


async def test_two_fixes_and_a_foreign_scan_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b, foreign = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = _Uow({a: uuid.uuid4(), b: uuid.uuid4()})
    _install(monkeypatch, {})
    items = [hfr.FixItemIn(a), hfr.FixItemIn(foreign), hfr.FixItemIn(b, ("t03:x",))]
    body, accepted = await _bulk(uow, PRINCIPAL, "k", items)
    data = body["data"]
    assert [d["scan_id"] for d in data] == [a, foreign, b]
    assert data[1] == {
        "scan_id": foreign,
        "fix_id": None,
        "job_id": None,
        "error_code": "NOT_FOUND",
        "message": None,
    }
    assert data[0]["fix_id"] == f"fix-{a}" and data[2]["fix_id"] == f"fix-{b}"
    assert len(accepted) == 2


async def test_items_run_in_listing_order_each_in_its_savepoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    low, high = uuid.UUID(int=1), uuid.UUID(int=2)
    a, b = uuid.uuid4(), uuid.uuid4()
    uow = _Uow({a: high, b: low})
    calls = _install(monkeypatch, {})
    await _bulk(uow, PRINCIPAL, "k", [hfr.FixItemIn(a), hfr.FixItemIn(b)])
    assert [c[0] for c in calls] == [b, a]
    # two resolve savepoints, then one per fix
    assert uow.savepoints == ["begin", "release"] * 4


async def test_one_refused_item_rolls_back_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    uow = _Uow({a: uuid.UUID(int=1), b: uuid.UUID(int=2), c: uuid.UUID(int=3)})
    _install(
        monkeypatch,
        {
            b: ConflictError(ErrorCode.STALE_VERSION, "scan_id"),
            c: InputError(ErrorCode.VALIDATION_FAILED, "issue_keys"),
        },
    )
    items = [hfr.FixItemIn(a), hfr.FixItemIn(b), hfr.FixItemIn(c)]
    body, accepted = await _bulk(uow, PRINCIPAL, "k", items)
    codes = [d["error_code"] for d in body["data"]]
    assert codes == [None, ErrorCode.STALE_VERSION, ErrorCode.VALIDATION_FAILED]
    assert len(accepted) == 1
    assert uow.savepoints[-6:] == ["begin", "release", "begin", "rollback", "begin", "rollback"]


async def test_a_second_item_on_one_listing_is_listing_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing = uuid.uuid4()
    a, b = uuid.uuid4(), uuid.uuid4()
    uow = _Uow({a: listing, b: listing})
    calls = _install(monkeypatch, {})
    body, accepted = await _bulk(uow, PRINCIPAL, "k", [hfr.FixItemIn(a), hfr.FixItemIn(b)])
    assert [d["error_code"] for d in body["data"]] == [None, ErrorCode.LISTING_BUSY]
    assert [c[0] for c in calls] == [a] and len(accepted) == 1


async def test_a_refused_first_item_does_not_take_the_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first scan of a listing is refused (nothing written), so a later scan of the same
    listing is tried, not answered `LISTING_BUSY`."""
    listing = uuid.uuid4()
    a, b = uuid.uuid4(), uuid.uuid4()
    uow = _Uow({a: listing, b: listing})
    calls = _install(monkeypatch, {a: ConflictError(ErrorCode.STALE_VERSION, "scan_id")})
    body, accepted = await _bulk(uow, PRINCIPAL, "k", [hfr.FixItemIn(a), hfr.FixItemIn(b)])
    assert [d["error_code"] for d in body["data"]] == [ErrorCode.STALE_VERSION, None]
    assert [c[0] for c in calls] == [a, b] and len(accepted) == 1


async def test_asks_only_item_takes_the_listing_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """An item that only opened questions moves no listing; a second item on it is still busy
    (the explicit per-request set, not the listing status)."""
    listing = uuid.uuid4()
    a, b = uuid.uuid4(), uuid.uuid4()
    uow = _Uow({a: listing, b: listing})

    async def asks_only(*_a: Any, **_k: Any) -> tuple[dict[str, Any], None]:
        return {"fix": None, "asks": [], "skipped": []}, None

    _install(monkeypatch, {})
    monkeypatch.setattr(hfr, "request_fix", asks_only)
    body, accepted = await _bulk(uow, PRINCIPAL, "k", [hfr.FixItemIn(a), hfr.FixItemIn(b)])
    assert body["data"][0] == {
        "scan_id": a,
        "fix_id": None,
        "job_id": None,
        "error_code": None,
        "message": None,
    }
    assert body["data"][1]["error_code"] is ErrorCode.LISTING_BUSY
    assert accepted == []


async def test_more_than_200_items_is_batch_too_large_before_any_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uow = _Uow({})
    calls = _install(monkeypatch, {})
    items = [hfr.FixItemIn(uuid.uuid4()) for _ in range(hfr.MAX_FIX_ITEMS + 1)]
    with pytest.raises(InputError) as exc:
        await _bulk(uow, PRINCIPAL, "k", items)
    assert exc.value.code is ErrorCode.BATCH_TOO_LARGE
    assert calls == [] and uow.savepoints == []


async def test_200_items_are_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    uow = _Uow({})
    _install(monkeypatch, {})
    items = [hfr.FixItemIn(uuid.uuid4()) for _ in range(hfr.MAX_FIX_ITEMS)]
    body, _ = await _bulk(uow, PRINCIPAL, "k", items)
    assert {d["error_code"] for d in body["data"]} == {ErrorCode.NOT_FOUND}


async def test_an_internal_error_is_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    a = uuid.uuid4()
    uow = _Uow({a: uuid.uuid4()})
    _install(monkeypatch, {a: RuntimeError("boom")})
    with pytest.raises(RuntimeError):
        await _bulk(uow, PRINCIPAL, "k", [hfr.FixItemIn(a)])


async def test_a_missing_scan_is_not_found_without_a_fix_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uow = _Uow({})
    calls = _install(monkeypatch, {})

    async def raising(_uow: Any, _scan: Any) -> Any:
        raise NotFoundError("scan_id")

    monkeypatch.setattr(hfr, "_listing_of", raising)
    body, _ = await _bulk(uow, PRINCIPAL, "k", [hfr.FixItemIn(uuid.uuid4())])
    assert body["data"][0]["error_code"] is ErrorCode.NOT_FOUND and calls == []


# ---- T6: the API models ----


def test_batch_in_refuses_empty_duplicate_and_extra() -> None:
    sid = str(uuid.uuid4())
    bad: dict[str, Any]
    for bad in (
        {"items": []},
        {"items": [{"scan_id": sid}, {"scan_id": sid}]},
        {"items": [{"scan_id": sid, "issue_keys": []}]},
        {"items": [{"scan_id": sid, "x": 1}]},
        {"items": [{"scan_id": sid}], "x": 1},
        {"items": [{"scan_id": sid, "issue_keys": ["k", "k"]}]},
    ):
        with pytest.raises(ValidationError):
            HealthFixBatchIn.model_validate(bad)


def test_batch_in_has_no_model_maximum() -> None:
    """The 200 cap is the service's (422 BATCH_TOO_LARGE), never the model's."""
    items = [{"scan_id": str(uuid.uuid4())} for _ in range(hfr.MAX_FIX_ITEMS + 1)]
    assert len(HealthFixBatchIn.model_validate({"items": items}).items) == 201


def test_batch_out_round_trips() -> None:
    sid, fid, jid = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    body = {
        "data": [
            {
                "scan_id": str(sid),
                "fix_id": str(fid),
                "job_id": str(jid),
                "error_code": None,
                "message": None,
            },
            {
                "scan_id": str(sid),
                "fix_id": None,
                "job_id": None,
                "error_code": "LISTING_BUSY",
                "message": None,
            },
        ]
    }
    out = HealthFixBatchOut.model_validate(body)
    assert out.model_dump(mode="json") == body
