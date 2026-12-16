"""Revision 0046_v2_week1_v11 (Week 1 v1.1, items 3-7): the chain, the round trip, the reruns
(phase A partly done, phase B failed, the index swap interrupted), the downgrade refusals, the
old image's writes on the new schema (the fix log as app_rw), and every new column, table, CHECK,
grant and guard."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import sql
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import ScratchDb, expect_sqlstate, sync_dictionary_on
from .integrity_support import approve, as_app_rw, as_migrator, flow, next_version, scalar, set_gucs
from .ops_support import seed_tenant

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

Conn = psycopg.Connection[tuple[Any, ...]]
MakeConfig = Callable[[Path | None], Config]

PREVIOUS = "0045_v2_bulk_draft"
REVISION = "0046_v2_week1_v11"
OPEN_INDEX = "uq_optimization_versions_open"
FIX_KEY = "uq_optimization_versions_tenant_id_id_listing_id"
NEW_TABLES = frozenset({"fix_events", "batch_items", "marketplace_capabilities"})
FUNCTIONS = (
    "public.audit_allowlist(text)",
    "public.purge_tenant_order()",
    "public.purge_marketplace_account(uuid, uuid, boolean)",
    "public.optimization_versions_guard()",
)
A_COLUMNS = {
    "agent_runs": ("marketplace", "feature", "sku"),
    "health_scans": (
        "content_band",
        "compliance_score",
        "compliance_state",
        "compliance_coverage",
        "category_pack_version",
    ),
    "listing_snapshots": ("field_digests", "normalised_errors"),
}
DIGEST = "a" * 64


@contextmanager
def as_role(conn: Conn, role: str) -> Iterator[Conn]:
    conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
    try:
        yield conn
    finally:
        conn.execute("RESET ROLE")


def _module() -> Any:
    from app.db.migrations import alembic_config

    revision = ScriptDirectory.from_config(alembic_config()).get_revision(REVISION)
    assert revision is not None
    return revision.module


def _columns(conn: Conn, table: str) -> set[str]:
    rows = conn.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = %s::regclass AND attnum > 0 "
        "AND NOT attisdropped",
        (f"public.{table}",),
    ).fetchall()
    return {str(r[0]) for r in rows}


def _tables(conn: Conn) -> set[str]:
    rows = conn.execute(
        "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
    ).fetchall()
    return {str(r[0]) for r in rows}


def _shape(conn: Conn) -> dict[str, Any]:
    """What 0046 changes, read from the catalog: tables, A columns, function bodies, the open
    index, and the marketplace CHECKs it widens."""
    shape: dict[str, Any] = {"tables": _tables(conn)}
    for table in A_COLUMNS:
        shape[table] = _columns(conn, table)
    shape["optimization_versions"] = _columns(conn, "optimization_versions")
    for function in FUNCTIONS:
        shape[function] = scalar(
            conn, "SELECT md5(pg_get_functiondef(%s::regprocedure))", (function,)
        )
    shape["index"] = scalar(
        conn, "SELECT pg_get_indexdef(to_regclass(%s))", (f"public.{OPEN_INDEX}",)
    )
    shape["fix_key"] = scalar(
        conn,
        "SELECT (SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s)",
        (FIX_KEY,),
    )
    shape["temp_indexes"] = scalar(
        conn,
        "SELECT count(*) FROM pg_class WHERE relname IN (%s, %s)",
        (f"{OPEN_INDEX}_next", f"{OPEN_INDEX}_prev"),
    )
    for constraint in (
        "ck_evaluation_dimensions_marketplace",
        "ck_evaluation_checks_marketplace",
        "ck_listing_snapshots_marketplace",
        "ck_optimization_versions_state",
    ):
        shape[constraint] = scalar(
            conn,
            "SELECT pg_get_constraintdef(oid) || convalidated::text FROM pg_constraint "
            "WHERE conname = %s",
            (constraint,),
        )
    return shape


def _version(conn: Conn) -> str:
    return str(scalar(conn, "SELECT version_num FROM alembic_version"))


# ---- the chain, the round trip, the reruns ----


def test_chained_on_0045() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    # 0049_v2_unknown_scan_refresh and then 0047_v2_market_data sit on top
    assert REVISION in {r.revision for r in script.walk_revisions()}
    rev = script.get_revision(REVISION)
    assert rev is not None and rev.down_revision == PREVIOUS


def test_upgrade_downgrade_upgrade(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        before = _shape(conn)
    assert not before["tables"] & NEW_TABLES
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        after = _shape(conn)
        assert after["tables"] == before["tables"] | NEW_TABLES
        for table, columns in A_COLUMNS.items():
            assert after[table] == before[table] | set(columns)
        assert "'validated'" in after["index"]
        assert after["temp_indexes"] == 0
        assert before["fix_key"] is None
        assert after["fix_key"] == "UNIQUE (tenant_id, id, listing_id)"
    command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == before
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == after
    # `alembic check` compares at head; 0049 (no column, table or index) and the Week 2 0047 sit on
    # top, and the ORM mirrors both
    command.upgrade(cfg, "head")
    command.check(cfg)  # the ORM mirrors every 0046 column, table, key and index


def test_rerun_after_a_lock_timeout_inside_phase_a(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    """`health_scans` is held, so A1 stops after the `agent_runs` ALTER (lock_timeout 5s): the
    stamp stays 0045, agent_runs keeps its new columns (an expansion only), and a rerun repeats
    that ALTER as a no-op and finishes."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq) as blocker:
        blocker.execute("LOCK TABLE health_scans IN SHARE MODE")
        with pytest.raises(Exception, match="lock timeout"):
            command.upgrade(cfg, REVISION)
        blocker.rollback()
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == PREVIOUS
        assert set(A_COLUMNS["agent_runs"]) <= _columns(conn, "agent_runs")
        assert not set(A_COLUMNS["health_scans"]) & _columns(conn, "health_scans")
        assert not _tables(conn) & NEW_TABLES
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert _tables(conn) >= NEW_TABLES


def test_rerun_after_phase_a1_alone(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    """A1 run by hand (as if the migration died right after it), then the whole upgrade."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    module = _module()
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        for statement in module._a1_statements():
            conn.execute(statement)
        assert not scalar(
            conn,
            "SELECT bool_and(convalidated) FROM pg_constraint WHERE conname = 'ck_agent_runs_sku'",
        )
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert (
            scalar(
                conn,
                "SELECT count(*) FROM pg_constraint WHERE conname = 'ck_agent_runs_sku' "
                "AND convalidated",
            )
            == 1
        )


def test_rerun_after_phase_b_fails(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    """A table in the way fails B late (step 07): the transaction rolls back, A stays (columns,
    validated CHECKs, the swapped index) and the stamp stays 0045; a rerun repeats A and runs B."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        conn.execute("CREATE TABLE public.batch_items (x integer)")
    with pytest.raises(Exception, match="batch_items"):
        command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == PREVIOUS
        assert set(A_COLUMNS["listing_snapshots"]) <= _columns(conn, "listing_snapshots")
        assert "fix_events" not in _tables(conn)
        assert "marketplace_capabilities" not in _tables(conn)
        # phase A: validated_at, the widened state CHECK and the fix key are in place
        assert "validated_at" in _columns(conn, "optimization_versions")
        assert (
            scalar(conn, "SELECT count(*) FROM pg_constraint WHERE conname = %s", (FIX_KEY,)) == 1
        )
        assert "'validated'" in str(
            scalar(conn, "SELECT pg_get_indexdef(%s::regclass)", (f"public.{OPEN_INDEX}",))
        )
        conn.execute("DROP TABLE public.batch_items")
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert _tables(conn) >= NEW_TABLES


def test_rerun_after_the_index_swap_stopped_between_drop_and_rename(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    """The old index is gone and `_next` is valid: the rerun renames it first and never leaves
    the table without the open-fix index."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        conn.execute(
            f"CREATE UNIQUE INDEX {OPEN_INDEX}_next ON public.optimization_versions "
            "(tenant_id, listing_id) WHERE state IN ('proposed', 'validated', 'approved', "
            "'published')"
        )
        conn.execute(f"DROP INDEX public.{OPEN_INDEX}")
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert not scalar(conn, "SELECT to_regclass(%s)", (f"public.{OPEN_INDEX}_next",))
        definition = str(
            scalar(conn, "SELECT pg_get_indexdef(%s::regclass)", (f"public.{OPEN_INDEX}",))
        )
        assert "UNIQUE" in definition and "'validated'" in definition


def _invalidate(conn: Conn, index: str) -> None:
    """Mark `index` as a stopped CONCURRENTLY build or drop leaves it (superuser catalog edit)."""
    conn.execute(
        "UPDATE pg_index SET indisvalid = false, indisready = false "
        "WHERE indexrelid = %s::regclass",
        (f"public.{index}",),
    )


def test_rerun_after_the_old_index_drop_stopped_halfway(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    """`DROP INDEX CONCURRENTLY` timed out after marking the old index dead, `_next` is valid:
    the rerun keeps `_next` (the only enforcing index), drops the dead one and renames."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        conn.execute(
            f"CREATE UNIQUE INDEX {OPEN_INDEX}_next ON public.optimization_versions "
            "(tenant_id, listing_id) WHERE state IN ('proposed', 'validated', 'approved', "
            "'published')"
        )
        next_oid = scalar(conn, "SELECT %s::regclass::oid", (f"public.{OPEN_INDEX}_next",))
        _invalidate(conn, OPEN_INDEX)
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert scalar(conn, "SELECT %s::regclass::oid", (f"public.{OPEN_INDEX}",)) == next_oid
        assert scalar(
            conn,
            "SELECT indisvalid AND indisready FROM pg_index WHERE indexrelid = %s::regclass",
            (f"public.{OPEN_INDEX}",),
        )
        assert not scalar(conn, "SELECT to_regclass(%s)", (f"public.{OPEN_INDEX}_next",))


def test_rerun_after_a_concurrent_build_stopped(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    """A CONCURRENTLY build that timed out leaves an INVALID index (`_next`, or the fix key):
    the rerun drops it and builds it again; the old open index enforced throughout."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        conn.execute(
            f"CREATE UNIQUE INDEX {OPEN_INDEX}_next ON public.optimization_versions "
            "(tenant_id, listing_id) WHERE state IN ('proposed', 'validated', 'approved', "
            "'published')"
        )
        conn.execute(
            f"CREATE UNIQUE INDEX {FIX_KEY} ON public.optimization_versions "
            "(tenant_id, id, listing_id)"
        )
        _invalidate(conn, f"{OPEN_INDEX}_next")
        _invalidate(conn, FIX_KEY)
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        for index in (OPEN_INDEX, FIX_KEY):
            assert scalar(
                conn,
                "SELECT indisvalid AND indisready FROM pg_index WHERE indexrelid = %s::regclass",
                (f"public.{index}",),
            ), index
        assert not scalar(conn, "SELECT to_regclass(%s)", (f"public.{OPEN_INDEX}_next",))
        assert (
            scalar(conn, "SELECT count(*) FROM pg_constraint WHERE conname = %s", (FIX_KEY,)) == 1
        )


def test_phase_b_fails_fast_while_a_listing_writer_is_open(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    """A writer holds `listings` (ROW EXCLUSIVE): B waits at most 5s for its FKs (10_late_fks),
    fails with a lock timeout and rolls back to A; a rerun after the writer ends finishes."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq) as writer:
        writer.execute("LOCK TABLE listings IN ROW EXCLUSIVE MODE")
        with pytest.raises(Exception, match="lock timeout"):
            command.upgrade(cfg, REVISION)
        writer.rollback()
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == PREVIOUS
        assert "validated_at" in _columns(conn, "optimization_versions")
        assert not _tables(conn) & NEW_TABLES
        assert not scalar(
            conn,
            "SELECT count(*) FROM pg_trigger WHERE tgname = 'optimization_versions_log_insert'",
        )
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION


def test_backfill_writes_one_state_event_per_existing_fix(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    sync_dictionary_on(scratch_db.url)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        tenant, listing, _version_id, fix = _bare_fix(conn)
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT kind, from_state, to_state, reason_code, tenant_id, listing_id FROM fix_events "
            "WHERE fix_id = %s",
            (fix,),
        ).fetchall()
        assert rows == [("state", None, "proposed", "backfilled_0046", tenant, listing)]
    # only backfilled events: the downgrade goes through and keeps the fix
    command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert scalar(conn, "SELECT state FROM optimization_versions WHERE id = %s", (fix,)) == (
            "proposed"
        )
    command.upgrade(cfg, REVISION)


def _bare_product(conn: Conn, tenant: UUID) -> UUID:
    """A product (the scratch database's dictionary is synced first)."""
    return f.product(conn, tenant)


def _bare_fix(conn: Conn) -> tuple[UUID, UUID, UUID, UUID]:
    """(tenant, listing, version, fix) on a scratch database."""
    tenant = f.tenant(conn)
    listing = f.listing(conn, tenant, _bare_product(conn, tenant))
    version = f.version(conn, tenant, listing)
    scan = f.health_scan(conn, tenant, listing_id=listing, listing_version_id=version)
    return tenant, listing, version, f.optimization_version(conn, tenant, listing, version, scan)


def _new_fix(conn: Conn) -> None:
    _bare_fix(conn)


def _batch_item(conn: Conn) -> None:
    tenant = f.tenant(conn)
    batch = f.batch(conn, tenant, kind="generate")
    f.batch_item(conn, tenant, batch, _bare_product(conn, tenant))


def _myntra_dimension(conn: Conn) -> None:
    f.insert(
        conn,
        "evaluation_dimensions",
        marketplace="myntra",
        category="kurtas",
        checks_version=1,
        dimension="T",
        name="Title",
        weight="20",
        effective_from="2026-12-08T00:00:00Z",
        is_current=True,
    )


def _tagged_run(conn: Conn) -> None:
    f.agent_run(conn, f.tenant(conn), feature="fix")


def _marketplace_run(conn: Conn) -> None:
    f.agent_run(conn, f.tenant(conn), marketplace="amazon")


def _sku_run(conn: Conn) -> None:
    f.agent_run(conn, f.tenant(conn), sku="KURTA-001")


def _compliance_scan(conn: Conn) -> None:
    f.health_scan(conn, f.tenant(conn), compliance_state="clear", compliance_coverage="1")


def _digested_snapshot(conn: Conn) -> None:
    tenant = f.tenant(conn)
    f.listing_snapshot(
        conn, tenant, f.marketplace_account(conn, tenant), field_digests=Jsonb({"title": DIGEST})
    )


def _errored_snapshot(conn: Conn) -> None:
    tenant = f.tenant(conn)
    f.listing_snapshot(
        conn, tenant, f.marketplace_account(conn, tenant), normalised_errors=Jsonb([])
    )


# Not makers of their own: `validated` and `validated_at` need a validation event (the guard), which
# the event refusal already covers; a check row on a new marketplace needs its dimension row
# (fk_evaluation_checks_dimension), which `_myntra_dimension` covers; a compliance score alone is
# refused by ck_health_scans_compliance.


@pytest.mark.parametrize(
    "make",
    [
        _new_fix,
        _batch_item,
        _myntra_dimension,
        _tagged_run,
        _marketplace_run,
        _sku_run,
        _compliance_scan,
        _digested_snapshot,
        _errored_snapshot,
    ],
)
def test_downgrade_refuses_and_changes_nothing(
    alembic_env: MakeConfig, scratch_db: ScratchDb, make: Callable[[Conn], None]
) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, REVISION)
    sync_dictionary_on(scratch_db.url)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        make(conn)
        before = _shape(conn)
    with pytest.raises(Exception, match="0046 downgrade refused"):
        command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert _shape(conn) == before


def test_every_0046_constraint_is_validated(db: Conn) -> None:
    module = _module()
    names = [name for _t, _c, checks in module.HOT for name, _d in checks]
    rows = db.execute(
        "SELECT conname FROM pg_constraint WHERE NOT convalidated AND (conname = ANY (%s) "
        "OR conrelid IN ('public.fix_events'::regclass, 'public.batch_items'::regclass, "
        "'public.marketplace_capabilities'::regclass, 'public.optimization_versions'::regclass, "
        "'public.evaluation_dimensions'::regclass, 'public.evaluation_checks'::regclass))",
        (names,),
    ).fetchall()
    assert rows == []
    assert len(names) == 16


def _refused(db: Conn, constraint: str, write: Callable[[], object]) -> None:
    """`write` fails on `constraint` itself, not on another CHECK."""
    with pytest.raises(psycopg.errors.CheckViolation) as refused, db.transaction():
        write()
    assert refused.value.diag.constraint_name == constraint


# ---- the old image on the new schema ----


def _fix_world(db: Conn) -> tuple[Any, UUID, UUID]:
    """A flow (v1 current) with a scan of v1 and a regenerated v2 (current, not approved)."""
    fl = flow(db)
    scan = f.health_scan(db, fl.tenant_id, listing_id=fl.listing_id, listing_version_id=fl.v1)
    v2 = next_version(db, fl.tenant_id, fl.listing_id, fl.v1, "regeneration", fl.operator)
    return fl, scan, v2


DRAFTED = "UPDATE optimization_versions SET after_version_id = %s, after_digest = %s WHERE id = %s"


def _move(db: Conn, fix: UUID, state: str, stamp: str | None = None) -> None:
    query = sql.SQL("UPDATE optimization_versions SET state = %s{} WHERE id = %s").format(
        sql.SQL("") if stamp is None else sql.SQL(", {} = now()").format(sql.Identifier(stamp))
    )
    db.execute(query, (state, fix))


def _states(db: Conn, fix: UUID) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT from_state, to_state, actor_user_id, job_run_id FROM fix_events "
        "WHERE fix_id = %s AND kind = 'state' ORDER BY seq",
        (fix,),
    ).fetchall()


def test_old_image_fix_flow_as_app_rw_logs_each_state_once(db: Conn) -> None:
    """The deployed write sequence (add_proposed, set_after, proposed→approved, published,
    verified_live) as app_rw under the tenant GUC: the guard still allows it (no validation
    event), and the log trigger writes exactly one `state` row per insert and state move, with
    the session's user and job, under RLS (the INSERT grant, the WITH CHECK and the identity)."""
    fl, scan, v2 = _fix_world(db)
    approve(db, v2, fl.reviewer)
    job = uuid4()
    with as_app_rw(db, fl.tenant_id):
        set_gucs(db, user_id=fl.operator, job_id=job)
        fix = f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
        db.execute(DRAFTED, (v2, bytes([9]) * 32, fix))  # no state change: no event
        _move(db, fix, "approved", "approved_at")
        _move(db, fix, "published", "published_at")
        _move(db, fix, "verified_live", "verified_at")
        events = _states(db, fix)
    assert events == [
        (None, "proposed", fl.operator, job),
        ("proposed", "approved", fl.operator, job),
        ("approved", "published", fl.operator, job),
        ("published", "verified_live", fl.operator, job),
    ]


def test_old_image_reject_and_second_open_fix(db: Conn) -> None:
    fl, scan, _v2 = _fix_world(db)
    with as_app_rw(db, fl.tenant_id):
        fix = f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
        error = expect_sqlstate(
            db,
            "23505",
            "INSERT INTO optimization_versions (tenant_id, listing_id, before_version_id, "
            "before_digest, before_scan_id) VALUES (%s, %s, %s, %s, %s)",
            (fl.tenant_id, fl.listing_id, fl.v1, bytes([7]) * 32, scan),
        )
        assert error.diag.constraint_name == OPEN_INDEX
        _move(db, fix, "rejected")
        assert [row[:2] for row in _states(db, fix)] == [
            (None, "proposed"),
            ("proposed", "rejected"),
        ]


def test_old_image_rows_without_the_new_columns(db: Conn) -> None:
    side = seed_tenant(db)
    with as_app_rw(db, side.tenant_id):
        snapshot = f.listing_snapshot(db, side.tenant_id, side.account_id)
        f.health_scan(db, side.tenant_id, snapshot_id=snapshot)
        f.health_scan(
            db,
            side.tenant_id,
            snapshot_id=snapshot,
            status="succeeded",
            report=Jsonb({"band": "needs_work"}),
            engine_version="health-1.0",
            checks_version=1,
            band="needs_work",
            coverage="0.9",
            confidence="high",
            score="71.5",
        )
        f.agent_run(db, side.tenant_id)


def test_the_kept_index_name_maps_to_listing_busy() -> None:
    from app.db.integrity import CONSTRAINT_CODES
    from mkos_schemas.codes import ErrorCode

    assert CONSTRAINT_CODES[OPEN_INDEX] == ErrorCode.LISTING_BUSY
    assert CONSTRAINT_CODES[f"{OPEN_INDEX}_next"] == ErrorCode.LISTING_BUSY


# ---- health_scans: the v1.1 summary columns ----

SUCCEEDED: dict[str, Any] = {
    "status": "succeeded",
    "report": Jsonb({"band": "needs_work"}),
    "engine_version": "health-1.1",
    "checks_version": 1,
    "band": "needs_work",
    "coverage": "0.9",
    "confidence": "high",
    "score": "71.5",
}


def test_health_scan_summary_columns_are_checked(db: Conn) -> None:
    side = seed_tenant(db)
    snapshot = f.listing_snapshot(db, side.tenant_id, side.account_id)
    good = {
        **SUCCEEDED,
        "content_band": "needs_work",
        "compliance_score": "88.5",
        "compliance_state": "issues",
        "compliance_coverage": "0.8",
        "category_pack_version": 2,
    }
    f.health_scan(db, side.tenant_id, snapshot_id=snapshot, **good)
    # the contract's compliance score may be null
    f.health_scan(db, side.tenant_id, snapshot_id=snapshot, **{**good, "compliance_score": None})
    # not encoded (the gate list is unconfirmed): blocked compliance, no hard gate, healthy content
    f.health_scan(
        db,
        side.tenant_id,
        snapshot_id=snapshot,
        **{**good, "compliance_state": "blocked", "content_band": "healthy"},
    )
    for bad in (
        {"content_band": "fine"},
        {"compliance_score": "100.01"},
        {"compliance_state": "pending"},
        {"compliance_coverage": "1.01"},
        {"category_pack_version": 0},
        {"compliance_state": None},  # coverage without state
        {"compliance_coverage": None},  # state without coverage
        {"compliance_state": None, "compliance_coverage": None},  # a score without a section
    ):
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            f.health_scan(db, side.tenant_id, snapshot_id=snapshot, **{**good, **bad})


def test_read_roles_see_the_summary_columns_but_not_the_report(db: Conn) -> None:
    for role in ("app_ro", "app_platform_ro"):
        for column in A_COLUMNS["health_scans"]:
            assert scalar(
                db, "SELECT has_column_privilege(%s, 'health_scans', %s, 'SELECT')", (role, column)
            ), (role, column)
        assert not scalar(
            db, "SELECT has_column_privilege(%s, 'health_scans', 'report', 'SELECT')", (role,)
        )


def test_band_is_documented_as_overall(db: Conn) -> None:
    comment = scalar(
        db,
        "SELECT col_description('public.health_scans'::regclass, attnum) FROM pg_attribute "
        "WHERE attrelid = 'public.health_scans'::regclass AND attname = 'band'",
    )
    assert "overall" in str(comment)


# ---- listing_snapshots: digests and normalised errors ----


def _big_array() -> Jsonb:
    return Jsonb([{"blob": "".join(uuid4().hex for _ in range(34_000))}])


@pytest.mark.parametrize(
    "bad",
    [
        {"field_digests": Jsonb([DIGEST])},
        {"field_digests": Jsonb({"title": "A" * 64})},
        {"field_digests": Jsonb({"title": "a" * 63})},
        {"field_digests": Jsonb({"title": 1})},
        {"field_digests": Jsonb({"title": {"x": DIGEST}})},
        {"normalised_errors": Jsonb({})},
        {"normalised_errors": _big_array()},
    ],
)
def test_snapshot_digests_and_errors_are_checked(db: Conn, bad: dict[str, Any]) -> None:
    side = seed_tenant(db)
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.listing_snapshot(db, side.tenant_id, side.account_id, **bad)


def test_snapshot_digests_and_errors_accepted(db: Conn) -> None:
    side = seed_tenant(db)
    f.listing_snapshot(
        db,
        side.tenant_id,
        side.account_id,
        field_digests=Jsonb({"title": DIGEST, "bullets[0]": "0" * 64, "attributes.colour": DIGEST}),
        normalised_errors=Jsonb([{"raw_code": "90220"}]),
    )
    f.listing_snapshot(
        db, side.tenant_id, side.account_id, field_digests=Jsonb({}), normalised_errors=Jsonb([])
    )


def test_read_roles_never_see_digests_or_errors(db: Conn) -> None:
    for role in ("app_ro", "app_platform_ro"):
        for column in A_COLUMNS["listing_snapshots"]:
            assert not scalar(
                db,
                "SELECT has_column_privilege(%s, 'listing_snapshots', %s, 'SELECT')",
                (role, column),
            ), (role, column)


def test_a_myntra_snapshot_passes_the_check_but_not_the_account_fk(db: Conn) -> None:
    side = seed_tenant(db)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.listing_snapshot(db, side.tenant_id, side.account_id, marketplace="myntra")
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.listing_snapshot(db, side.tenant_id, side.account_id, marketplace="ajio")


# ---- marketplaces: five on the V2 definitions, two on V1 tables ----


def test_v1_tables_refuse_a_new_marketplace(db: Conn) -> None:
    side = seed_tenant(db)
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.listing(db, side.tenant_id, marketplace="myntra")
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.marketplace_account(db, side.tenant_id, marketplace="myntra")
    batch = f.batch(db, side.tenant_id, kind="generate")
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.batch_item(db, side.tenant_id, batch, side.product_id, marketplace="myntra")


def test_v2_definitions_take_every_contract_marketplace(db: Conn) -> None:
    for marketplace in ("amazon", "flipkart", "myntra", "meesho", "nykaa"):
        category = f"cat_{uuid4().hex[:12]}"
        f.insert(
            db,
            "evaluation_dimensions",
            marketplace=marketplace,
            category=category,
            checks_version=1,
            dimension="T",
            name="Title",
            weight="20",
            effective_from="2026-12-08T00:00:00Z",
            is_current=True,
        )
        f.insert(
            db,
            "evaluation_checks",
            marketplace=marketplace,
            category=category,
            checks_version=1,
            check_id="T01",
            dimension="T",
            name="Title length",
            weight="10",
            check_type="code",
            hard_gate=False,
            effective_from="2026-12-08T00:00:00Z",
            is_current=True,
        )
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.insert(
            db,
            "evaluation_dimensions",
            marketplace="ajio",
            category="x",
            checks_version=1,
            dimension="T",
            name="Title",
            weight="20",
            effective_from="2026-12-08T00:00:00Z",
            is_current=True,
        )


# ---- agent_runs: the cost tags ----


def test_agent_run_tags(db: Conn) -> None:
    tenant = f.tenant(db)
    for marketplace in ("amazon", "flipkart", "myntra", "meesho", "nykaa"):
        f.agent_run(db, tenant, marketplace=marketplace, feature="fix", sku="KURTA-001")
    # the feature list is the contract's: any snake_case name is stored (a later RunFeature
    # member never fails a cost record)
    for feature in ("creation", "health_scan", "bulk", "monitor"):
        f.agent_run(db, tenant, feature=feature)
    for bad, constraint in (
        ({"marketplace": "ajio"}, "ck_agent_runs_marketplace"),
        ({"feature": "Fix"}, "ck_agent_runs_feature"),
        ({"feature": "health-scan"}, "ck_agent_runs_feature"),
        ({"feature": ""}, "ck_agent_runs_feature"),
        ({"sku": ""}, "ck_agent_runs_sku"),
        ({"sku": "x" * 201}, "ck_agent_runs_sku"),
    ):
        _refused(db, constraint, partial(f.agent_run, db, tenant, **bad))


# ---- the fix guard ----


def _validation(
    db: Conn, fl: Any, fix: UUID, version: UUID | None, *, passed: bool = True, round_: int = 1
) -> UUID:
    return f.fix_event(
        db,
        fl.tenant_id,
        fix,
        fl.listing_id,
        kind="validation",
        reason_code=None,
        round=round_,
        validation=Jsonb({"passed": passed, "checks": []}),
        passed=passed,
        version_id=version,
    )


VALIDATED = (
    "UPDATE optimization_versions SET state = 'validated', validated_at = now() WHERE id = %s"
)


def test_validated_needs_a_passing_check_of_the_after_version(db: Conn) -> None:
    fl, scan, v2 = _fix_world(db)
    fix = f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
    # no after-version
    expect_sqlstate(db, "GRD01", VALIDATED, (fix,))
    db.execute(DRAFTED, (v2, bytes([9]) * 32, fix))
    # no validation event, a failed one, one of another version
    expect_sqlstate(db, "GRD01", VALIDATED, (fix,))
    _validation(db, fl, fix, v2, passed=False)
    expect_sqlstate(db, "GRD01", VALIDATED, (fix,))
    _validation(db, fl, fix, fl.v1, round_=2)
    expect_sqlstate(db, "GRD01", VALIDATED, (fix,))
    # a validated fix has its time
    _validation(db, fl, fix, v2, round_=3)
    expect_sqlstate(
        db,
        "23514",
        "UPDATE optimization_versions SET state = 'validated' WHERE id = %s",
        (fix,),
        constraint="ck_optimization_versions_validated",
    )
    db.execute(VALIDATED, (fix,))
    # frozen once it leaves proposed: versions and validated_at
    expect_sqlstate(db, "GRD01", DRAFTED, (fl.v1, bytes([9]) * 32, fix))
    expect_sqlstate(
        db,
        "GRD01",
        "UPDATE optimization_versions SET validated_at = now() - interval '1 day' WHERE id = %s",
        (fix,),
    )
    # never back to proposed, never straight to published
    expect_sqlstate(
        db,
        "GRD01",
        "UPDATE optimization_versions SET state = 'proposed', validated_at = NULL WHERE id = %s",
        (fix,),
    )
    # validated → approved needs the human-approved after-version
    expect_sqlstate(
        db,
        "GRD01",
        "UPDATE optimization_versions SET state = 'approved', approved_at = now() WHERE id = %s",
        (fix,),
    )
    approve(db, v2, fl.reviewer)
    _move(db, fix, "approved", "approved_at")
    assert [row[:2] for row in _states(db, fix)] == [
        (None, "proposed"),
        ("proposed", "validated"),
        ("validated", "approved"),
    ]


def test_validated_can_be_rejected_and_holds_the_listing(db: Conn) -> None:
    fl, scan, v2 = _fix_world(db)
    fix = f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
    db.execute(DRAFTED, (v2, bytes([9]) * 32, fix))
    _validation(db, fl, fix, v2)
    db.execute(VALIDATED, (fix,))
    error = expect_sqlstate(
        db,
        "23505",
        "INSERT INTO optimization_versions (tenant_id, listing_id, before_version_id, "
        "before_digest, before_scan_id) VALUES (%s, %s, %s, %s, %s)",
        (fl.tenant_id, fl.listing_id, fl.v1, bytes([7]) * 32, scan),
    )
    assert error.diag.constraint_name == OPEN_INDEX
    _move(db, fix, "rejected")
    f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)


def test_legacy_approval_only_without_a_validation_event(db: Conn) -> None:
    fl, scan, v2 = _fix_world(db)
    approve(db, v2, fl.reviewer)
    fix = f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
    db.execute(DRAFTED, (v2, bytes([9]) * 32, fix))
    _validation(db, fl, fix, v2)
    expect_sqlstate(
        db,
        "GRD01",
        "UPDATE optimization_versions SET state = 'approved', approved_at = now() WHERE id = %s",
        (fix,),
    )
    # a failed check blocks the legacy edge too
    other_fl, other_scan, other_v2 = _fix_world(db)
    approve(db, other_v2, other_fl.reviewer)
    other = f.optimization_version(
        db, other_fl.tenant_id, other_fl.listing_id, other_fl.v1, other_scan
    )
    db.execute(DRAFTED, (other_v2, bytes([9]) * 32, other))
    _validation(db, other_fl, other, None, passed=False)
    expect_sqlstate(
        db,
        "GRD01",
        "UPDATE optimization_versions SET state = 'approved', approved_at = now() WHERE id = %s",
        (other,),
    )
    _move(db, other, "rejected")


def test_app_rw_may_set_validated_at(db: Conn) -> None:
    fl, scan, v2 = _fix_world(db)
    with as_app_rw(db, fl.tenant_id):
        fix = f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
        db.execute(DRAFTED, (v2, bytes([9]) * 32, fix))
        _validation(db, fl, fix, v2)
        db.execute(VALIDATED, (fix,))
        assert scalar(db, "SELECT state FROM optimization_versions WHERE id = %s", (fix,)) == (
            "validated"
        )


# ---- fix_events ----


def _event_world(db: Conn) -> tuple[Any, UUID, UUID, UUID]:
    fl, scan, v2 = _fix_world(db)
    fix = f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
    return fl, scan, v2, fix


def test_fix_events_are_append_only(db: Conn) -> None:
    fl, _scan, _v2, fix = _event_world(db)
    event = f.fix_event(db, fl.tenant_id, fix, fl.listing_id)
    with as_app_rw(db, fl.tenant_id):
        f.fix_event(db, fl.tenant_id, fix, fl.listing_id)
        expect_sqlstate(db, "42501", "UPDATE fix_events SET note = 'x' WHERE id = %s", (event,))
        expect_sqlstate(db, "42501", "DELETE FROM fix_events WHERE id = %s", (event,))
        expect_sqlstate(db, "42501", "TRUNCATE fix_events")
    expect_sqlstate(db, "GRD01", "UPDATE fix_events SET note = 'x' WHERE id = %s", (event,))
    with as_migrator(db):
        expect_sqlstate(db, "GRD01", "DELETE FROM fix_events WHERE id = %s", (event,))
        expect_sqlstate(db, "GRD01", "TRUNCATE fix_events")
        db.execute("SELECT set_config('app.purge_tenant', %s, true)", (str(fl.tenant_id),))
        db.execute("DELETE FROM fix_events WHERE id = %s", (event,))
        db.execute("SELECT set_config('app.purge_tenant', '', true)")


def test_fix_event_rows_are_checked(db: Conn) -> None:
    fl, _scan, v2, fix = _event_world(db)
    ok_validation = {
        "kind": "validation",
        "reason_code": None,
        "round": 1,
        "validation": Jsonb({"passed": True}),
        "passed": True,
    }
    good: list[dict[str, Any]] = [
        {},
        {"kind": "state", "reason_code": None, "from_state": "proposed", "to_state": "validated"},
        {
            "kind": "request",
            "reason_code": None,
            "prior_status": "approved",
            "prior_status_reason": None,
            "prior_approved_version_id": fl.v1,
            "issue_keys": ["t01.title_short", "c02:x-1"],
            "target_fields": ["content.title", "content.bullets[0]"],
            "job_run_id": uuid4(),
        },
        ok_validation,
        {**ok_validation, "round": 4, "version_id": v2, "cost_usd": "0.012345"},
        {**ok_validation, "validation": Jsonb({"passed": False}), "passed": False},
        {**ok_validation, "changes": Jsonb([]), "report": Jsonb({"band": "healthy"})},
        {"kind": "seller_edit", "reason_code": None, "version_id": v2, "changed_paths": ["a.b"]},
        {"note": "Too salesy.", "actor_user_id": uuid4()},
    ]
    for columns in good:
        f.fix_event(db, fl.tenant_id, fix, fl.listing_id, **columns)
    passed = "ck_fix_events_passed"
    state = "ck_fix_events_state"
    request = "ck_fix_events_request"
    bad: list[tuple[dict[str, Any], str]] = [
        ({"kind": "comment"}, "ck_fix_events_kind"),
        ({"kind": "state", "reason_code": None}, state),  # a state row names its new state
        ({"to_state": "validated"}, state),  # only a state row does
        ({"from_state": "proposed"}, state),
        ({"kind": "state", "reason_code": None, "to_state": "draft"}, "ck_fix_events_to_state"),
        ({"kind": "request", "reason_code": None}, request),  # a request records the prior status
        ({"prior_status": "approved"}, request),  # only a request does
        (
            {"kind": "request", "reason_code": None, "prior_status": "Approved"},
            "ck_fix_events_prior_status",
        ),
        (
            {
                "kind": "request",
                "reason_code": None,
                "prior_status": "a",
                "prior_status_reason": "X",
            },
            "ck_fix_events_prior_status_reason",
        ),
        ({**ok_validation, "round": None}, "ck_fix_events_validation_round"),
        ({**ok_validation, "round": 0}, "ck_fix_events_round"),
        ({**ok_validation, "passed": None}, passed),
        ({**ok_validation, "passed": False}, passed),  # the verdict is the FixValidation's
        ({**ok_validation, "validation": Jsonb([True])}, passed),  # not an object: no verdict
        ({**ok_validation, "validation": Jsonb({})}, passed),  # no verdict
        ({**ok_validation, "validation": Jsonb({"passed": None})}, passed),
        ({**ok_validation, "validation": Jsonb({"passed": "true"})}, passed),
        (
            {**ok_validation, "validation": Jsonb({"passed": True, "x": "y" * 70000})},
            "ck_fix_events_validation",
        ),
        # only a validation row carries one
        ({"validation": Jsonb({"passed": True})}, "ck_fix_events_validation_kind"),
        ({"changes": Jsonb({})}, "ck_fix_events_changes"),
        ({"report": Jsonb([])}, "ck_fix_events_report"),
        ({"issue_keys": []}, "ck_fix_events_issue_keys"),
        ({"issue_keys": ["Bad Key"]}, "ck_fix_events_issue_keys"),
        ({"issue_keys": [f"k{n}" for n in range(51)]}, "ck_fix_events_issue_keys"),
        ({"target_fields": [""]}, "ck_fix_events_target_fields"),
        ({"target_fields": []}, "ck_fix_events_target_fields"),
        ({"changed_paths": [""]}, "ck_fix_events_changed_paths"),
        (
            {"kind": "seller_edit", "reason_code": None, "version_id": v2},
            "ck_fix_events_seller_edit",
        ),
        ({"kind": "feedback", "reason_code": None}, "ck_fix_events_feedback"),
        ({"reason_code": "Rejected"}, "ck_fix_events_reason_code"),
        ({"note": ""}, "ck_fix_events_note"),
        ({"note": "x" * 1001}, "ck_fix_events_note"),
        ({"cost_usd": "-0.000001"}, "ck_fix_events_cost_usd"),
        ({"cost_usd": "NaN"}, "ck_fix_events_cost_usd"),
    ]
    for columns, constraint in bad:
        _refused(
            db,
            constraint,
            partial(f.fix_event, db, fl.tenant_id, fix, fl.listing_id, **columns),
        )


def test_fix_event_references_stay_in_the_tenant_and_the_listing(db: Conn) -> None:
    fl, _scan, v2, fix = _event_world(db)
    other_fl, _other_scan, other_v2, other_fix = _event_world(db)
    other_listing = f.listing(db, fl.tenant_id)
    for columns, fix_id, listing in (
        ({}, other_fix, fl.listing_id),  # another tenant's fix
        ({}, fix, other_fl.listing_id),  # another tenant's listing
        ({"version_id": other_v2}, fix, fl.listing_id),  # another listing's version
        ({"prior_approved_version_id": other_v2}, fix, fl.listing_id),
        ({"version_id": v2}, fix, other_listing),  # a version of another listing of the tenant
        ({}, fix, other_listing),  # another listing of the tenant than the fix's
    ):
        with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
            f.fix_event(db, fl.tenant_id, fix_id, listing, **columns)


def test_fix_event_read_roles_never_see_listing_text_or_seller_words(db: Conn) -> None:
    hidden = {"validation", "changes", "report", "note"}
    for role in ("app_ro", "app_platform_ro"):
        for column in _columns(db, "fix_events"):
            assert bool(
                scalar(
                    db,
                    "SELECT has_column_privilege(%s, 'fix_events', %s, 'SELECT')",
                    (role, column),
                )
            ) == (column not in hidden), (role, column)
    with as_role(db, "app_ro"):
        expect_sqlstate(db, "42501", "SELECT note FROM fix_events")
        db.execute("SELECT kind, passed FROM fix_events LIMIT 1")


# ---- marketplace_capabilities ----


def _capability(conn: Conn, **columns: Any) -> UUID:
    values: dict[str, Any] = {
        "marketplace": "amazon",
        "capability": "read_listing",
        "version": 1,
        "access": "yes",
        "status": "api_validated",
        "effective_from": "2026-12-08T00:00:00Z",
        "is_current": True,
        **columns,
    }
    return f.insert(conn, "marketplace_capabilities", **values)  # type: ignore[no-any-return]


def _clear_capabilities(conn: Conn) -> None:
    """The head database may hold the seed: these tests use their own rows (the guard refuses
    DELETE, so the seed is set aside for the test's transaction only)."""
    conn.execute("SET LOCAL session_replication_role = replica")
    conn.execute("DELETE FROM marketplace_capabilities")
    conn.execute("SET LOCAL session_replication_role = origin")


def test_capability_content_is_immutable_and_never_deleted(db: Conn) -> None:
    _clear_capabilities(db)
    row = _capability(db)
    for change in ("status = 'live_tested'", "fields = '{a}'", "version = 2"):
        expect_sqlstate(
            db,
            "GRD01",
            sql.SQL("UPDATE marketplace_capabilities SET {} WHERE id = %s").format(sql.SQL(change)),
            (row,),
        )
    db.execute("UPDATE marketplace_capabilities SET is_current = false WHERE id = %s", (row,))
    with as_migrator(db):
        db.execute("SELECT set_config('app.purge_tenant', %s, true)", (str(uuid4()),))
        expect_sqlstate(db, "GRD01", "DELETE FROM marketplace_capabilities WHERE id = %s", (row,))


def test_capability_rows_are_checked(db: Conn) -> None:
    _clear_capabilities(db)
    _capability(db)
    _capability(db, marketplace="nykaa", access="no", status="unsupported")
    _capability(db, capability="write", access="role_pending", status="unsupported")
    _capability(db, capability="reports", fields=["a", "b"], restrictions="x", rate_limit="1/s")
    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        _capability(db, version=2)  # one current row per key
    _capability(db, version=2, is_current=False)
    for bad in (
        {"access": "no", "status": "limited"},  # no access means unsupported
        {"marketplace": "ajio"},
        {"capability": "publish"},
        {"version": 0},
        {"access": "maybe"},
        {"status": "tested"},
        {"fields": [None]},
        {"fields": [str(n) for n in range(201)]},
        {"restrictions": ""},
        {"rate_limit": "x" * 201},
    ):
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            _capability(db, **{"capability": "catalog_search", **bad})


def test_app_roles_only_read_capabilities(db: Conn) -> None:
    for role in ("app_rw", "app_ro", "app_platform_ro"):
        assert scalar(
            db, "SELECT has_table_privilege(%s, 'marketplace_capabilities', 'SELECT')", (role,)
        )
        for privilege in ("INSERT", "UPDATE", "DELETE", "TRUNCATE"):
            assert not scalar(
                db,
                "SELECT has_table_privilege(%s, 'marketplace_capabilities', %s)",
                (role, privilege),
            ), (role, privilege)
    assert scalar(db, "SELECT audit_allowlist('marketplace_capabilities')") == ["is_current"]


# ---- batch_items ----


def _item_world(db: Conn) -> tuple[Any, UUID]:
    side = seed_tenant(db)
    return side, f.batch(db, side.tenant_id, kind="generate", created_by_user_id=side.user_id)


def test_batch_item_rows_are_checked(db: Conn) -> None:
    side, batch = _item_world(db)
    done = "now()"
    good: list[dict[str, Any]] = [
        {},
        {"state": "drafting", "attempts": 1, "job_run_id": uuid4()},
        {"state": "drafted", "attempts": 1, "finished_at": done, "cost_usd": "0.0021"},
        {"state": "skipped", "skip_reason": "no_category", "finished_at": done},
        {
            "state": "failed",
            "error_code": "GENERATION_FAILED",
            "retryable": False,
            "message": "The model did not answer.",
            "attempts": 9,
            "finished_at": done,
        },
        {"attempts": 2, "next_attempt_at": done, "error_code": "RATE_LIMITED", "retryable": True},
    ]
    for columns in good:
        f.batch_item(db, side.tenant_id, batch, f.product(db, side.tenant_id), **columns)
    skipped = "ck_batch_items_skipped"
    finished = "ck_batch_items_finished_at"
    bad: list[tuple[dict[str, Any], str]] = [
        ({"state": "running"}, "ck_batch_items_state"),
        ({"position": -1}, "ck_batch_items_position"),
        ({"position": 20000}, "ck_batch_items_position"),
        ({"state": "skipped", "finished_at": done}, skipped),
        ({"skip_reason": "no_category"}, skipped),
        (
            {"state": "skipped", "skip_reason": "No Category", "finished_at": done},
            "ck_batch_items_skip_reason",
        ),
        ({"state": "failed", "finished_at": done}, "ck_batch_items_failed"),
        ({"error_code": "bad_code"}, "ck_batch_items_error_code"),
        ({"retryable": True}, "ck_batch_items_retryable"),
        ({"message": ""}, "ck_batch_items_message"),
        ({"attempts": -1}, "ck_batch_items_attempts"),
        ({"state": "drafting"}, "ck_batch_items_drafting"),
        (
            {"state": "drafted", "attempts": 1, "next_attempt_at": done, "finished_at": done},
            "ck_batch_items_next_attempt_at",
        ),
        ({"state": "drafted", "attempts": 1}, finished),
        ({"finished_at": done}, finished),
        ({"cost_usd": "-1"}, "ck_batch_items_cost_usd"),
    ]
    for columns, constraint in bad:
        _refused(
            db,
            constraint,
            partial(
                f.batch_item, db, side.tenant_id, batch, f.product(db, side.tenant_id), **columns
            ),
        )


def test_batch_item_insert_is_idempotent(db: Conn) -> None:
    side, batch = _item_world(db)
    f.batch_item(db, side.tenant_id, batch, side.product_id, position=0)
    inserted = db.execute(
        "INSERT INTO batch_items (tenant_id, batch_id, position, product_id, marketplace) "
        "VALUES (%s, %s, 1, %s, 'amazon') ON CONFLICT DO NOTHING",
        (side.tenant_id, batch, side.product_id),
    )
    assert inserted.rowcount == 0
    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        f.batch_item(db, side.tenant_id, batch, f.product(db, side.tenant_id), position=0)
    f.batch_item(db, side.tenant_id, batch, side.product_id, position=1, marketplace="flipkart")


def test_batch_item_references_stay_in_the_tenant(db: Conn) -> None:
    side, batch = _item_world(db)
    other, other_batch = _item_world(db)
    for batch_id, product, columns in (
        (other_batch, side.product_id, {}),
        (batch, other.product_id, {}),
        (batch, side.product_id, {"listing_id": other.listing_id}),
    ):
        with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
            f.batch_item(db, side.tenant_id, batch_id, product, **columns)


def test_listing_delete_clears_the_item_listing(db: Conn) -> None:
    side, batch = _item_world(db)
    listing = f.listing(db, side.tenant_id, side.product_id, marketplace="flipkart")
    item = f.batch_item(db, side.tenant_id, batch, side.product_id, listing_id=listing)
    db.execute("DELETE FROM listings WHERE id = %s", (listing,))
    row = db.execute(
        "SELECT listing_id, tenant_id FROM batch_items WHERE id = %s", (item,)
    ).fetchone()
    assert row == (None, side.tenant_id)


def test_batch_item_grants(db: Conn) -> None:
    side, batch = _item_world(db)
    item = f.batch_item(db, side.tenant_id, batch, side.product_id)
    with as_app_rw(db, side.tenant_id):
        db.execute(
            "UPDATE batch_items SET state = 'drafting', attempts = 1, job_run_id = %s "
            "WHERE id = %s",
            (uuid4(), item),
        )
        expect_sqlstate(
            db, "42501", "UPDATE batch_items SET product_id = %s WHERE id = %s", (uuid4(), item)
        )
        expect_sqlstate(db, "42501", "DELETE FROM batch_items WHERE id = %s", (item,))
    for role in ("app_ro", "app_platform_ro"):
        assert not scalar(
            db, "SELECT has_column_privilege(%s, 'batch_items', 'message', 'SELECT')", (role,)
        )
        assert scalar(
            db, "SELECT has_column_privilege(%s, 'batch_items', 'state', 'SELECT')", (role,)
        )


# ---- purges ----


def test_purge_tenant_order_takes_the_new_tables_first(db: Conn) -> None:
    order = list(scalar(db, "SELECT purge_tenant_order()"))
    assert order.index("fix_events") < order.index("optimization_versions")
    for table in ("batches", "listings", "products"):
        assert order.index("batch_items") < order.index(table), table


def test_account_purge_deletes_and_counts_fix_events(db: Conn) -> None:
    fl, scan, v2 = _fix_world(db)
    fix = f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
    f.fix_event(db, fl.tenant_id, fix, fl.listing_id)
    f.fix_event(
        db,
        fl.tenant_id,
        fix,
        fl.listing_id,
        kind="seller_edit",
        reason_code=None,
        version_id=v2,
        changed_paths=["content.title"],
    )
    batch = f.batch(db, fl.tenant_id, kind="generate")
    item = f.batch_item(db, fl.tenant_id, batch, fl.product_id, listing_id=fl.listing_id)
    # a fix event of another account's listing stays
    kept_listing = f.listing(db, fl.tenant_id, fl.product_id, marketplace="flipkart")
    kept_version = f.version(db, fl.tenant_id, kept_listing, generated_by_user_id=fl.operator)
    kept_scan = f.health_scan(
        db, fl.tenant_id, listing_id=kept_listing, listing_version_id=kept_version
    )
    kept = f.optimization_version(db, fl.tenant_id, kept_listing, kept_version, kept_scan)
    # a fix of another account's listing whose before-scan is a doomed scan goes, events first
    cross_listing = f.listing(db, fl.tenant_id, f.product(db, fl.tenant_id), marketplace="flipkart")
    cross_version = f.version(db, fl.tenant_id, cross_listing, generated_by_user_id=fl.operator)
    cross = f.optimization_version(db, fl.tenant_id, cross_listing, cross_version, scan)
    with as_migrator(db):
        result = scalar(
            db,
            "SELECT purge_marketplace_account(%s, %s, force => true)",
            (fl.tenant_id, fl.account_id),
        )
    # the log wrote one state event per fix: 1 + 2 events of the doomed fix, 1 of the cross fix
    assert result["row_counts"]["fix_events"] == 4
    assert result["row_counts"]["optimization_versions"] == 2
    assert not scalar(db, "SELECT count(*) FROM fix_events WHERE fix_id = %s", (cross,))
    assert scalar(db, "SELECT count(*) FROM fix_events WHERE fix_id = %s", (kept,)) == 1
    assert scalar(db, "SELECT listing_id FROM batch_items WHERE id = %s", (item,)) is None


# ---- the `capabilities load` loader (0046 seed) ----


def test_capabilities_load_is_idempotent_and_versions_a_change(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    import asyncio

    from app.db.platform_loads import load_capabilities, load_capability_file
    from mkos_schemas.marketplace_config import CapabilityRow
    from sqlalchemy.ext.asyncio import create_async_engine

    command.upgrade(alembic_env(None), REVISION)
    entries = load_capability_file()

    def run(load: list[Any]) -> tuple[int, int]:
        async def go() -> tuple[int, int]:
            engine = create_async_engine(scratch_db.url)
            try:
                counts = await load_capabilities(engine, load)
            finally:
                await engine.dispose()
            return counts.inserted, counts.unchanged

        return asyncio.run(go())

    assert run(entries) == (45, 0)
    assert run(entries) == (0, 45)
    amazon = next(e for e in entries if e.marketplace == "amazon")
    changed = [
        r if r.capability != "reports" else CapabilityRow(**{**r.model_dump(), "status": "limited"})
        for r in amazon.capabilities
    ]
    edited = [
        amazon.model_copy(update={"capabilities": changed}) if e is amazon else e for e in entries
    ]
    assert run(edited) == (1, 44)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT version, status, is_current FROM marketplace_capabilities "
            "WHERE marketplace = 'amazon' AND capability = 'reports' ORDER BY version"
        ).fetchall()
        assert rows == [(1, "api_validated", False), (2, "limited", True)]
        assert (
            scalar(
                conn,
                "SELECT count(*) FROM audit_log WHERE entity_type = 'marketplace_capabilities'",
            )
            == 46
        )
    # back to the first content: a third version, never a reuse of v1
    assert run(entries) == (1, 44)
