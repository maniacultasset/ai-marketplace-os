"""v2-5 T10: every fix write and read names the tenant; the writes are guarded single UPDATEs."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.db.guard import TENANT_INFO_KEY
from app.db.integrity import CONSTRAINT_CODES
from app.repositories.listing_health import OptimizationVersionRepository
from mkos_schemas.codes import ErrorCode
from sqlalchemy.dialects import postgresql

TENANT = UUID("11111111-1111-1111-1111-111111111111")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]
AT = datetime(2026, 12, 7, tzinfo=UTC)


class _Result:
    def first(self) -> Any:
        return (uuid4(),)

    def scalar_one_or_none(self) -> None:
        return None

    def scalars(self) -> list[Any]:
        return []

    def all(self) -> list[Any]:
        return []


class _Session:
    def __init__(self) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: TENANT}
        self.executed: list[Any] = []

    async def execute(self, stmt: Any) -> _Result:
        self.executed.append(stmt)
        return _Result()


def _repo() -> tuple[OptimizationVersionRepository, _Session]:
    session = _Session()
    return OptimizationVersionRepository(session, TENANT), session  # type: ignore[arg-type]


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return str(compiled), dict(compiled.params)


async def test_move_is_one_guarded_tenant_update() -> None:
    repo, session = _repo()
    assert await repo.move(uuid4(), from_states=["proposed"], to="approved", at=AT)
    (stmt,) = session.executed
    text, params = _sql(stmt)
    assert text.startswith("UPDATE optimization_versions SET")
    assert "optimization_versions.tenant_id = " in text and TENANT in params.values()
    assert "optimization_versions.state IN" in text and "RETURNING optimization_versions.id" in text
    assert params["approved_at"] == AT and params["state"] == "approved"


async def test_move_to_rejected_stamps_nothing() -> None:
    repo, session = _repo()
    await repo.move(uuid4(), from_states=["proposed", "approved"], to="rejected", at=AT)
    text, _ = _sql(session.executed[0])
    assert "approved_at" not in text.split("WHERE")[0] and "verified_at" not in text


@pytest.mark.parametrize(
    "kwargs",
    [
        {"from_states": ["proposed"], "to": "draft"},
        {"from_states": [], "to": "approved"},
        {"from_states": ["nope"], "to": "approved"},
    ],
)
async def test_move_refuses_unknown_states(kwargs: dict[str, Any]) -> None:
    repo, _ = _repo()
    with pytest.raises(ValueError):
        await repo.move(uuid4(), at=AT, **kwargs)


async def test_set_after_only_on_an_undrafted_proposed_fix() -> None:
    repo, session = _repo()
    await repo.set_after(uuid4(), uuid4(), bytes(32), None)
    text, _ = _sql(session.executed[0])
    assert "optimization_versions.state = " in text
    assert "optimization_versions.after_version_id IS NULL" in text


async def test_digests_are_32_bytes() -> None:
    repo, _ = _repo()
    with pytest.raises(ValueError):
        await repo.set_after(uuid4(), uuid4(), b"short", None)
    with pytest.raises(ValueError):
        await repo.add_proposed(uuid4(), uuid4(), b"short", uuid4())


async def test_set_verify_scan_only_on_published() -> None:
    repo, session = _repo()
    await repo.set_verify_scan(uuid4(), uuid4())
    text, params = _sql(session.executed[0])
    assert "published" in params.values() and "tenant_id" in text


async def test_reads_name_the_tenant() -> None:
    repo, session = _repo()
    await repo.open_for_listing(uuid4(), for_update=True)
    await repo.by_after_version(uuid4())
    await repo.page(listing_id=uuid4(), state="approved", after=(AT, uuid4()), limit=2)
    for stmt in session.executed:
        text, params = _sql(stmt)
        assert "optimization_versions.tenant_id = " in text and TENANT in params.values()
    assert "FOR UPDATE" in _sql(session.executed[0])[0]
    assert "LIMIT" in _sql(session.executed[2])[0]


async def test_the_rollback_reads_name_the_tenant_and_ask_nothing_for_nothing() -> None:
    from app.repositories.fix_events import FixEventRepository

    repo, session = _repo()
    events = FixEventRepository(session, TENANT)  # type: ignore[arg-type]
    assert await repo.sent_ids([]) == set() and await repo.ids_by_after_version([]) == {}
    assert await events.rollbacks_for([]) == [] and session.executed == []
    await repo.sent_ids([uuid4()])
    await repo.ids_by_after_version([uuid4()])
    await events.rollbacks_for([uuid4()])
    for stmt in session.executed:
        text, params = _sql(stmt)
        assert ".tenant_id = " in text and TENANT in params.values()
    sent = [v for v in _sql(session.executed[0])[1].values() if isinstance(v, list)]
    assert ["published", "verified_live", "verify_failed"] in sent


def test_one_open_fix_maps_to_listing_busy() -> None:
    assert CONSTRAINT_CODES["uq_optimization_versions_open"] is ErrorCode.LISTING_BUSY
