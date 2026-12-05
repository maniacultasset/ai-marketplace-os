"""v2-2 T24 (AC5): the bulk draft surface under app_rw and FORCE RLS.

Another tenant's batch, import or product reads as missing and nothing is written in either
tenant; a forged driver payload naming another tenant's import sends nothing; every new tenant
read sees none of the other tenant's rows (the compiled-criterion half of this proof is
`tests/unit/test_bulk_draft_repo_statements.py`); another tenant's live run, lock or import is
neither counted nor reachable; the one platform read sums both tenants as counts only."""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import psycopg
import pytest
from psycopg.types.json import Jsonb

from .conftest import Conn
from .factories import World, build_world

DRAFT = {"op": "import_draft", "marketplaces": ["amazon"]}


@pytest.fixture(scope="module")
def world(clean_module_admin_conn: Conn) -> World:
    return build_world(clean_module_admin_conn, 2)


@pytest.fixture
def switch_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LISTING_HEALTH_ENABLED", "on")


def owner(conn: Conn, tenant: uuid.UUID) -> Any:
    from app.core.rbac import Principal

    row = conn.execute(
        "SELECT user_id FROM tenant_memberships WHERE tenant_id = %s AND role = 'owner' LIMIT 1",
        [tenant],
    ).fetchone()
    assert row is not None
    return Principal(uuid.UUID(str(row[0])), tenant, "owner", "owner@x.test", "jti")


def written(conn: Conn, tenant: uuid.UUID) -> tuple[int, int]:
    batches = conn.execute("SELECT count(*) FROM batches WHERE tenant_id = %s", [tenant]).fetchone()
    drivers = conn.execute(
        "SELECT count(*) FROM job_runs WHERE tenant_id = %s AND entity_type = 'import_draft'",
        [tenant],
    ).fetchone()
    assert batches is not None and drivers is not None
    return int(str(batches[0])), int(str(drivers[0]))


async def test_batch_read_of_another_tenant_is_not_found(
    iso_settings: None, switch_on: None, world: World, clean_module_admin_conn: Conn
) -> None:
    from app.core.errors import NotFoundError
    from app.services.bulk_draft.read import read_batch

    a, b = world.tenants
    with pytest.raises(NotFoundError):
        await read_batch(owner(clean_module_admin_conn, b), world.rows["batches"][a])
    url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(url) as conn:
        conn.execute("SELECT set_config('app.tenant_id', %s, true)", [str(b)])
        seen = conn.execute(
            "SELECT count(*) FROM batches WHERE id = %s", [world.rows["batches"][a]]
        ).fetchone()
    assert seen == (0,)


async def test_draft_of_another_tenants_import_is_not_found(
    iso_settings: None, switch_on: None, world: World, clean_module_admin_conn: Conn
) -> None:
    from app.core.errors import NotFoundError
    from app.services.bulk_draft.request import accept_import_draft

    a, b = world.tenants
    before = [written(clean_module_admin_conn, t) for t in (a, b)]
    with pytest.raises(NotFoundError):
        await accept_import_draft(
            owner(clean_module_admin_conn, b), str(uuid.uuid4()), "/p",
            world.rows["imports"][a], ["amazon"], b"{}",
        )  # fmt: skip
    assert [written(clean_module_admin_conn, t) for t in (a, b)] == before


async def test_selection_with_another_tenants_product_is_not_found(
    iso_settings: None, switch_on: None, world: World, clean_module_admin_conn: Conn
) -> None:
    from app.core.errors import NotFoundError
    from app.services.bulk_draft.request import accept_selection_draft

    a, b = world.tenants
    before = [written(clean_module_admin_conn, t) for t in (a, b)]
    with pytest.raises(NotFoundError):
        await accept_selection_draft(
            owner(clean_module_admin_conn, b), str(uuid.uuid4()), "/p",
            [world.rows["products"][b], world.rows["products"][a]], ["amazon"], b"{}",
        )  # fmt: skip
    assert [written(clean_module_admin_conn, t) for t in (a, b)] == before


async def test_forged_driver_payload_sends_nothing(
    iso_settings: None, switch_on: None, world: World, clean_module_admin_conn: Conn
) -> None:
    """A driver job of B whose payload names A's import (forged by a direct insert as B): the
    import read is empty under B's scope and no generation is written in either tenant."""
    from app.services.bulk_draft.driver import run_draft
    from app.workers.registry import JobContext
    from mkos_schemas.enums import JobKind

    a, b = world.tenants
    principal = owner(clean_module_admin_conn, b)
    batch = clean_module_admin_conn.execute(
        "INSERT INTO batches (tenant_id, kind, item_count, created_by_user_id) "
        "VALUES (%s, 'generate', 1, %s) RETURNING id",
        [b, principal.user_id],
    ).fetchone()
    assert batch is not None
    payload = {**DRAFT, "batch_id": str(batch[0]), "import_id": str(world.rows["imports"][a])}
    job = clean_module_admin_conn.execute(
        "INSERT INTO job_runs (tenant_id, kind, queue, entity_type, entity_id, payload_json, "
        "correlation_id, created_by) VALUES (%s, 'bulk_import', 'default', 'import_draft', %s, "
        "%s, gen_random_uuid(), %s) RETURNING id",
        [b, batch[0], Jsonb(payload), principal.user_id],
    ).fetchone()
    assert job is not None
    try:
        outcome = await run_draft(
            JobContext(uuid.UUID(str(job[0])), b, JobKind.BULK_IMPORT, "req", payload)
        )
        assert outcome.result is not None and outcome.result["sent"] == 0
        generated = clean_module_admin_conn.execute(
            "SELECT count(*) FROM job_runs WHERE batch_id = %s", [batch[0]]
        ).fetchone()
        assert generated == (0,)
    finally:
        # the forged driver row is B's own live run: left behind, every later test in this
        # module would see B already running a draft (the module shares one world)
        clean_module_admin_conn.execute("DELETE FROM job_runs WHERE id = %s", [job[0]])
        clean_module_admin_conn.execute("DELETE FROM batches WHERE id = %s", [batch[0]])


Read = Callable[[Any, World, uuid.UUID], Awaitable[Any]]
READS: dict[str, Read] = {
    "sent_in_batch": lambda u, w, a: u.job_runs.sent_in_batch(w.rows["batches"][a]),
    "batch_state_counts": lambda u, w, a: u.job_runs.batch_state_counts(w.rows["batches"][a]),
    "count_unstarted_reserving": lambda u, w, a: u.job_runs.count_unstarted_reserving(),
    "live_draft_run": lambda u, w, a: u.job_runs.live_draft_run(),
    "draft_facts_for_import": lambda u, w, a: u.products.draft_facts_for_import(w.rows["imports"][a]),
    "draft_facts_for_ids": lambda u, w, a: u.products.draft_facts_for_ids([w.rows["products"][a]]),
    "statuses_for_pairs": lambda u, w, a: u.listings.statuses_for_pairs(
        [(w.rows["products"][a], "amazon")]
    ),
    "lock_pairs": lambda u, w, a: u.listings.lock_pairs([(w.rows["products"][a], "amazon")]),
}  # fmt: skip


@pytest.mark.parametrize("name", list(READS))
async def test_every_new_read_sees_none_of_another_tenant(
    iso_settings: None, world: World, clean_module_admin_conn: Conn, name: str
) -> None:
    """A's live driver and a queued generation of A (a reserving kind) are in place; B's read
    names A's rows and finds nothing of them (B's own unstarted count does not move)."""
    from app.repositories.uow import tenant_uow

    a, b = world.tenants
    async with tenant_uow(b) as uow:
        before = await uow.job_runs.count_unstarted_reserving()
    listing = world.rows["listings"][a]
    conn = clean_module_admin_conn
    conn.execute(
        "INSERT INTO job_runs (tenant_id, kind, queue, entity_type, entity_id, payload_json, "
        "correlation_id) VALUES (%s, 'bulk_import', 'default', 'import_draft', %s, '{}', "
        "gen_random_uuid())",
        [a, world.rows["batches"][a]],
    )
    conn.execute(
        "INSERT INTO job_runs (tenant_id, kind, queue, entity_type, entity_id, listing_id, "
        "batch_id, payload_json, correlation_id) VALUES (%s, 'listing_generate', 'default', "
        "'listing', %s, %s, %s, '{}', gen_random_uuid())",
        [a, listing, listing, world.rows["batches"][a]],
    )
    try:
        async with tenant_uow(b) as uow:
            found = await READS[name](uow, world, a)
        if name == "count_unstarted_reserving":
            assert found == before
        else:
            assert not found, (name, found)
    finally:
        conn.execute(
            "DELETE FROM job_runs WHERE tenant_id = %s AND (entity_type = 'import_draft' "
            "OR (kind = 'listing_generate' AND batch_id = %s))",
            [a, world.rows["batches"][a]],
        )


async def test_a_repository_of_another_tenant_refuses_writes(
    iso_settings: None, world: World
) -> None:
    from app.db.guard import CrossTenantQueryError
    from app.db.session import unit_of_work
    from app.repositories.jobs import JobRunRepository

    a, b = world.tenants
    async with unit_of_work(a) as session:
        jobs = JobRunRepository(session, b)
        assert await jobs.sent_in_batch(world.rows["batches"][b]) == set()
        with pytest.raises(CrossTenantQueryError):
            await jobs.lock_generate_enqueue()


async def test_another_tenants_live_run_is_neither_counted_nor_seen(
    iso_settings: None, switch_on: None, world: World, clean_module_admin_conn: Conn
) -> None:
    from app.repositories.uow import tenant_uow

    a, b = world.tenants
    clean_module_admin_conn.execute(
        "INSERT INTO job_runs (tenant_id, kind, queue, entity_type, entity_id, payload_json, "
        "correlation_id) VALUES (%s, 'bulk_import', 'default', 'import_draft', %s, '{}', "
        "gen_random_uuid())",
        [a, world.rows["batches"][a]],
    )
    try:
        async with tenant_uow(b) as uow:
            assert await uow.job_runs.live_draft_run() is None
    finally:
        clean_module_admin_conn.execute(
            "DELETE FROM job_runs WHERE tenant_id = %s AND entity_type = 'import_draft'", [a]
        )


async def test_another_tenants_pairs_take_no_lock(
    iso_settings: None, world: World, clean_module_admin_conn: Conn
) -> None:
    """B's `lock_pairs` naming A's product holds its transaction open; an UPDATE on A's listing
    in another session completes within 1 s."""
    from app.repositories.uow import tenant_uow

    a, b = world.tenants
    listing = world.rows["listings"][a]
    product = clean_module_admin_conn.execute(
        "SELECT product_id, marketplace FROM listings WHERE id = %s", [listing]
    ).fetchone()
    assert product is not None

    def update() -> None:
        url = os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("SELECT set_config('app.tenant_id', %s, false)", [str(a)])
            conn.execute("SET lock_timeout = '1s'")
            conn.execute(
                "UPDATE listings SET status_reason = status_reason WHERE id = %s", [listing]
            )

    async with tenant_uow(b) as uow:
        assert await uow.listings.lock_pairs([(uuid.UUID(str(product[0])), str(product[1]))]) == {}
        await asyncio.to_thread(update)


async def test_batch_insert_refuses_another_tenants_import(
    iso_settings: None, world: World, clean_module_admin_conn: Conn
) -> None:
    from app.core.errors import NotFoundError
    from app.repositories.uow import tenant_uow

    a, b = world.tenants
    principal = owner(clean_module_admin_conn, b)
    before = written(clean_module_admin_conn, b)
    with pytest.raises(NotFoundError):
        async with tenant_uow(b, user_id=principal.user_id) as uow:
            await uow.batches.insert(
                "generate", 1, principal.user_id, import_id=world.rows["imports"][a]
            )
    assert written(clean_module_admin_conn, b) == before


async def test_platform_unstarted_sums_both_tenants_as_counts(
    iso_settings: None, world: World, clean_module_admin_conn: Conn
) -> None:
    from datetime import UTC, datetime

    from app.workers.budget import global_room

    a, b = world.tenants
    for tenant in (a, b):
        listing = world.rows["listings"][tenant]
        clean_module_admin_conn.execute(
            "INSERT INTO job_runs (tenant_id, kind, queue, entity_type, entity_id, listing_id, "
            "payload_json, correlation_id) VALUES (%s, 'listing_generate', 'default', 'listing', "
            "%s, %s, '{}', gen_random_uuid())",
            [tenant, listing, listing],
        )
    try:
        _state, counts = await global_room(datetime.now(UTC))
        assert counts[("listing_generate", "listing")] >= 2
        assert all(isinstance(k, tuple) and isinstance(v, int) for k, v in counts.items())
    finally:
        clean_module_admin_conn.execute(
            "DELETE FROM job_runs WHERE kind = 'listing_generate' AND status = 'queued' "
            "AND tenant_id = ANY(%s)",
            [[a, b]],
        )
