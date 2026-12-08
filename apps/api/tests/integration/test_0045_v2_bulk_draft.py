"""0045_v2_bulk_draft (v2-2 T9, T10; AC13): the per-kind batch size and the waiting-generation
index.

Part 1 (T9): a `generate` batch holds 1..20,000 items, every other kind 1..200; the review
backstop is unchanged; the downgrade refuses while a batch over 200 exists. Part 2 (T10): the
partial index `ix_job_runs_waiting_generate` exists, is valid, has its predicate, serves the
backlog promotion, and a rerun after an interrupted build replaces an INVALID one.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from app.db.migrations import alembic_config

from . import factories as f
from .conftest import Conn, ScratchDb, expect_sqlstate

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

REVISION = "0045_v2_bulk_draft"
PARENT = "0042_v2_listing_health"
CHECK = "ck_batches_item_count"
INDEX = "ix_job_runs_waiting_generate"
MakeConfig = Callable[[Path | None], Config]


def _scalar(db: ScratchDb, query: str, params: list[object] | None = None) -> object:
    with psycopg.connect(db.libpq, autocommit=True) as conn:
        row = conn.execute(query, params).fetchone()
    return None if row is None else row[0]


# ---- part 1: the per-kind CHECK (T9) ----


def test_0045_chains_on_the_single_head() -> None:
    script = ScriptDirectory.from_config(alembic_config())
    revision = script.get_revision(REVISION)
    assert revision is not None and revision.down_revision == PARENT
    # 0046 chains on 0045: one head, and 0045 is on its line
    assert len(script.get_heads()) == 1
    assert REVISION in {r.revision for r in script.iterate_revisions("heads", PARENT)}


def test_0045_round_trip(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, "head")
    command.check(cfg)
    index = f"SELECT to_regclass('public.{INDEX}')::text"
    assert _scalar(scratch_db, index) is not None
    command.downgrade(cfg, PARENT)
    assert _scalar(scratch_db, index) is None
    definition = _scalar(
        scratch_db,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s",
        [CHECK],
    )
    assert definition == "CHECK (((item_count >= 1) AND (item_count <= 200)))"
    command.upgrade(cfg, "head")
    command.check(cfg)


@pytest.mark.parametrize(
    ("kind", "count", "accepted"),
    [
        ("generate", 1, True),
        ("generate", 400, True),
        ("generate", 20_000, True),
        ("generate", 20_001, False),
        ("generate", 0, False),
        ("approve", 200, True),
        ("approve", 201, False),
        ("publish", 201, False),
        ("regenerate", 0, False),
    ],
)
def test_item_count_per_kind(db: Conn, kind: str, count: int, accepted: bool) -> None:
    tenant = f.tenant(db)
    user = f.member(db, tenant)
    query = (
        "INSERT INTO batches (tenant_id, kind, item_count, created_by_user_id) "
        "VALUES (%s, %s, %s, %s)"
    )
    params = [tenant, kind, count, user]
    if accepted:
        db.execute(query, params)
    else:
        expect_sqlstate(db, "23514", query, params, constraint=CHECK)


def test_constraint_is_validated(db: Conn) -> None:
    row = db.execute(
        "SELECT convalidated FROM pg_constraint WHERE conname = %s", [CHECK]
    ).fetchone()
    assert row == (True,)


def test_review_backstop_unchanged(db: Conn) -> None:
    """The backstop reads `item_count > 1` for `approve` only (sql/0004/07_review_backstop), so a
    `generate` batch of 400 does not reach it, and an approve batch of 2 keeps its rule."""
    source = db.execute(
        "SELECT prosrc FROM pg_proc WHERE proname = 'review_bulk_backstop'"
    ).fetchone()
    assert source is not None
    body = str(source[0])
    assert "item_count" in body and "generate" not in body


def test_downgrade_refuses_a_batch_over_200(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, "head")
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        tenant = f.tenant(conn)
        user = f.member(conn, tenant)
        conn.execute(
            "INSERT INTO batches (tenant_id, kind, item_count, created_by_user_id) "
            "VALUES (%s, 'generate', 201, %s)",
            [tenant, user],
        )
    with pytest.raises(Exception, match="v2 bulk-draft batches over 200 exist"):
        command.downgrade(cfg, PARENT)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        conn.execute("DELETE FROM batches WHERE item_count > 200")
    command.downgrade(cfg, PARENT)
    command.upgrade(cfg, "head")


# ---- part 2: the waiting-generation index (T10) ----


def test_index_exists_valid_with_its_predicate(db: Conn) -> None:
    row = db.execute(
        "SELECT pg_get_indexdef(i.indexrelid), i.indisvalid FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = %s",
        [INDEX],
    ).fetchone()
    assert row is not None
    definition, valid = str(row[0]), row[1]
    assert valid is True
    assert "(tenant_id, queued_at, id)" in definition
    for part in ("listing_generate", "'queued'", "queue_job_id IS NULL"):
        assert part in definition, definition


def test_promotion_uses_the_index(db: Conn) -> None:
    """The backlog promotion's read (`promote_waiting_generations`) on a tenant with 5,000
    waiting and 50,000 other job rows plans on the partial index after ANALYZE."""
    tenant = f.tenant(db)
    # The waiting rows name listings that do not exist: the session skips FK triggers (a
    # superuser, inside the fixture's rolled-back transaction) so 5,000 listings need not be built.
    db.execute("SET LOCAL session_replication_role = replica")
    db.execute(
        "INSERT INTO job_runs (tenant_id, kind, queue, entity_type, entity_id, payload_json, "
        "correlation_id, queue_job_id) "
        "SELECT %s, 'bulk_import', 'default', 'import', gen_random_uuid(), '{}', "
        "gen_random_uuid(), g::text FROM generate_series(1, 50000) g",
        [tenant],
    )
    db.execute(
        "INSERT INTO job_runs (tenant_id, kind, queue, entity_type, entity_id, listing_id, "
        "payload_json, correlation_id) "
        "SELECT %s, 'listing_generate', 'default', 'listing', gen_random_uuid(), "
        "gen_random_uuid(), '{}', gen_random_uuid() FROM generate_series(1, 5000)",
        [tenant],
    )
    db.execute("ANALYZE job_runs")
    plan = "\n".join(
        str(r[0])
        for r in db.execute(
            "EXPLAIN SELECT id FROM job_runs WHERE tenant_id = %s AND kind = 'listing_generate' "
            "AND status = 'queued' AND queue_job_id IS NULL ORDER BY queued_at, id LIMIT 10 "
            "FOR UPDATE SKIP LOCKED",
            [tenant],
        ).fetchall()
    )
    assert INDEX in plan, plan


def test_rerun_replaces_an_invalid_index(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    """An interrupted CONCURRENTLY build leaves an INVALID index; the upgrade drops and rebuilds
    it. The INVALID state is forced through the catalog (a superuser, scratch database only)."""
    cfg = alembic_env(None)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, PARENT)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        conn.execute(
            f"CREATE INDEX {INDEX} ON public.job_runs (tenant_id, queued_at, id) "
            "WHERE kind = 'listing_generate' AND status = 'queued' AND queue_job_id IS NULL"
        )
        conn.execute(
            "UPDATE pg_index SET indisvalid = false WHERE indexrelid = %s::regclass",
            [f"public.{INDEX}"],
        )
    command.upgrade(cfg, "head")
    valid = _scalar(
        scratch_db,
        "SELECT i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE c.relname = %s",
        [INDEX],
    )
    assert valid is True
