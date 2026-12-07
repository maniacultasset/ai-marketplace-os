"""Revision 0042_v2_listing_health (V2 Week 1 M1-03; v2-0 CODE-PLAN T8-T14): the single head, the
platform definition tables and their guard, the five tenant tables (append-only scans and
results), the purge orders, the widened vocabulary CHECKs and queue trigger, the budget indexes,
and the round trip."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, get_args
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


# ---- T11: health_issues, optimization_versions ----


def test_issue_rows_are_checked(db: Conn) -> None:
    from . import factories as f

    side = _scan_world(db)
    scan = f.health_scan(db, side.tenant_id)
    f.health_issue(
        db, side.tenant_id, scan, root_cause="wrong_fact", fix={"target": "content.title"}
    )
    bad: dict[str, Any]
    for bad in (
        {"approval_required": False},  # guard-must-fail: a stored issue never skips review
        {"effort": 0},
        {"effort": 4},
        {"severity": "blocker"},
        {"label": "spam"},
        {"root_cause": "typo"},
        {"status": "closed"},
        {"impact": "1.001"},
        {"check_ids": []},
        {"check_ids": ["I01"]},
        {"issue_key": "Has Spaces"},
        {"recommendation": ""},
        {"fix": Jsonb(["x"])},
    ):
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            f.health_issue(db, side.tenant_id, scan, **bad)
    key = f"dup.{uuid4().hex}"
    f.health_issue(db, side.tenant_id, scan, issue_key=key)
    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        f.health_issue(db, side.tenant_id, scan, issue_key=key)


def test_issue_inbox_link_stays_in_its_tenant(db: Conn) -> None:
    from . import factories as f

    mine, theirs = _scan_world(db), _scan_world(db)
    scan = f.health_scan(db, mine.tenant_id)
    their_issue = f.listing_issue(db, theirs.tenant_id, theirs.listing_id)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.health_issue(db, mine.tenant_id, scan, listing_issue_id=their_issue)
    my_issue = f.listing_issue(db, mine.tenant_id, mine.listing_id)
    f.health_issue(db, mine.tenant_id, scan, listing_issue_id=my_issue)


def test_app_rw_changes_only_issue_status_and_link(db: Conn) -> None:
    from . import factories as f

    side = _scan_world(db)
    scan = f.health_scan(db, side.tenant_id)
    issue = f.health_issue(db, side.tenant_id, scan)
    with as_app_rw(db, side.tenant_id):
        db.execute("UPDATE health_issues SET status = 'dismissed' WHERE id = %s", (issue,))
        expect_sqlstate(
            db, "42501", "UPDATE health_issues SET severity = 'low' WHERE id = %s", (issue,)
        )
        expect_sqlstate(
            db,
            "42501",
            "UPDATE health_issues SET approval_required = false WHERE id = %s",
            (issue,),
        )
        expect_sqlstate(db, "42501", "DELETE FROM health_issues WHERE id = %s", (issue,))
    for role in ("app_ro", "app_platform_ro"):
        for column in ("recommendation", "fix"):
            assert not scalar(
                db,
                "SELECT has_column_privilege(%s, 'health_issues', %s, 'SELECT')",
                (role, column),
            )
    with as_role(db, "app_ro"):
        expect_sqlstate(db, "42501", "SELECT fix FROM health_issues")


def _fix_world(db: Conn) -> tuple[Any, UUID, UUID]:
    """A flow (v1 current) with a scan of v1 and a regenerated v2 (current, not approved)."""
    from . import factories as f
    from .integrity_support import flow, next_version

    fl = flow(db)
    scan = f.health_scan(db, fl.tenant_id, listing_id=fl.listing_id, listing_version_id=fl.v1)
    v2 = next_version(db, fl.tenant_id, fl.listing_id, fl.v1, "regeneration", fl.operator)
    return fl, scan, v2


DRAFTED = "UPDATE optimization_versions SET after_version_id = %s, after_digest = %s WHERE id = %s"


def _move(db: Conn, fix: UUID, state: str, stamp: str) -> None:
    db.execute(
        sql.SQL("UPDATE optimization_versions SET state = %s, {} = now() WHERE id = %s").format(
            sql.Identifier(stamp)
        ),
        (state, fix),
    )


def test_fix_lifecycle_moves_forward_only(db: Conn) -> None:
    """Guard-must-fail, each refusal: the revise-1 item 13 set."""
    from . import factories as f
    from .integrity_support import approve

    fl, scan, v2 = _fix_world(db)
    # a fix starts proposed
    expect_sqlstate(
        db,
        "GRD01",
        "INSERT INTO optimization_versions (tenant_id, listing_id, before_version_id, "
        "before_digest, before_scan_id, state, approved_at) "
        "VALUES (%s, %s, %s, %s, %s, 'approved', now())",
        (fl.tenant_id, fl.listing_id, fl.v1, bytes([7]) * 32, scan),
    )
    fix = f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
    # not straight to published, and never approved without an approved after-version
    expect_sqlstate(
        db,
        "GRD01",
        "UPDATE optimization_versions SET state = 'published', approved_at = now(), "
        "published_at = now() WHERE id = %s",
        (fix,),
    )
    expect_sqlstate(
        db,
        "GRD01",
        "UPDATE optimization_versions SET state = 'approved', approved_at = now() WHERE id = %s",
        (fix,),
    )
    db.execute(DRAFTED, (v2, bytes([9]) * 32, fix))
    expect_sqlstate(
        db,
        "GRD01",
        "UPDATE optimization_versions SET state = 'approved', approved_at = now() WHERE id = %s",
        (fix,),
    )
    approve(db, v2, fl.reviewer)
    _move(db, fix, "approved", "approved_at")
    # frozen once it leaves proposed, and never back
    expect_sqlstate(db, "GRD01", DRAFTED, (fl.v1, bytes([9]) * 32, fix))
    expect_sqlstate(
        db,
        "GRD01",
        "UPDATE optimization_versions SET state = 'proposed', approved_at = NULL WHERE id = %s",
        (fix,),
    )
    _move(db, fix, "published", "published_at")
    _move(db, fix, "verified_live", "verified_at")
    expect_sqlstate(
        db,
        "GRD01",
        "UPDATE optimization_versions SET state = 'verify_failed' WHERE id = %s",
        (fix,),
    )
    # an unknown state is refused too
    expect_sqlstate(
        db, "GRD01", "UPDATE optimization_versions SET state = 'draft' WHERE id = %s", (fix,)
    )
    # the fix is closed, so the listing may take a new one
    f.optimization_version(db, fl.tenant_id, fl.listing_id, v2, scan)


def test_fix_reject_paths_and_one_open_fix(db: Conn) -> None:
    from . import factories as f

    fl, scan, _v2 = _fix_world(db)
    fix = f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
    with pytest.raises(psycopg.errors.UniqueViolation), db.transaction():
        f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
    db.execute("UPDATE optimization_versions SET state = 'rejected' WHERE id = %s", (fix,))
    f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)


def test_fix_rows_are_checked(db: Conn) -> None:
    from . import factories as f

    fl, scan, v2 = _fix_world(db)
    other = f.listing(db, fl.tenant_id)
    other_version = f.version(db, fl.tenant_id, other, generated_by_user_id=fl.operator)
    bad: dict[str, Any]
    for bad in (
        {"after_version_id": v2},  # CR3: the digest pairs with the version
        {"after_digest": bytes([9]) * 32},
        {"before_digest": bytes(31)},
    ):
        with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
            f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan, **bad)
    # both versions belong to the fix's listing
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.optimization_version(
            db,
            fl.tenant_id,
            fl.listing_id,
            fl.v1,
            scan,
            after_version_id=other_version,
            after_digest=bytes([9]) * 32,
        )
    with pytest.raises(psycopg.errors.ForeignKeyViolation), db.transaction():
        f.optimization_version(db, fl.tenant_id, fl.listing_id, other_version, scan)
    fix = f.optimization_version(db, fl.tenant_id, fl.listing_id, fl.v1, scan)
    # a timestamp follows its state
    expect_sqlstate(
        db,
        "23514",
        "UPDATE optimization_versions SET published_at = now() WHERE id = %s",
        (fix,),
        constraint="ck_optimization_versions_published_at",
    )
    # app_rw: the CR3 columns, the state and the verify scan; never the before side
    verify = f.health_scan(db, fl.tenant_id, listing_id=fl.listing_id, listing_version_id=v2)
    with as_app_rw(db, fl.tenant_id):
        db.execute(DRAFTED, (v2, bytes([9]) * 32, fix))
        db.execute(
            "UPDATE optimization_versions SET verify_scan_id = %s WHERE id = %s", (verify, fix)
        )
        expect_sqlstate(
            db,
            "42501",
            "UPDATE optimization_versions SET before_version_id = %s WHERE id = %s",
            (v2, fix),
        )
        expect_sqlstate(db, "42501", "DELETE FROM optimization_versions WHERE id = %s", (fix,))


def test_fix_table_holds_no_free_text(db: Conn) -> None:
    rows = db.execute(
        "SELECT attname FROM pg_attribute WHERE attrelid = 'public.optimization_versions'::regclass "
        "AND attnum > 0 AND NOT attisdropped "
        "AND atttypid IN ('text'::regtype, 'jsonb'::regtype, 'text[]'::regtype)"
    ).fetchall()
    assert [r[0] for r in rows] == ["state"]


# ---- T13: the widened vocabulary CHECKs and the queue trigger ----

V2_ENTITY_KINDS = {
    "health_scan": "health_scan",
    "optimization_version": "health_scan",
    "monitor_pass": "monitor_pass",
    "catalog_import": "bulk_import",
    "import_draft": "bulk_import",
    "competitor_refresh": "bulk_import",
    "fee_estimate": "bulk_import",
}


def _check_values(db: Conn, constraint: str) -> set[str]:
    definition = scalar(
        db,
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = %s "
        "AND connamespace = 'public'::regnamespace",
        (constraint,),
    )
    return set(re.findall(r"'([a-z_]+)'", str(definition)))


def test_scan_kinds_run_on_the_scan_queue(db: Conn) -> None:
    from .ops_support import job_run, seed_tenant

    side = seed_tenant(db)
    for kind, entity in (("health_scan", "health_scan"), ("monitor_pass", "monitor_pass")):
        job = job_run(db, side.tenant_id, kind=kind, entity_type=entity, queue="default")
        assert scalar(db, "SELECT queue FROM job_runs WHERE id = %s", (job,)) == "scan"
    job = job_run(db, side.tenant_id, kind="bulk_import")
    assert scalar(db, "SELECT queue FROM job_runs WHERE id = %s", (job,)) == "default"
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        job_run(db, side.tenant_id, kind="healthscan")


def test_each_v2_entity_type_inserts_with_its_kind(db: Conn) -> None:
    from app.repositories.jobs import ENTITY_TYPES

    from .ops_support import job_run, seed_tenant

    side = seed_tenant(db)
    for entity, kind in V2_ENTITY_KINDS.items():
        job_run(db, side.tenant_id, kind=kind, entity_type=entity)
    assert _check_values(db, "ck_job_runs_entity_type") == set(ENTITY_TYPES)
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        job_run(db, side.tenant_id, entity_type="health")


def test_v2_agent_run_and_issue_sources(db: Conn) -> None:
    from app.workers.payloads import RunReason

    from . import factories as f
    from .ops_support import seed_tenant

    side = seed_tenant(db)
    f.agent_run(db, side.tenant_id, agent_name="health", trigger="evaluate")
    f.agent_run(db, side.tenant_id, run_reason="health_fix")
    assert _check_values(db, "ck_agent_runs_run_reason") == set(get_args(RunReason))
    with pytest.raises(psycopg.errors.CheckViolation), db.transaction():
        f.agent_run(db, side.tenant_id, agent_name="listing_health")
    for source in ("health", "monitor"):
        f.listing_issue(db, side.tenant_id, side.listing_id, source=source)
        f.validation_run(db, side.tenant_id, side.listing_id, source=source)


def test_vocabulary_checks_are_validated(db: Conn) -> None:
    for constraint in (
        "ck_agent_runs_agent_name",
        "ck_agent_runs_trigger",
        "ck_agent_runs_run_reason",
        "ck_listing_issues_source",
        "ck_validation_runs_source",
        "ck_job_runs_kind",
        "ck_job_runs_queue",
        "ck_job_runs_entity_type",
    ):
        assert scalar(
            db, "SELECT convalidated FROM pg_constraint WHERE conname = %s", (constraint,)
        ), constraint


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
        "health_issues",
        "optimization_versions",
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
        assert all(
            "health_scan" not in kinds and valid
            for kinds, valid in _budget_index_kinds(conn).values()
        )
        assert (
            scalar(
                conn, "SELECT md5(pg_get_functiondef('public.audit_allowlist(text)'::regprocedure))"
            )
            == allowlist
        )
    command.upgrade(cfg, "head")
    command.check(cfg)


def test_downgrade_refuses_while_listing_health_rows_exist(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    from . import factories as f

    cfg = alembic_env(None)
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        tenant = f.tenant(conn)
        account = f.marketplace_account(conn, tenant)
        snapshot = f.listing_snapshot(conn, tenant, account)
    with pytest.raises(Exception, match="listing-health rows exist"):
        command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert scalar(conn, "SELECT to_regclass('public.listing_snapshots')") is not None
        conn.execute("DELETE FROM listing_snapshots WHERE id = %s", (snapshot,))
    command.downgrade(cfg, PREVIOUS)
    command.upgrade(cfg, "head")


def test_downgrade_refuses_while_a_scan_job_exists(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    from . import factories as f
    from .ops_support import job_run

    cfg = alembic_env(None)
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        job = job_run(conn, f.tenant(conn), kind="health_scan", entity_type="health_scan")
    with pytest.raises(Exception, match="V2 vocabulary values exist"):
        command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert scalar(conn, "SELECT queue FROM job_runs WHERE id = %s", (job,)) == "scan"
        conn.execute("DELETE FROM job_runs WHERE id = %s", (job,))
    command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert "scan" not in _check_values(conn, "ck_job_runs_queue")
        assert "health_scan" not in _check_values(conn, "ck_job_runs_kind")
    command.upgrade(cfg, "head")


# ---- T14: step 00 (budget indexes, autocommit, first) and the reruns ----

BUDGET_INDEXES = ("ix_job_runs_budget_started_at", "ix_job_runs_budget_tenant_started_at")


def _budget_index_kinds(conn: Conn) -> dict[str, tuple[set[str], bool]]:
    rows = conn.execute(
        "SELECT c.relname, pg_get_indexdef(c.oid), i.indisvalid FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid WHERE c.relname = ANY(%s)",
        (list(BUDGET_INDEXES),),
    ).fetchall()
    return {str(r[0]): (set(re.findall(r"'([a-z_]+)'::text", str(r[1]))), bool(r[2])) for r in rows}


def _state(conn: Conn) -> tuple[str, Any]:
    version = scalar(conn, "SELECT version_num FROM alembic_version")
    return str(version), scalar(conn, "SELECT to_regclass('public.evaluation_dimensions')")


def test_budget_indexes_follow_reserving_kinds(db: Conn) -> None:
    from app.repositories.budget import RESERVING_KINDS

    found = _budget_index_kinds(db)
    assert set(found) == set(BUDGET_INDEXES)
    for kinds, valid in found.values():
        assert kinds == set(RESERVING_KINDS) and valid


def test_rerun_after_failed_index_build(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    """Step 00 cannot take its lock (another session holds job_runs in SHARE mode): it fails
    after `lock_timeout`, nothing else has run, the 0025 indexes stand, and a rerun succeeds."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq) as blocker:
        blocker.execute("LOCK TABLE job_runs IN SHARE MODE")
        with pytest.raises(Exception, match="lock timeout"):
            command.upgrade(cfg, REVISION)
        blocker.rollback()
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _state(conn) == (PREVIOUS, None)
        found = _budget_index_kinds(conn)
        assert set(found) == set(BUDGET_INDEXES)
        assert all("health_scan" not in kinds and valid for kinds, valid in found.values())
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _state(conn)[0] == REVISION
        assert all(
            "health_scan" in kinds and valid for kinds, valid in _budget_index_kinds(conn).values()
        )
    command.upgrade(cfg, "head")  # `check` compares with the newest revision, which may follow 0042
    command.check(cfg)


def test_rerun_after_failed_transaction(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    """A stored kind outside the widened list fails step 12's VALIDATE: the one transaction rolls
    back steps 01-13 (no V2 table, still at 0041), only the wider indexes stay, valid, and a rerun
    after the row is gone succeeds."""
    from . import factories as f
    from .ops_support import job_run

    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        conn.execute("ALTER TABLE job_runs DROP CONSTRAINT ck_job_runs_kind")
        job = job_run(conn, f.tenant(conn), kind="legacy_kind")
    with pytest.raises(Exception, match="ck_job_runs_kind"):
        command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _state(conn) == (PREVIOUS, None)
        assert all(
            "health_scan" in kinds and valid for kinds, valid in _budget_index_kinds(conn).values()
        )
        conn.execute("DELETE FROM job_runs WHERE id = %s", (job,))
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _state(conn)[0] == REVISION
        assert scalar(conn, "SELECT to_regclass('public.evaluation_dimensions')") is not None
    command.upgrade(cfg, "head")  # `check` compares with the newest revision, which may follow 0042
    command.check(cfg)
