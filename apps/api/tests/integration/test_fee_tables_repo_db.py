"""v2-6 PROFIT-07 (0051; CODE-PLAN T18) [DB]: the fee-table repository against a committed world.
The first save is version 1 and a second first save of the same pair returns None; a save at the
stored version moves it up by one and records who saved; a save at an old version returns None
and changes nothing; two saves racing on one version leave one winner; reads name the tenant, so
another tenant's tables are invisible; a missing pair reads None (the service's `not_set`). The
rules are opaque objects with no fee value."""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from app.repositories.uow import tenant_uow

from . import factories as f
from .conftest import LOCAL_HOSTS
from .jobs_support import JobWorld, jobs_db

__all__ = ["jobs_db"]
pytestmark = pytest.mark.allow_hosts(LOCAL_HOSTS)

FIRST: dict[str, Any] = {"shape": "first"}
SECOND: dict[str, Any] = {"shape": "second"}


def _save(table_id: uuid.UUID, member: uuid.UUID, rules: dict[str, Any], expected: int) -> Any:
    return {
        "fee_table_id": table_id,
        "marketplace": "amazon",
        "category": "kurta",
        "rules": rules,
        "expected_version": expected,
        "updated_by": member,
    }


async def test_first_save_then_a_save_at_the_stored_version(jobs_db: JobWorld) -> None:
    tenant, owner = jobs_db.tenant("acme"), jobs_db.owner("acme")
    teammate = f.member(jobs_db.conn, tenant, "admin")
    table_id = uuid.uuid4()
    async with tenant_uow(tenant) as uow:
        assert await uow.fee_tables.for_pair("amazon", "kurta") is None
        first = await uow.fee_tables.upsert(**_save(table_id, owner, FIRST, 0))
        assert first is not None
        assert (first.id, first.version, first.rules, first.updated_by) == (
            table_id, 1, FIRST, owner,
        )  # fmt: skip
    async with tenant_uow(tenant) as uow:
        assert await uow.fee_tables.upsert(**_save(table_id, owner, SECOND, 0)) is None
        second = await uow.fee_tables.upsert(**_save(table_id, teammate, SECOND, 1))
        assert second is not None
        assert (second.version, second.rules, second.updated_by) == (2, SECOND, teammate)
        assert second.created_at == first.created_at
        assert second.updated_at >= first.updated_at
    async with tenant_uow(tenant) as uow:
        # an old version changes nothing
        assert await uow.fee_tables.upsert(**_save(table_id, owner, FIRST, 1)) is None
        stored = await uow.fee_tables.get(table_id)
        assert stored is not None and (stored.version, stored.rules) == (2, SECOND)
        assert [t.id for t in await uow.fee_tables.list_for_tenant()] == [table_id]


async def test_two_saves_racing_on_one_version_leave_one_winner(jobs_db: JobWorld) -> None:
    tenant, owner = jobs_db.tenant("acme"), jobs_db.owner("acme")
    table_id = uuid.uuid4()

    async def save(rules: dict[str, Any], expected: int) -> Any:
        async with tenant_uow(tenant) as uow:
            row = await uow.fee_tables.upsert(**_save(table_id, owner, rules, expected))
            return None if row is None else row.version

    assert sorted(map(str, await asyncio.gather(save(FIRST, 0), save(SECOND, 0)))) == [
        "1",
        "None",
    ]
    assert sorted(map(str, await asyncio.gather(save(FIRST, 1), save(SECOND, 1)))) == [
        "2",
        "None",
    ]
    rows = jobs_db.conn.execute(
        "SELECT count(*), max(version) FROM fee_tables WHERE tenant_id = %s", (tenant,)
    ).fetchone()
    assert rows == (1, 2)


async def test_another_tenants_tables_are_invisible(jobs_db: JobWorld) -> None:
    tenant, owner = jobs_db.tenant("acme"), jobs_db.owner("acme")
    other = jobs_db.tenant("bharat")
    row = f.fee_table(jobs_db.conn, tenant, owner, category="kurta")
    async with tenant_uow(other) as uow:
        assert await uow.fee_tables.get(row) is None
        assert await uow.fee_tables.for_pair("amazon", "kurta") is None
        assert await uow.fee_tables.list_for_tenant() == []
    async with tenant_uow(tenant) as uow:
        found = await uow.fee_tables.for_pair("amazon", "kurta")
        assert found is not None and found.id == row
