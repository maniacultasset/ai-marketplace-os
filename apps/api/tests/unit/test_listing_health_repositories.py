"""V2 (0042; v2-0 CODE-PLAN T15): the thin listing-health repositories, without a database. The
scan write names the tenant and is the one INSERT ... ON CONFLICT (id) DO NOTHING; the
append-only tables' repositories refuse UPDATEs and issue none; the definitions reader is a
platform reader; the unit of work carries them all."""

from __future__ import annotations

import ast
import inspect
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from app.db.guard import TENANT_INFO_KEY, CrossTenantQueryError
from app.repositories import evaluation_defs, listing_health
from app.repositories.base import TenantScopedRepository
from app.repositories.listing_health import (
    HealthCheckResultRepository,
    HealthScanRepository,
    ListingSnapshotRepository,
)
from sqlalchemy.dialects import postgresql

TENANT = UUID("11111111-1111-1111-1111-111111111111")
DIALECT: Any = postgresql.dialect()  # type: ignore[no-untyped-call]


class _Session:
    """Records the statements a repository executes; `info` names the unit of work's tenant."""

    def __init__(self, tenant: UUID = TENANT) -> None:
        self.info: dict[str, Any] = {TENANT_INFO_KEY: tenant}
        self.executed: list[Any] = []

    async def execute(self, stmt: Any) -> None:
        self.executed.append(stmt)


def _scans(session: _Session) -> HealthScanRepository:
    return HealthScanRepository(session, TENANT)  # type: ignore[arg-type]


def _sql(stmt: Any) -> tuple[str, dict[str, Any]]:
    compiled = stmt.compile(dialect=DIALECT)
    return str(compiled), dict(compiled.params)


async def test_add_finished_is_one_tenant_insert_on_conflict_id() -> None:
    session = _Session()
    scan_id, version, listing, job = uuid4(), uuid4(), uuid4(), uuid4()
    got = await _scans(session).add_finished(
        scan_id,
        reason="manual",
        status="unavailable",
        listing_id=listing,
        listing_version_id=version,
        job_run_id=job,
    )
    assert got == scan_id
    (stmt,) = session.executed
    text, params = _sql(stmt)
    assert text.startswith("INSERT INTO health_scans")
    assert "ON CONFLICT (id) DO NOTHING" in text
    assert params["tenant_id"] == TENANT and params["id"] == scan_id
    assert (params["listing_version_id"], params["job_run_id"]) == (version, job)
    assert params["status"] == "unavailable"


async def test_add_finished_takes_a_snapshot_scan_and_its_summary() -> None:
    session = _Session()
    snapshot = uuid4()
    await _scans(session).add_finished(
        uuid4(),
        reason="monitor",
        status="succeeded",
        snapshot_id=snapshot,
        engine_version="health-1.0",
        cost_usd=Decimal("0.0123"),
    )
    _text, params = _sql(session.executed[0])
    assert params["snapshot_id"] == snapshot and params["listing_id"] is None
    assert params["engine_version"] == "health-1.0"


@pytest.mark.parametrize(
    "kw",
    [
        {},  # neither target
        {"listing_id": uuid4(), "listing_version_id": uuid4(), "snapshot_id": uuid4()},  # both
        {"listing_version_id": uuid4()},  # a draft scan without its listing
        {"snapshot_id": uuid4(), "listing_id": uuid4()},  # a snapshot scan with a listing
        {"snapshot_id": uuid4(), "reason": "nightly"},
        {"snapshot_id": uuid4(), "status": "running"},
        {"snapshot_id": uuid4(), "tenant_id": uuid4()},
        {"snapshot_id": uuid4(), "id": uuid4()},
        {"snapshot_id": uuid4(), "no_such_column": 1},
        {"snapshot_id": uuid4(), "cost_usd": 0.5},
    ],
)
async def test_add_finished_refuses_bad_input(kw: dict[str, Any]) -> None:
    session = _Session()
    args: dict[str, Any] = {"reason": "manual", "status": "unavailable", **kw}
    with pytest.raises(ValueError):
        await _scans(session).add_finished(uuid4(), **args)
    assert session.executed == []


async def test_add_finished_refuses_another_tenants_unit_of_work() -> None:
    session = _Session(tenant=uuid4())
    with pytest.raises(CrossTenantQueryError):
        await _scans(session).add_finished(
            uuid4(), reason="manual", status="unavailable", snapshot_id=uuid4()
        )
    assert session.executed == []


@pytest.mark.parametrize(
    "repo", [HealthScanRepository, HealthCheckResultRepository, ListingSnapshotRepository]
)
async def test_append_only_repositories_refuse_update_one(repo: type[Any]) -> None:
    with pytest.raises(TypeError, match="append-only"):
        await repo(_Session(), TENANT).update_one(uuid4(), status="failed")


def test_module_issues_no_update_or_delete() -> None:
    """Nothing in the listing-health repositories builds an UPDATE or DELETE (the scans and their
    results are append-only), except v2-5's fix writes inside `OptimizationVersionRepository`
    (T10), and nothing anywhere builds a DELETE."""
    source = Path(inspect.getfile(listing_health)).read_text(encoding="utf-8")
    module = ast.parse(source)
    imported = {
        alias.name
        for node in ast.walk(module)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    assert "delete" not in imported
    tree = ast.Module(
        body=[
            n
            for n in module.body
            if not (isinstance(n, ast.ClassDef) and n.name == "OptimizationVersionRepository")
        ],
        type_ignores=[],
    )
    called = {
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    }
    assert not called & {"update", "delete", "_scoped_write", "update_one"}


def test_definitions_reader_is_a_platform_reader() -> None:
    repo = evaluation_defs.EvaluationDefsRepository
    assert not issubclass(repo, TenantScopedRepository)
    table: Any = repo.model.__table__
    assert table.name == "evaluation_checks"
    assert "tenant_id" not in table.columns


def test_unit_of_work_carries_the_listing_health_repositories() -> None:
    from app.repositories.uow import repositories_on

    uow = repositories_on(_Session(), TENANT)  # type: ignore[arg-type]
    assert isinstance(uow.health_scans, HealthScanRepository)
    assert uow.health_scans.tenant_id == TENANT
    for name in (
        "listing_snapshots",
        "health_check_results",
        "health_issues",
        "optimization_versions",
    ):
        repo = getattr(uow, name)
        assert isinstance(repo, TenantScopedRepository) and repo.tenant_id == TENANT, name
    assert isinstance(uow.evaluation_defs, evaluation_defs.EvaluationDefsRepository)
