"""Revision 0042_v2_listing_health (V2 Week 1 M1-03; v2-0 CODE-PLAN T8-T14): the single head, the
platform definition tables and their guard, the five tenant tables (append-only scans and
results), the purge orders, the widened vocabulary CHECKs and queue trigger, the budget indexes,
and the round trip."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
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

from .conftest import ScratchDb, expect_sqlstate
from .integrity_support import as_app_rw, as_migrator, scalar

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

Conn = psycopg.Connection[tuple[Any, ...]]
MakeConfig = Callable[[Path | None], Config]

PREVIOUS = "0041_category_suggestion_flags"
REVISION = "0042_v2_listing_health"
EFFECTIVE = "2026-12-07T00:00:00+05:30"


@contextmanager
def as_role(conn: Conn, role: str) -> Iterator[Conn]:
    """`SET ROLE <role>` for the block (the caller logs in as a superuser)."""
    conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
    try:
        yield conn
    finally:
        conn.execute("RESET ROLE")


def test_chained_on_0041() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    assert len(script.get_heads()) == 1
    rev = script.get_revision(REVISION)
    assert rev is not None and rev.down_revision == PREVIOUS


# ---- T8: evaluation_dimensions, evaluation_checks (platform, versioned) ----


def _dimension(conn: Conn, **columns: Any) -> UUID:
    from . import factories as f

    values: dict[str, Any] = {
        "marketplace": "amazon",
        "category": f"cat_{uuid4().hex[:12]}",
        "checks_version": 1,
        "dimension": "T",
        "name": "Title",
        "weight": "15.4",
        "effective_from": EFFECTIVE,
        "is_current": True,
        **columns,
    }
    return f.insert(conn, "evaluation_dimensions", **values)  # type: ignore[no-any-return]


def _check(conn: Conn, dimension: UUID, **columns: Any) -> UUID:
    from . import factories as f

    row = conn.execute(
        "SELECT marketplace, category, checks_version, dimension FROM evaluation_dimensions "
        "WHERE id = %s",
        (dimension,),
    ).fetchone()
    assert row is not None
    marketplace, category, version, letter = row
    values: dict[str, Any] = {
        "marketplace": marketplace,
        "category": category,
        "checks_version": version,
        "check_id": f"{letter}01",
        "dimension": letter,
        "name": "Title length",
        "weight": "12.5",
        "check_type": "code",
        "hard_gate": False,
        "effective_from": EFFECTIVE,
        "is_current": True,
        **columns,
    }
    return f.insert(conn, "evaluation_checks", **values)  # type: ignore[no-any-return]


def test_definition_content_is_immutable_only_is_current_moves(db: Conn) -> None:
    dimension = _dimension(db)
    check = _check(db, dimension)
    for table, row in (("evaluation_dimensions", dimension), ("evaluation_checks", check)):
        name = sql.Identifier(table)
        for change in ("name = 'Other'", "weight = 1", "created_at = now() - interval '1 day'"):
            expect_sqlstate(
                db,
                "GRD01",
                sql.SQL("UPDATE {} SET {} WHERE id = %s").format(name, sql.SQL(change)),
                (row,),
            )
        db.execute(sql.SQL("UPDATE {} SET is_current = false WHERE id = %s").format(name), (row,))
        flag = db.execute(
            sql.SQL("SELECT is_current FROM {} WHERE id = %s").format(name), (row,)
        ).fetchone()
        assert flag == (False,)


def test_definitions_are_never_deleted_even_by_the_migrator(db: Conn) -> None:
    dimension = _dimension(db)
    check = _check(db, dimension)
    with as_migrator(db):
        db.execute("SELECT set_config('app.purge_tenant', %s, true)", (str(uuid4()),))
        expect_sqlstate(db, "GRD01", "DELETE FROM evaluation_checks WHERE id = %s", (check,))
        expect_sqlstate(
            db, "GRD01", "DELETE FROM evaluation_dimensions WHERE id = %s", (dimension,)
        )


def test_app_roles_read_but_never_write_definitions(db: Conn) -> None:
    dimension = _dimension(db)
    with as_app_rw(db):
        assert scalar(db, "SELECT count(*) FROM evaluation_dimensions WHERE id = %s", (dimension,))
        expect_sqlstate(
            db,
            "42501",
            "INSERT INTO evaluation_dimensions (marketplace, category, checks_version, dimension, "
            "name, weight, effective_from, is_current) "
            "VALUES ('amazon', 'x', 1, 'S', 'Bullets', 10, now(), false)",
        )
        expect_sqlstate(
            db,
            "42501",
            "UPDATE evaluation_dimensions SET is_current = false WHERE id = %s",
            (dimension,),
        )
    for role in ("app_ro", "app_platform_ro"):
        for table in ("evaluation_dimensions", "evaluation_checks"):
            assert scalar(db, "SELECT has_table_privilege(%s, %s, 'SELECT')", (role, table))
            assert not scalar(db, "SELECT has_table_privilege(%s, %s, 'INSERT')", (role, table))


def test_check_rows_are_checked(db: Conn) -> None:
    dimension = _dimension(db)
    # the id's letter names its dimension
    expect_sqlstate(
        db,
        "23514",
        "INSERT INTO evaluation_checks (marketplace, category, checks_version, check_id, "
        "dimension, name, weight, check_type, hard_gate, effective_from, is_current) "
        "SELECT marketplace, category, checks_version, 'S01', dimension, 'n', 1, 'code', false, "
        "now(), false FROM evaluation_dimensions WHERE id = %s",
        (dimension,),
        constraint="ck_evaluation_checks_letter",
    )
    # a check never owns itself
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        _check(db, dimension, owner_check_id="T01")
    # images are V3: no I dimension, no I check
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        _dimension(db, dimension="I")
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        _check(db, dimension, check_id="I01")
    # the dimension must exist in the same marketplace, category and version
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        _check(db, dimension, checks_version=2)
    # an unknown check type, a blank route, a non-object rule
    for bad in (
        {"check_type": "model"},
        {"remediation_route": ""},
        {"severity_rule": Jsonb([1])},
    ):
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            _check(db, dimension, check_id="T02", **bad)
    _check(db, dimension, check_id="T07", owner_check_id="C03")


def test_one_current_row_per_key(db: Conn) -> None:
    dimension = _dimension(db)
    category = scalar(db, "SELECT category FROM evaluation_dimensions WHERE id = %s", (dimension,))
    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        _dimension(db, category=category, checks_version=2)
    _dimension(db, category=category, checks_version=2, is_current=False)
    _check(db, dimension)
    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        _check(db, dimension)


def test_dimension_weight_is_positive(db: Conn) -> None:
    for weight in ("0", "100.001", "NaN"):
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            _dimension(db, weight=weight)


def test_evaluation_checks_audit_allowlist(db: Conn) -> None:
    from app.repositories.audit import AUDITED_ENTITIES

    assert scalar(db, "SELECT audit_allowlist('evaluation_checks')") == ["is_current"]
    assert "evaluation_checks" in AUDITED_ENTITIES
    for entity in AUDITED_ENTITIES:
        db.execute("SELECT audit_allowlist(%s)", (entity,))


# ---- T9: listing_snapshots ----


def _big_json() -> dict[str, str]:
    """Over 1 MiB of incompressible text (a CHECK sees the value before TOAST compresses it)."""
    return {"blob": "".join(uuid4().hex for _ in range(34_000))}


def test_snapshot_insert_and_read_in_its_tenant(db: Conn) -> None:
    from . import factories as f
    from .ops_support import seed_tenant

    side = seed_tenant(db)
    with as_app_rw(db, side.tenant_id):
        snapshot = f.listing_snapshot(
            db, side.tenant_id, side.account_id, listing_id=side.listing_id
        )
        assert scalar(
            db, "SELECT listing_id FROM listing_snapshots WHERE id = %s", (snapshot,)
        ) == (side.listing_id)
        # append-only by grant (guard-must-fail: app_rw holds neither privilege)
        expect_sqlstate(
            db,
            "42501",
            "UPDATE listing_snapshots SET origin = 'monitor' WHERE id = %s",
            (snapshot,),
        )
        expect_sqlstate(db, "42501", "DELETE FROM listing_snapshots WHERE id = %s", (snapshot,))


def test_snapshot_refuses_another_tenants_account(db: Conn) -> None:
    from . import factories as f
    from .ops_support import seed_tenant

    mine, theirs = seed_tenant(db), seed_tenant(db)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.listing_snapshot(db, mine.tenant_id, theirs.account_id)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.listing_snapshot(db, mine.tenant_id, mine.account_id, listing_id=theirs.listing_id)
    # the row's marketplace is its account's
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.listing_snapshot(db, mine.tenant_id, mine.account_id, marketplace="flipkart")


@pytest.mark.parametrize(
    "bad",
    [
        {"content_digest": bytes(31)},
        {"suppressed": True},
        {"suppressed_signal": "listing_suppressed"},
        {"suppressed": True, "suppressed_signal": "hidden"},
        {"origin": "scan"},
        {"seller_sku": ""},
        {"issues": Jsonb({})},
        {"content": _big_json()},
        {"attributes": _big_json()},
        {"changes": _big_json()},
    ],
)
def test_snapshot_rows_are_checked(db: Conn, bad: dict[str, Any]) -> None:
    from . import factories as f
    from .ops_support import seed_tenant

    side = seed_tenant(db)
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.listing_snapshot(db, side.tenant_id, side.account_id, **bad)
    f.listing_snapshot(
        db,
        side.tenant_id,
        side.account_id,
        suppressed=True,
        suppressed_signal="buyable_not_discoverable",
    )


def test_snapshot_seller_text_hidden_from_read_roles(db: Conn) -> None:
    for role in ("app_ro", "app_platform_ro"):
        for column in ("attributes", "issues", "offers", "content", "changes"):
            assert not scalar(
                db,
                "SELECT has_column_privilege(%s, 'listing_snapshots', %s, 'SELECT')",
                (role, column),
            ), (role, column)
        assert scalar(
            db,
            "SELECT has_column_privilege(%s, 'listing_snapshots', 'seller_sku', 'SELECT')",
            (role,),
        )
    with as_role(db, "app_ro"):
        expect_sqlstate(db, "42501", "SELECT content FROM listing_snapshots")
        db.execute("SELECT seller_sku FROM listing_snapshots LIMIT 1")


# ---- T10: health_scans, health_check_results (append-only) ----

REPORT = {"band": "needs_work", "score": "71.5"}


def _scan_world(db: Conn) -> Any:
    from .ops_support import seed_tenant

    return seed_tenant(db)


def test_scan_targets_exactly_one_of_version_and_snapshot(db: Conn) -> None:
    from . import factories as f

    side = _scan_world(db)
    snapshot = f.listing_snapshot(db, side.tenant_id, side.account_id)
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.health_scan(
            db,
            side.tenant_id,
            listing_id=side.listing_id,
            listing_version_id=side.version_id,
            snapshot_id=snapshot,
        )
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.health_scan(db, side.tenant_id, listing_version_id=None, snapshot_id=None)
    # a draft scan names its listing; a snapshot scan names none
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.health_scan(db, side.tenant_id, listing_version_id=side.version_id)
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.health_scan(db, side.tenant_id, snapshot_id=snapshot, listing_id=side.listing_id)
    f.health_scan(db, side.tenant_id, snapshot_id=snapshot)
    f.health_scan(
        db, side.tenant_id, listing_id=side.listing_id, listing_version_id=side.version_id
    )


def test_scan_version_belongs_to_its_listing(db: Conn) -> None:
    from . import factories as f

    side = _scan_world(db)
    other_listing = f.listing(db, side.tenant_id)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.health_scan(
            db, side.tenant_id, listing_id=other_listing, listing_version_id=side.version_id
        )


def test_scan_refuses_another_tenants_rows(db: Conn) -> None:
    from . import factories as f

    mine, theirs = _scan_world(db), _scan_world(db)
    their_snapshot = f.listing_snapshot(db, theirs.tenant_id, theirs.account_id)
    their_scan = f.health_scan(db, theirs.tenant_id, snapshot_id=their_snapshot)
    # guard-must-fail: each composite FK keeps the scan in its tenant
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.health_scan(db, mine.tenant_id, snapshot_id=their_snapshot)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.health_scan(
            db, mine.tenant_id, listing_id=theirs.listing_id, listing_version_id=theirs.version_id
        )
    mine_snapshot = f.listing_snapshot(db, mine.tenant_id, mine.account_id)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.health_scan(db, mine.tenant_id, snapshot_id=mine_snapshot, previous_scan_id=their_scan)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.health_check_result(db, mine.tenant_id, their_scan)


def test_scan_rows_are_checked(db: Conn) -> None:
    from . import factories as f
    from .ops_support import job_run

    side = _scan_world(db)
    snapshot = f.listing_snapshot(db, side.tenant_id, side.account_id)
    job = job_run(db, side.tenant_id)
    f.health_scan(db, side.tenant_id, snapshot_id=snapshot, job_run_id=job)
    # a retried job never writes a second scan
    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        f.health_scan(db, side.tenant_id, snapshot_id=snapshot, job_run_id=job)
    succeeded = {
        "status": "succeeded",
        "report": REPORT,
        "engine_version": "health-1.0",
        "checks_version": 1,
        "band": "needs_work",
        "coverage": "0.9",
        "confidence": "high",
        "score": "71.5",
    }
    f.health_scan(db, side.tenant_id, snapshot_id=snapshot, **succeeded)
    for bad in (
        {"status": "running"},
        {"status": "queued"},
        {"reason": "nightly"},
        {**succeeded, "report": None},
        {**succeeded, "band": "critical"},
        {**succeeded, "hard_gates": ["C01"]},
        {**succeeded, "score": "100.5"},
        {**succeeded, "coverage": "1.01"},
        {"input_digest": bytes(31)},
        {"cost_usd": "-0.01"},
        {"model_versions": Jsonb(["judge"])},
    ):
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            f.health_scan(db, side.tenant_id, snapshot_id=snapshot, **bad)
    f.health_scan(
        db,
        side.tenant_id,
        snapshot_id=snapshot,
        **{**succeeded, "band": "critical", "hard_gates": ["T06"]},
    )


def test_check_result_mirrors_the_contract(db: Conn) -> None:
    from . import factories as f

    side = _scan_world(db)
    scan = f.health_scan(db, side.tenant_id)
    f.health_check_result(db, side.tenant_id, scan)
    f.health_check_result(db, side.tenant_id, scan, check_id="T02", score=50, status="warn")
    f.health_check_result(db, side.tenant_id, scan, check_id="T03", score=49, status="fail")
    f.health_check_result(
        db,
        side.tenant_id,
        scan,
        check_id="K06",
        dimension="K",
        result="not_applicable",
        score=None,
        status=None,
    )
    f.health_check_result(
        db,
        side.tenant_id,
        scan,
        check_id="C01",
        dimension="C",
        result="no_data",
        score=None,
        status=None,
        source="judge",
    )
    for bad in (
        {"score": None},  # a score result with no score
        {"status": None},  # ... or no status
        {"score": 79, "status": "pass"},  # the status disagrees with the score
        {"score": 80, "status": "warn"},
        {"score": 101, "status": "pass"},
        {"result": "no_data"},  # no_data with a score
        {"result": "not_applicable", "score": None},  # ... or a status
        {"check_id": "I01", "dimension": "I"},
        {"check_id": "S01"},  # the letter is not the dimension
        {"source": "model"},
        {"evidence": Jsonb({"text": "x"})},
    ):
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            f.health_check_result(
                db, side.tenant_id, scan, check_id=bad.pop("check_id", "T09"), **bad
            )
    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        f.health_check_result(db, side.tenant_id, scan)


APPEND_ONLY = ("health_scans", "health_check_results")


def _append_only_rows(db: Conn) -> tuple[Any, UUID, UUID]:
    from . import factories as f

    side = _scan_world(db)
    scan = f.health_scan(db, side.tenant_id)
    result = f.health_check_result(db, side.tenant_id, scan)
    return side, scan, result


def test_app_rw_cannot_update_or_delete_scans(db: Conn) -> None:
    side, scan, result = _append_only_rows(db)
    with as_app_rw(db, side.tenant_id):
        for table, row in zip(APPEND_ONLY, (scan, result), strict=True):
            name = sql.Identifier(table)
            expect_sqlstate(
                db,
                "42501",
                sql.SQL("UPDATE {} SET created_at = now() WHERE id = %s").format(name),
                (row,),
            )
            expect_sqlstate(
                db, "42501", sql.SQL("DELETE FROM {} WHERE id = %s").format(name), (row,)
            )
            expect_sqlstate(db, "42501", sql.SQL("TRUNCATE {}").format(name))


def test_append_only_guard_refuses_even_the_migrator(db: Conn) -> None:
    """Guard-must-fail, each: an UPDATE, a DELETE without the purge GUC or with another tenant's,
    and a TRUNCATE are GRD01 for the owner too."""
    _side, scan, result = _append_only_rows(db)
    with as_migrator(db):
        expect_sqlstate(
            db, "GRD01", "UPDATE health_scans SET reason = 'bulk' WHERE id = %s", (scan,)
        )
        expect_sqlstate(
            db, "GRD01", "UPDATE health_check_results SET score = 90 WHERE id = %s", (result,)
        )
        for table, row in zip(APPEND_ONLY, (scan, result), strict=True):
            name = sql.Identifier(table)
            delete = sql.SQL("DELETE FROM {} WHERE id = %s").format(name)
            expect_sqlstate(db, "GRD01", delete, (row,))
            db.execute("SELECT set_config('app.purge_tenant', %s, true)", (str(uuid4()),))
            expect_sqlstate(db, "GRD01", delete, (row,))
            db.execute("SELECT set_config('app.purge_tenant', '', true)")
            expect_sqlstate(db, "GRD01", sql.SQL("TRUNCATE {} CASCADE").format(name))
    # superuser too (the trigger checks the session user, not privileges)
    expect_sqlstate(db, "GRD01", "DELETE FROM health_check_results WHERE id = %s", (result,))


def test_append_only_guard_lets_the_purge_delete(db: Conn) -> None:
    side, scan, result = _append_only_rows(db)
    with as_migrator(db):
        db.execute("SELECT set_config('app.purge_tenant', %s, true)", (str(side.tenant_id),))
        db.execute("DELETE FROM health_check_results WHERE id = %s", (result,))
        db.execute("DELETE FROM health_scans WHERE id = %s", (scan,))
    assert scalar(db, "SELECT count(*) FROM health_scans WHERE id = %s", (scan,)) == 0


def test_job_retention_clears_the_scan_job(db: Conn) -> None:
    """Job retention hard-deletes an old job: the scan keeps every column but `job_run_id`, which
    the FK's SET NULL clears through the guard's one UPDATE exception."""
    from . import factories as f
    from .ops_support import job_run

    side = _scan_world(db)
    job = job_run(db, side.tenant_id)
    scan = f.health_scan(db, side.tenant_id, job_run_id=job)
    before = scalar(
        db, "SELECT to_jsonb(s) - 'job_run_id' FROM health_scans s WHERE id = %s", (scan,)
    )
    with as_migrator(db):
        db.execute("DELETE FROM job_runs WHERE id = %s", (job,))
    assert scalar(db, "SELECT job_run_id FROM health_scans WHERE id = %s", (scan,)) is None
    assert (
        scalar(db, "SELECT to_jsonb(s) - 'job_run_id' FROM health_scans s WHERE id = %s", (scan,))
        == before
    )
    # the exception is only that: a NULL job_run_id cannot be set back, nor anything else moved
    with as_migrator(db):
        expect_sqlstate(
            db, "GRD01", "UPDATE health_scans SET job_run_id = %s WHERE id = %s", (job, scan)
        )


def test_scan_read_roles_see_no_report_or_evidence(db: Conn) -> None:
    def can(role: str, table: str, column: str) -> bool:
        return bool(
            scalar(db, "SELECT has_column_privilege(%s, %s, %s, 'SELECT')", (role, table, column))
        )

    assert not can("app_platform_ro", "health_scans", "report")
    assert can("app_platform_ro", "health_scans", "score")
    assert not can("app_platform_ro", "health_scans", "listing_id")
    assert not can("app_ro", "health_scans", "report")
    assert can("app_ro", "health_scans", "listing_id")
    assert not can("app_ro", "health_check_results", "evidence")
    assert can("app_ro", "health_check_results", "score")
    assert not scalar(
        db, "SELECT has_table_privilege('app_platform_ro', 'health_check_results', 'SELECT')"
    )
    with as_role(db, "app_platform_ro"):
        expect_sqlstate(db, "42501", "SELECT report FROM health_scans")
        db.execute("SELECT score FROM health_scans LIMIT 1")


# ---- the round trip ----


def _tables(conn: Conn) -> set[str]:
    rows = conn.execute(
        "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace "
        "AND relkind = 'r'"
    ).fetchall()
    return {str(r[0]) for r in rows}


V2_TABLES = frozenset(
    {
        "evaluation_dimensions",
        "evaluation_checks",
        "listing_snapshots",
        "health_scans",
        "health_check_results",
    }
)


def test_upgrade_downgrade_upgrade(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        before = _tables(conn)
        allowlist = scalar(
            conn, "SELECT md5(pg_get_functiondef('public.audit_allowlist(text)'::regprocedure))"
        )
    assert not before & V2_TABLES
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _tables(conn) == before | V2_TABLES
    command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _tables(conn) == before
        assert (
            scalar(
                conn, "SELECT md5(pg_get_functiondef('public.audit_allowlist(text)'::regprocedure))"
            )
            == allowlist
        )
    command.upgrade(cfg, "head")
    command.check(cfg)
