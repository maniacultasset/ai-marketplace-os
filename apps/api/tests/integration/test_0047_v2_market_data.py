"""Revision 0047_v2_market_data (V2 Week 2; DATABASE.md Appendix D): the chain,
the round trip (the purge bodies back to 0046's), the reruns (A1a or A1b held by a lock, an
INVALID event index, B failing at its FK tail), the downgrade refusals, every constraint
validated at head, the acknowledged pair CHECK and membership FK, the keyword-set shape CHECKs,
keys, append-only guard, grants and RLS, and the old image's writes on the new schema."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import ScratchDb, expect_sqlstate, sync_dictionary_on
from .integrity_support import as_app_rw, as_migrator, scalar, set_gucs
from .ops_support import seed_tenant

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

Conn = psycopg.Connection[tuple[Any, ...]]
MakeConfig = Callable[[Path | None], Config]

PREVIOUS = "0049_v2_unknown_scan_refresh"
REVISION = "0047_v2_market_data"
TABLE = "listing_keyword_sets"
EVENT_INDEX = "ix_listing_snapshots_account_created"
ACK_CHECK = "ck_listing_issues_acknowledged"
ACK_FK = "fk_listing_issues_acknowledged_by_user_id"
ACK_COLUMNS = {"acknowledged_at", "acknowledged_by_user_id"}
FUNCTIONS = (
    "public.purge_tenant_order()",
    "public.purge_marketplace_account(uuid, uuid, boolean)",
)
RESOLVE = (
    "UPDATE listing_issues SET status = 'resolved', resolution = 'human_edit', "
    "resolved_at = now() WHERE id = %s"
)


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


def _constraint_count(conn: Conn, name: str) -> int:
    return int(scalar(conn, "SELECT count(*) FROM pg_constraint WHERE conname = %s", (name,)))


def _shape(conn: Conn) -> dict[str, Any]:
    """What 0047 changes, read from the catalog."""
    shape: dict[str, Any] = {
        "tables": _tables(conn),
        "listing_issues": _columns(conn, "listing_issues"),
        "index": scalar(conn, "SELECT to_regclass(%s)::text", (f"public.{EVENT_INDEX}",)),
        "check": _constraint_count(conn, ACK_CHECK),
        "fk": _constraint_count(conn, ACK_FK),
    }
    for function in FUNCTIONS:
        shape[function] = scalar(
            conn, "SELECT md5(pg_get_functiondef(%s::regprocedure))", (function,)
        )
    return shape


def _version(conn: Conn) -> str:
    return str(scalar(conn, "SELECT version_num FROM alembic_version"))


def _module() -> Any:
    from app.db.migrations import alembic_config

    revision = ScriptDirectory.from_config(alembic_config()).get_revision(REVISION)
    assert revision is not None
    return revision.module


# ---- the chain, the round trip, the reruns ----


def test_chained_on_0049() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    # the Week 3 0048_v2_category_registry sits on top (`test_0048_v2_category_registry.py`)
    assert len(script.get_heads()) == 1
    assert REVISION in {r.revision for r in script.walk_revisions()}
    rev = script.get_revision(REVISION)
    assert rev is not None and rev.down_revision == PREVIOUS


def test_upgrade_downgrade_upgrade(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        before = _shape(conn)
        order_before = list(scalar(conn, "SELECT purge_tenant_order()"))
    assert TABLE not in before["tables"] and before["index"] is None
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        after = _shape(conn)
        assert after["tables"] == before["tables"] | {TABLE}
        assert after["listing_issues"] == before["listing_issues"] | ACK_COLUMNS
        assert after["index"] == EVENT_INDEX
        assert (after["check"], after["fk"]) == (1, 1)
        order = list(scalar(conn, "SELECT purge_tenant_order()"))
        assert [t for t in order if t != TABLE] == order_before
        assert scalar(conn, "SELECT relforcerowsecurity FROM pg_class WHERE relname = %s", (TABLE,))
    command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        # guard-must-fail: a down file restating an older (0042) body differs here
        assert _shape(conn) == before
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == after
    # `alembic check` compares at head; the Week 3 0048 sits on top and the ORM mirrors both
    command.upgrade(cfg, "head")
    command.check(cfg)  # the ORM mirrors the table, the two columns, the FK and the index


def test_rerun_after_a_lock_timeout_in_a1a(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    """`listing_issues` held past 5 s: A1a stops (lock_timeout), the stamp stays 0046, and a
    rerun reaches head."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq) as blocker:
        blocker.execute("LOCK TABLE listing_issues IN SHARE MODE")
        with pytest.raises(Exception, match="lock timeout"):
            command.upgrade(cfg, REVISION)
        blocker.rollback()
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == PREVIOUS
        assert not ACK_COLUMNS & _columns(conn, "listing_issues")
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION


def test_a1b_waits_on_memberships_while_listing_issues_reads_go_on(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    """`tenant_memberships` held past 5 s: A1a has committed the columns, A1b's FK times out,
    and while it waits a reader of `listing_issues` is never blocked (no ACCESS EXCLUSIVE). The
    read runs only once `pg_locks` shows the migrator waiting on `tenant_memberships` while it
    holds SHARE ROW EXCLUSIVE (never ACCESS EXCLUSIVE) on `listing_issues`, so it cannot land in
    the gap between A1a and A1b. A rerun adds the FK once and reaches head."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    failure: list[BaseException] = []

    def upgrade() -> None:
        try:
            command.upgrade(cfg, REVISION)
        except BaseException as exc:
            failure.append(exc)

    with psycopg.connect(scratch_db.libpq) as blocker:
        blocker.execute("LOCK TABLE tenant_memberships IN EXCLUSIVE MODE")
        worker = threading.Thread(target=upgrade)
        worker.start()
        with psycopg.connect(scratch_db.libpq, autocommit=True) as reader:
            # A1b's wait lasts 5 s (its lock_timeout); the deadline only bounds a run where it
            # never starts (the migration's start-up takes a moment)
            deadline = time.monotonic() + 20
            waiter = None
            while waiter is None and time.monotonic() < deadline and worker.is_alive():
                # pg_locks spans the cluster, and scratch databases can share relation OIDs
                found = reader.execute(
                    "SELECT pid FROM pg_locks WHERE locktype = 'relation'"
                    " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                    " AND relation = 'public.tenant_memberships'::regclass"
                    " AND NOT granted AND pid <> %s LIMIT 1",
                    (blocker.info.backend_pid,),
                ).fetchone()
                waiter = None if found is None else found[0]
                if waiter is None:
                    time.sleep(0.02)
            assert waiter is not None, "A1b never waited on tenant_memberships"
            held = reader.execute(
                "SELECT mode FROM pg_locks WHERE pid = %s AND granted AND locktype = 'relation'"
                " AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"
                " AND relation = 'public.listing_issues'::regclass",
                (waiter,),
            ).fetchall()
            modes = {str(r[0]) for r in held}
            assert "ShareRowExclusiveLock" in modes, modes
            assert "AccessExclusiveLock" not in modes, modes
            assert _columns(reader, "listing_issues") >= ACK_COLUMNS  # A1a committed
            reader.execute("SET statement_timeout = '1s'")
            assert scalar(reader, "SELECT count(*) FROM listing_issues") is not None
            # still inside A1b's wait: the read did not slip in after it gave up
            assert scalar(
                reader,
                "SELECT count(*) FROM pg_locks WHERE pid = %s AND NOT granted",
                (waiter,),
            )
        worker.join(timeout=30)
        blocker.rollback()
    assert failure and "lock timeout" in str(failure[0])
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == PREVIOUS
        assert _constraint_count(conn, ACK_FK) == 0
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert _constraint_count(conn, ACK_FK) == 1


def test_rerun_validates_a_leftover_not_valid_fk(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    """A1a and A1b run by hand (as if the migration died before A2): the rerun skips the FK it
    finds and validates it."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    module = _module()
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        for statement in module._a1_statements() + module._a1b_statements():
            conn.execute(statement)
        assert not scalar(
            conn, "SELECT convalidated FROM pg_constraint WHERE conname = %s", (ACK_FK,)
        )
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _constraint_count(conn, ACK_FK) == 1
        assert scalar(conn, "SELECT convalidated FROM pg_constraint WHERE conname = %s", (ACK_FK,))


def test_rerun_rebuilds_an_invalid_event_index(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        conn.execute(
            f"CREATE INDEX {EVENT_INDEX} ON public.listing_snapshots "
            "(tenant_id, marketplace_account_id, created_at)"
        )
        stale = scalar(conn, "SELECT %s::regclass::oid", (f"public.{EVENT_INDEX}",))
        conn.execute(
            "UPDATE pg_index SET indisvalid = false, indisready = false "
            "WHERE indexrelid = %s::regclass",
            (f"public.{EVENT_INDEX}",),
        )
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert scalar(conn, "SELECT %s::regclass::oid", (f"public.{EVENT_INDEX}",)) != stale
        assert scalar(
            conn,
            "SELECT indisvalid AND indisready FROM pg_index WHERE indexrelid = %s::regclass",
            (f"public.{EVENT_INDEX}",),
        )


def test_rerun_after_b_fails_at_its_fk_tail(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    """`health_scans` held: B's last FK (step 04) times out, the transaction rolls back (no
    table, 0046's purge bodies), A stays, and a rerun reaches head with each A column once."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        bodies = {fn: _shape(conn)[fn] for fn in FUNCTIONS}
    with psycopg.connect(scratch_db.libpq) as blocker:
        blocker.execute("LOCK TABLE health_scans IN SHARE MODE")
        with pytest.raises(Exception, match="lock timeout"):
            command.upgrade(cfg, REVISION)
        blocker.rollback()
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == PREVIOUS
        assert TABLE not in _tables(conn)
        assert {fn: _shape(conn)[fn] for fn in FUNCTIONS} == bodies
        assert _columns(conn, "listing_issues") >= ACK_COLUMNS
        assert scalar(conn, "SELECT to_regclass(%s)::text", (f"public.{EVENT_INDEX}",))
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert (_constraint_count(conn, ACK_CHECK), _constraint_count(conn, ACK_FK)) == (1, 1)


def test_every_0047_constraint_and_index_is_valid(db: Conn) -> None:
    rows = db.execute(
        "SELECT conname FROM pg_constraint WHERE NOT convalidated AND (conname = ANY (%s) "
        "OR conrelid = 'public.listing_keyword_sets'::regclass)",
        ([ACK_CHECK, ACK_FK],),
    ).fetchall()
    assert rows == []
    assert scalar(
        db,
        "SELECT indisvalid AND indisready FROM pg_index WHERE indexrelid = %s::regclass",
        (f"public.{EVENT_INDEX}",),
    )
    # the keyword-set indexes: the latest set, and the referencing side of the snapshot and both
    # version FKs (the purges delete snapshots and versions)
    indexes = db.execute(
        "SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass",
        (f"public.{TABLE}",),
    ).fetchall()
    assert {str(r[0]) for r in indexes} == {
        "pk_listing_keyword_sets",
        "uq_listing_keyword_sets_tenant_id_id",
        "uq_listing_keyword_sets_scan_id",
        "ix_listing_keyword_sets_listing",
        "ix_listing_keyword_sets_snapshot",
        "ix_listing_keyword_sets_version",
    }


# ---- the downgrade refusals ----


def _keyword_set(conn: Conn) -> Callable[[Conn], None]:
    side = seed_tenant(conn)
    row = f.listing_keyword_set(conn, side.tenant_id, side.listing_id, side.version_id)

    def undo(c: Conn) -> None:
        # the append-only guard lets the migrator delete under a purge of the row's tenant
        with as_migrator(c):
            c.execute("SELECT set_config('app.purge_tenant', %s, false)", (str(side.tenant_id),))
            c.execute("DELETE FROM listing_keyword_sets WHERE id = %s", (row,))
            c.execute("SELECT set_config('app.purge_tenant', '', false)")

    return undo


def _acknowledged(conn: Conn) -> Callable[[Conn], None]:
    side = seed_tenant(conn)
    issue = f.listing_issue(
        conn,
        side.tenant_id,
        side.listing_id,
        acknowledged_at="2026-12-09T10:00:00Z",
        acknowledged_by_user_id=side.user_id,
    )

    def undo(c: Conn) -> None:
        c.execute(
            "UPDATE listing_issues SET acknowledged_at = NULL, acknowledged_by_user_id = NULL "
            "WHERE id = %s",
            (issue,),
        )

    return undo


@pytest.mark.parametrize("make", [_keyword_set, _acknowledged], ids=["keyword_set", "ack"])
def test_downgrade_refuses_and_changes_nothing(
    alembic_env: MakeConfig, scratch_db: ScratchDb, make: Callable[[Conn], Callable[[Conn], None]]
) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, REVISION)
    sync_dictionary_on(scratch_db.url)  # the facts guard reads it when the product is written
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        undo = make(conn)
        before = _shape(conn)
    with pytest.raises(Exception, match="0047 downgrade refused"):
        command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert _shape(conn) == before
        undo(conn)
    command.downgrade(cfg, PREVIOUS)
    command.upgrade(cfg, "head")


# ---- listing_issues: acknowledged ----


def test_acknowledged_is_both_or_neither(db: Conn) -> None:
    side = seed_tenant(db)
    issue = f.listing_issue(db, side.tenant_id, side.listing_id, source="monitor")
    for assignment, params in (
        ("acknowledged_at = now()", ()),
        ("acknowledged_by_user_id = %s", (side.user_id,)),
    ):
        expect_sqlstate(
            db,
            "23514",
            f"UPDATE listing_issues SET {assignment} WHERE id = %s",  # noqa: S608
            (*params, issue),
            constraint=ACK_CHECK,
        )
    with as_app_rw(db, side.tenant_id):
        db.execute(
            "UPDATE listing_issues SET acknowledged_at = now(), acknowledged_by_user_id = %s "
            "WHERE id = %s",
            (side.user_id, issue),
        )
    assert scalar(db, "SELECT status FROM listing_issues WHERE id = %s", (issue,)) == "open"


def test_acknowledged_by_must_be_a_member(db: Conn) -> None:
    side, other = seed_tenant(db), seed_tenant(db)
    issue = f.listing_issue(db, side.tenant_id, side.listing_id, source="monitor")
    for stranger in (other.user_id, f.user(db)):
        expect_sqlstate(
            db,
            "23503",
            "UPDATE listing_issues SET acknowledged_at = now(), acknowledged_by_user_id = %s "
            "WHERE id = %s",
            (stranger, issue),
            constraint=ACK_FK,
        )


def test_a_closed_issue_cannot_be_acknowledged(db: Conn) -> None:
    side = seed_tenant(db)
    issue = f.listing_issue(db, side.tenant_id, side.listing_id, source="monitor")
    db.execute(RESOLVE, (issue,))
    expect_sqlstate(
        db,
        "GRD01",
        "UPDATE listing_issues SET acknowledged_at = now(), acknowledged_by_user_id = %s "
        "WHERE id = %s",
        (side.user_id, issue),
    )


def test_old_image_writes_issues_and_snapshots_unchanged(db: Conn) -> None:
    """The old image never names the new columns: its issue insert, dedupe, resolve and its
    snapshot insert work as before, and every new value stays NULL."""
    side = seed_tenant(db)
    with as_app_rw(db, side.tenant_id):
        issue = f.listing_issue(db, side.tenant_id, side.listing_id)
        db.execute(
            "UPDATE listing_issues SET occurrences = occurrences + 1, last_seen_at = now() "
            "WHERE id = %s",
            (issue,),
        )
        db.execute(RESOLVE, (issue,))
        snapshot = f.listing_snapshot(
            db, side.tenant_id, side.account_id, listing_id=side.listing_id
        )
    row = db.execute(
        "SELECT status, acknowledged_at, acknowledged_by_user_id FROM listing_issues "
        "WHERE id = %s",
        (issue,),
    ).fetchone()
    assert row == ("resolved", None, None)
    assert (
        scalar(db, "SELECT field_digests FROM listing_snapshots WHERE id = %s", (snapshot,)) is None
    )


# ---- listing_keyword_sets ----


def _incompressible(kib: int) -> str:
    return "".join(uuid4().hex for _ in range(kib * 1024 // 32))


def _scan(db: Conn, tenant: UUID, listing: UUID, version: UUID) -> UUID:
    return f.health_scan(db, tenant, listing_id=listing, listing_version_id=version)


def test_insert_and_read_as_app_rw(db: Conn) -> None:
    side = seed_tenant(db)
    scan = _scan(db, side.tenant_id, side.listing_id, side.version_id)
    with as_app_rw(db, side.tenant_id):
        row = f.listing_keyword_set(
            db, side.tenant_id, side.listing_id, side.version_id, scan_id=scan
        )
        assert scalar(
            db, "SELECT listing_version_id FROM listing_keyword_sets WHERE id = %s", (row,)
        ) == (side.version_id)


def test_keyword_set_shape_checks(db: Conn) -> None:
    side = seed_tenant(db)
    for bad in (
        {"clusters": Jsonb({})},
        {"clusters": Jsonb([{"kind": "primary", "terms": []}] * 6)},
        {"clusters": Jsonb([{"x": _incompressible(300)}])},
        {"coverage": Jsonb("x")},
        {"coverage": Jsonb([{"kind": "primary", "covered_in": []}] * 6)},
        {"engine_version": ""},
    ):
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            f.listing_keyword_set(db, side.tenant_id, side.listing_id, side.version_id, **bad)
    # an empty set is allowed; one set per scan; a version and a snapshot together are accepted
    scan = _scan(db, side.tenant_id, side.listing_id, side.version_id)
    snapshot = f.listing_snapshot(db, side.tenant_id, side.account_id, listing_id=side.listing_id)
    f.listing_keyword_set(
        db, side.tenant_id, side.listing_id, side.version_id, scan_id=scan,
        snapshot_id=snapshot, clusters=Jsonb([]), coverage=Jsonb([]),
    )  # fmt: skip
    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        f.listing_keyword_set(db, side.tenant_id, side.listing_id, side.version_id, scan_id=scan)
    with pytest.raises(psycopg.errors.NotNullViolation), db.transaction():
        f.listing_keyword_set(
            db, side.tenant_id, side.listing_id, None, scan_id=scan  # type: ignore[arg-type]
        )


KEYWORD_SET_FKS = (
    "fk_listing_keyword_sets_tenant_id_tenants",
    "fk_listing_keyword_sets_listing_id",
    "fk_listing_keyword_sets_listing_version_id",
    "fk_listing_keyword_sets_listing_id_listing_version_id",
    "fk_listing_keyword_sets_snapshot_id",
    "fk_listing_keyword_sets_scan_id",
)


def _refused_by(db: Conn, keep: str, build: Callable[[], Any]) -> None:
    """Run `build()` in a savepoint with every other keyword-set FK dropped, and assert the
    insert fails on `keep` itself. The savepoint rolls the drops back, so each case pins one FK
    by name: a missing FK fails its case even when another FK would refuse the same row."""
    try:
        with db.transaction():
            for name in KEYWORD_SET_FKS:
                if name != keep:
                    db.execute(f"ALTER TABLE public.{TABLE} DROP CONSTRAINT {name}")
            build()
    except psycopg.errors.ForeignKeyViolation as error:
        assert error.diag.constraint_name == keep, error.diag.constraint_name
        return
    raise AssertionError(f"wanted a ForeignKeyViolation on {keep}, the insert succeeded")


def test_keys_are_tenant_and_listing_bound(db: Conn) -> None:
    rows = db.execute(
        "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass AND contype = 'f'",
        (f"public.{TABLE}",),
    ).fetchall()
    assert {str(r[0]) for r in rows} == set(KEYWORD_SET_FKS)
    mine, theirs = seed_tenant(db), seed_tenant(db)
    # a valid scan of my own listing, so the scan insert itself never fails first
    scan = _scan(db, mine.tenant_id, mine.listing_id, mine.version_id)
    # with every FK in place, a set naming their listing is refused by a keyword-set FK
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as refused, db.transaction():
        f.listing_keyword_set(
            db, mine.tenant_id, theirs.listing_id, theirs.version_id, scan_id=scan
        )
    assert str(refused.value.diag.constraint_name).startswith("fk_listing_keyword_sets_")
    # each FK on its own: another tenant's listing (with its own version, so the pair is valid)
    _refused_by(
        db,
        "fk_listing_keyword_sets_listing_id",
        lambda: f.listing_keyword_set(
            db, mine.tenant_id, theirs.listing_id, theirs.version_id, scan_id=scan
        ),
    )
    # another tenant's version on my listing
    _refused_by(
        db,
        "fk_listing_keyword_sets_listing_version_id",
        lambda: f.listing_keyword_set(
            db, mine.tenant_id, mine.listing_id, theirs.version_id, scan_id=scan
        ),
    )
    # my own version, but of another of my listings: the version must be the set's listing's
    other = f.listing(db, mine.tenant_id, marketplace_account_id=mine.account_id)
    _refused_by(
        db,
        "fk_listing_keyword_sets_listing_id_listing_version_id",
        lambda: f.listing_keyword_set(db, mine.tenant_id, other, mine.version_id, scan_id=scan),
    )
    # another tenant's snapshot or scan
    their_snapshot = f.listing_snapshot(db, theirs.tenant_id, theirs.account_id)
    _refused_by(
        db,
        "fk_listing_keyword_sets_snapshot_id",
        lambda: f.listing_keyword_set(
            db,
            mine.tenant_id,
            mine.listing_id,
            mine.version_id,
            scan_id=scan,
            snapshot_id=their_snapshot,
        ),
    )
    their_scan = _scan(db, theirs.tenant_id, theirs.listing_id, theirs.version_id)
    _refused_by(
        db,
        "fk_listing_keyword_sets_scan_id",
        lambda: f.listing_keyword_set(
            db, mine.tenant_id, mine.listing_id, mine.version_id, scan_id=their_scan
        ),
    )
    # a tenant that does not exist
    _refused_by(
        db,
        "fk_listing_keyword_sets_tenant_id_tenants",
        lambda: f.listing_keyword_set(db, uuid4(), mine.listing_id, mine.version_id, scan_id=scan),
    )


def test_keyword_sets_are_append_only(db: Conn) -> None:
    side = seed_tenant(db)
    row = f.listing_keyword_set(db, side.tenant_id, side.listing_id, side.version_id)
    with as_app_rw(db, side.tenant_id):
        expect_sqlstate(
            db, "42501", "UPDATE listing_keyword_sets SET engine_version = 'x' WHERE id = %s",
            (row,),
        )  # fmt: skip
        expect_sqlstate(db, "42501", "DELETE FROM listing_keyword_sets WHERE id = %s", (row,))
    with as_migrator(db):
        set_gucs(db, purge_tenant=None)
        expect_sqlstate(
            db, "GRD01", "UPDATE listing_keyword_sets SET engine_version = 'x' WHERE id = %s",
            (row,),
        )  # fmt: skip
        expect_sqlstate(db, "GRD01", "DELETE FROM listing_keyword_sets WHERE id = %s", (row,))
        expect_sqlstate(db, "GRD01", "TRUNCATE listing_keyword_sets")
        # a purge of the row's tenant may delete it
        set_gucs(db, purge_tenant=side.tenant_id)
        db.execute("DELETE FROM listing_keyword_sets WHERE id = %s", (row,))
    assert scalar(db, "SELECT count(*) FROM listing_keyword_sets WHERE id = %s", (row,)) == 0


def test_read_roles_never_see_the_engine_text(db: Conn) -> None:
    for role in ("app_ro", "app_platform_ro"):
        for column in ("clusters", "coverage"):
            assert not scalar(
                db, "SELECT has_column_privilege(%s, %s, %s, 'SELECT')", (role, TABLE, column)
            ), (role, column)
        for column in ("engine_version", "scan_id", "snapshot_id", "listing_version_id"):
            assert scalar(
                db, "SELECT has_column_privilege(%s, %s, %s, 'SELECT')", (role, TABLE, column)
            ), (role, column)


def test_rls_hides_another_tenants_sets(db: Conn) -> None:
    mine, theirs = seed_tenant(db), seed_tenant(db)
    f.listing_keyword_set(db, theirs.tenant_id, theirs.listing_id, theirs.version_id)
    with as_app_rw(db, mine.tenant_id):
        assert scalar(db, "SELECT count(*) FROM listing_keyword_sets") == 0
        expect_sqlstate(
            db,
            "42501",
            "INSERT INTO listing_keyword_sets (tenant_id, listing_id, scan_id, "
            "listing_version_id, engine_version) VALUES (%s, %s, %s, %s, 'x')",
            (theirs.tenant_id, theirs.listing_id, uuid4(), theirs.version_id),
        )


def test_tenant_purge_order_puts_sets_before_their_parents(db: Conn) -> None:
    order = list(scalar(db, "SELECT purge_tenant_order()"))
    for parent in ("health_scans", "listing_snapshots", "listing_versions", "listings"):
        assert order.index(TABLE) < order.index(parent), parent
    assert order[:2] == ["photo_links", "image_candidates"]
