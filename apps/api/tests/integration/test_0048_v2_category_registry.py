"""Revision 0048_v2_category_registry (V2 Week 3, v2-7 P4; DATABASE.md Appendix E): the chain,
the round trip (the purge body back to 0047's, the account purge untouched), the rerun after the
FK tail times out, the downgrade refusal, every constraint validated, the words and key CHECKs,
the one-request-per-product key, the tenant-bound FKs, the grants (no words for the read roles,
no DELETE and a narrow UPDATE for app_rw), RLS, the purge order, and the staff aggregate
`category_request_counts(since)` (the only read of the key)."""

from __future__ import annotations

import functools
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from . import factories as f
from .conftest import ScratchDb, expect_sqlstate, sync_dictionary_on
from .integrity_support import as_app_rw, scalar
from .ops_support import seed_tenant

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

Conn = psycopg.Connection[tuple[Any, ...]]
MakeConfig = Callable[[Path | None], Config]

PREVIOUS = "0047_v2_market_data"
REVISION = "0048_v2_category_registry"
TABLE = "category_requests"
FUNCTIONS = (
    "public.purge_tenant_order()",
    "public.purge_marketplace_account(uuid, uuid, boolean)",
)
COUNTS = "public.category_request_counts(timestamptz)"
FKS = (
    "fk_category_requests_tenant_id_tenants",
    "fk_category_requests_product_id",
    "fk_category_requests_created_by",
)
INSERT = (
    "INSERT INTO category_requests (tenant_id, product_id, words, words_key, created_by) "
    "VALUES (%s, %s, %s, %s, %s)"
)


def _tables(conn: Conn) -> set[str]:
    rows = conn.execute(
        "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
    ).fetchall()
    return {str(r[0]) for r in rows}


def _shape(conn: Conn) -> dict[str, Any]:
    """What 0048 changes (and the account purge it must not), read from the catalog."""
    shape: dict[str, Any] = {
        "tables": _tables(conn),
        "counts": scalar(conn, "SELECT to_regprocedure(%s) IS NOT NULL", (COUNTS,)),
    }
    for function in FUNCTIONS:
        shape[function] = scalar(
            conn, "SELECT md5(pg_get_functiondef(%s::regprocedure))", (function,)
        )
    return shape


def _version(conn: Conn) -> str:
    return str(scalar(conn, "SELECT version_num FROM alembic_version"))


# ---- the chain, the round trip, the rerun, the refusal ----


def test_chained_on_0047() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    # the Week 3 0050_v2_competitor_snapshots sits on top (`test_0050_v2_competitor_snapshots.py`)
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
    assert TABLE not in before["tables"]
    assert before["counts"] is False
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        after = _shape(conn)
        assert after["tables"] == before["tables"] | {TABLE}
        assert after["counts"] is True
        order = list(scalar(conn, "SELECT purge_tenant_order()"))
        assert [t for t in order if t != TABLE] == order_before
        # the account purge is untouched
        account = FUNCTIONS[1]
        assert after[account] == before[account]
        assert after[FUNCTIONS[0]] != before[FUNCTIONS[0]]
        assert scalar(
            conn, "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE relname = %s",
            (TABLE,),
        )  # fmt: skip
    command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == before
        assert _version(conn) == PREVIOUS
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == after
    # `alembic check` compares at head; the Week 3 0050 sits on top and the ORM mirrors both
    command.upgrade(cfg, "head")
    command.check(cfg)  # the ORM mirrors the table, its keys and its indexes


def test_rerun_after_the_fk_tail_times_out(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    """`tenant_memberships` held: the last FK (step 03) times out, the one transaction rolls back
    (no table, 0047's purge body), and a rerun reaches head."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        before = _shape(conn)
    with psycopg.connect(scratch_db.libpq) as blocker:
        blocker.execute("LOCK TABLE tenant_memberships IN SHARE MODE")
        with pytest.raises(Exception, match="lock timeout"):
            command.upgrade(cfg, REVISION)
        blocker.rollback()
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == PREVIOUS
        assert _shape(conn) == before
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION


def test_downgrade_refuses_and_changes_nothing(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, REVISION)
    sync_dictionary_on(scratch_db.url)  # the facts guard reads it when the product is written
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        side = seed_tenant(conn)
        row = f.category_request(conn, side.tenant_id, side.user_id, side.product_id)
        before = _shape(conn)
    with pytest.raises(Exception, match="0048 downgrade refused"):
        command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert _shape(conn) == before
        conn.execute("DELETE FROM category_requests WHERE id = %s", (row,))
    command.downgrade(cfg, PREVIOUS)
    command.upgrade(cfg, "head")


# ---- the table at head ----


def test_every_constraint_and_index_is_valid(db: Conn) -> None:
    rows = db.execute(
        "SELECT conname FROM pg_constraint WHERE NOT convalidated AND conrelid = %s::regclass",
        (f"public.{TABLE}",),
    ).fetchall()
    assert rows == []
    indexes = db.execute(
        "SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = %s::regclass "
        "AND indisvalid AND indisready",
        (f"public.{TABLE}",),
    ).fetchall()
    assert {str(r[0]) for r in indexes} == {
        "pk_category_requests",
        "uq_category_requests_tenant_id_id",
        "uq_category_requests_product",
        "ix_category_requests_created",
        "ix_category_requests_created_by",
    }
    fks = db.execute(
        "SELECT conname, confdeltype FROM pg_constraint WHERE conrelid = %s::regclass "
        "AND contype = 'f'",
        (f"public.{TABLE}",),
    ).fetchall()
    # only the tenant FK cascades; the product and membership FKs are NO ACTION
    assert {str(r[0]): str(r[1]) for r in fks} == {
        "fk_category_requests_tenant_id_tenants": "c",
        "fk_category_requests_product_id": "a",
        "fk_category_requests_created_by": "a",
    }


def test_words_and_key_checks(db: Conn) -> None:
    side = seed_tenant(db)
    for words, key, constraint in (
        ("", "x", "ck_category_requests_words"),
        ("x" * 121, "x", "ck_category_requests_words"),
        ("pet\nbeds", "pet beds", "ck_category_requests_words"),
        ("pet\tbeds", "pet beds", "ck_category_requests_words"),
        ("pet\x7fbeds", "pet beds", "ck_category_requests_words"),
        ("x", "", "ck_category_requests_words_key"),
        ("x", "x" * 361, "ck_category_requests_words_key"),
        ("x", "pet\nbeds", "ck_category_requests_words_key"),
    ):
        expect_sqlstate(
            db, "23514", INSERT, (side.tenant_id, None, words, key, side.user_id),
            constraint=constraint,
        )  # fmt: skip
    # the bounds themselves: 120 characters of words, and a key a casefold grew past them
    db.execute(INSERT, (side.tenant_id, None, "x" * 120, "x" * 120, side.user_id))
    db.execute(INSERT, (side.tenant_id, None, "ß" * 120, ("ß" * 120).casefold(), side.user_id))
    db.execute(INSERT, (side.tenant_id, None, "पालतू बिस्तर", "पालतू बिस्तर", side.user_id))
    assert len(("ß" * 120).casefold()) == 240
    # the CHECK is the narrower backstop: the Indic joiners (which the contract keeps) and a line
    # separator (which the contract refuses) are not `[[:cntrl:]]`
    for ch in (0x200C, 0x200D, 0x2028):
        word = f"a{chr(ch)}b"
        db.execute(INSERT, (side.tenant_id, None, word, word, side.user_id))


def test_one_request_per_product_and_many_without(db: Conn) -> None:
    side = seed_tenant(db)
    f.category_request(db, side.tenant_id, side.user_id, side.product_id)
    with pytest.raises(psycopg.errors.UniqueViolation) as refused, db.transaction():
        f.category_request(db, side.tenant_id, side.user_id, side.product_id)
    assert refused.value.diag.constraint_name == "uq_category_requests_product"
    for _ in range(3):
        f.category_request(db, side.tenant_id, side.user_id)
    other = f.product(db, side.tenant_id)
    f.category_request(db, side.tenant_id, side.user_id, other)
    assert (
        scalar(db, "SELECT count(*) FROM category_requests WHERE tenant_id = %s", (side.tenant_id,))
        == 5
    )


def _refused_by(db: Conn, keep: str, build: Callable[[], Any]) -> None:
    """Run `build()` in a savepoint with every other FK of the table dropped, and assert the
    insert fails on `keep` itself, so each case pins one FK by name."""
    # the seed's deferred checks on `products` fire first: a pending trigger event on a table
    # blocks the ALTER that drops an FK to it
    db.execute("SET CONSTRAINTS ALL IMMEDIATE")
    try:
        with db.transaction():
            for name in FKS:
                if name != keep:
                    db.execute(f"ALTER TABLE public.{TABLE} DROP CONSTRAINT {name}")
            build()
    except psycopg.errors.ForeignKeyViolation as error:
        assert error.diag.constraint_name == keep, error.diag.constraint_name
        return
    raise AssertionError(f"wanted a ForeignKeyViolation on {keep}, the insert succeeded")


def test_keys_are_tenant_bound(db: Conn) -> None:
    rows = db.execute(
        "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass AND contype = 'f'",
        (f"public.{TABLE}",),
    ).fetchall()
    assert {str(r[0]) for r in rows} == set(FKS)
    mine, theirs = seed_tenant(db), seed_tenant(db)
    _refused_by(
        db,
        "fk_category_requests_product_id",
        lambda: f.category_request(db, mine.tenant_id, mine.user_id, theirs.product_id),
    )
    for stranger in (theirs.user_id, f.user(db)):
        _refused_by(
            db,
            "fk_category_requests_created_by",
            functools.partial(f.category_request, db, mine.tenant_id, stranger),
        )
    _refused_by(
        db,
        "fk_category_requests_tenant_id_tenants",
        lambda: f.category_request(db, uuid4(), mine.user_id),
    )


def test_a_product_with_a_request_cannot_be_hard_deleted(db: Conn) -> None:
    """NO ACTION: products are soft-deleted, and only the tenant purge (requests first) removes
    a product row."""
    side = seed_tenant(db)
    bare = f.product(db, side.tenant_id)
    f.category_request(db, side.tenant_id, side.user_id, bare)
    expect_sqlstate(
        db, "23503", "DELETE FROM products WHERE id = %s", (bare,),
        constraint="fk_category_requests_product_id",
    )  # fmt: skip


def test_read_roles_never_see_the_words(db: Conn) -> None:
    for role in ("app_ro", "app_platform_ro"):
        for column in ("words", "words_key"):
            assert not scalar(
                db, "SELECT has_column_privilege(%s, %s, %s, 'SELECT')", (role, TABLE, column)
            ), (role, column)
        for column in ("id", "tenant_id", "product_id", "created_by", "created_at", "updated_at"):
            assert scalar(
                db, "SELECT has_column_privilege(%s, %s, %s, 'SELECT')", (role, TABLE, column)
            ), (role, column)
        for privilege in ("INSERT", "UPDATE", "DELETE"):
            assert not scalar(
                db, "SELECT has_table_privilege(%s, %s, %s)", (role, TABLE, privilege)
            ), (role, privilege)
    side = seed_tenant(db)
    f.category_request(db, side.tenant_id, side.user_id)
    db.execute("SET ROLE app_platform_ro")
    try:
        expect_sqlstate(db, "42501", "SELECT words FROM category_requests")
        expect_sqlstate(db, "42501", "SELECT words_key FROM category_requests")
        assert scalar(db, "SELECT count(*) FROM category_requests WHERE tenant_id = %s",
                      (side.tenant_id,)) == 1  # fmt: skip
    finally:
        db.execute("RESET ROLE")


def test_app_rw_replaces_the_words_and_never_deletes(db: Conn) -> None:
    side = seed_tenant(db)
    row = f.category_request(db, side.tenant_id, side.user_id, side.product_id)
    db.execute(
        "UPDATE category_requests SET created_at = now() - interval '1 day', "
        "updated_at = now() - interval '1 day' WHERE id = %s",
        (row,),
    )
    other = f.product(db, side.tenant_id)
    with as_app_rw(db, side.tenant_id):
        db.execute(
            "UPDATE category_requests SET words = 'Dog beds', words_key = 'dog beds' WHERE id = %s",
            (row,),
        )
        expect_sqlstate(db, "42501", "DELETE FROM category_requests WHERE id = %s", (row,))
        expect_sqlstate(
            db, "42501", "UPDATE category_requests SET product_id = %s WHERE id = %s",
            (other, row),
        )  # fmt: skip
        expect_sqlstate(
            db, "42501", "UPDATE category_requests SET created_by = %s WHERE id = %s",
            (side.user_id, row),
        )  # fmt: skip
        expect_sqlstate(db, "42501", "TRUNCATE category_requests")
    words, moved = db.execute(
        "SELECT words, updated_at > created_at + interval '12 hours' FROM category_requests "
        "WHERE id = %s",
        (row,),
    ).fetchone() or (None, None)
    assert (words, moved) == ("Dog beds", True)


def test_rls_hides_another_tenants_requests(db: Conn) -> None:
    mine, theirs = seed_tenant(db), seed_tenant(db)
    f.category_request(db, theirs.tenant_id, theirs.user_id, theirs.product_id)
    with as_app_rw(db, mine.tenant_id):
        assert scalar(db, "SELECT count(*) FROM category_requests") == 0
        expect_sqlstate(db, "42501", INSERT, (theirs.tenant_id, None, "x", "x", theirs.user_id))
        f.category_request(db, mine.tenant_id, mine.user_id)
        assert scalar(db, "SELECT count(*) FROM category_requests") == 1


def test_tenant_purge_order_puts_requests_before_products(db: Conn) -> None:
    order = list(scalar(db, "SELECT purge_tenant_order()"))
    assert order.count(TABLE) == 1
    assert order.index(TABLE) < order.index("products")
    assert order.index(TABLE) + 1 == order.index("product_colourways")
    assert order[:2] == ["photo_links", "image_candidates"]


# ---- the staff aggregate (v2-7 CODE-PLAN B7) ----


def test_counts_is_a_migrator_definer_with_a_pinned_search_path(db: Conn) -> None:
    row = db.execute(
        "SELECT p.prosecdef, pg_get_userbyid(p.proowner), p.proconfig, p.provolatile, "
        "pg_get_function_result(p.oid) FROM pg_proc p WHERE p.oid = %s::regprocedure",
        (COUNTS,),
    ).fetchone()
    assert row == (
        True,
        "migrator",
        ["search_path=pg_catalog, public, pg_temp"],
        "s",
        "TABLE(words_key text, requests bigint, tenants bigint)",
    )


def test_counts_runs_for_the_platform_role_only(db: Conn) -> None:
    def can(role: str) -> bool:
        return bool(scalar(db, "SELECT has_function_privilege(%s, %s, 'EXECUTE')", (role, COUNTS)))

    assert can("app_platform_ro")
    assert not can("app_rw")  # it reaches the function only by SET ROLE (platform_scope)
    # app_ro inherits app_platform_ro (0000 bootstrap, INHERIT TRUE), so it may run it too
    assert can("app_ro")
    assert not scalar(
        db,
        "SELECT EXISTS (SELECT 1 FROM pg_proc p, aclexplode(coalesce(p.proacl, "
        "acldefault('f', p.proowner))) a WHERE p.oid = %s::regprocedure AND a.grantee = 0)",
        (COUNTS,),
    )
    side = seed_tenant(db)
    with as_app_rw(db, side.tenant_id):
        expect_sqlstate(db, "42501", "SELECT * FROM category_request_counts(now())")


def test_counts_shows_keys_two_tenants_typed_and_folds_the_rest(db: Conn) -> None:
    a, b, c = seed_tenant(db), seed_tenant(db), seed_tenant(db)
    for side, key in ((a, "pet beds"), (a, "pet beds"), (b, "pet beds"), (a, "dog toys"),
                      (c, "cat trees")):  # fmt: skip
        f.category_request(db, side.tenant_id, side.user_id, words=key.title(), words_key=key)
    # older than `since`: not counted, though two tenants typed it
    for side in (b, c):
        f.category_request(
            db, side.tenant_id, side.user_id, words="Old", words_key="old",
            created_at=datetime(2020, 1, 1, tzinfo=UTC),
        )  # fmt: skip
    db.execute("SET ROLE app_platform_ro")
    try:
        rows = db.execute(
            "SELECT * FROM category_request_counts(now() - interval '1 hour') ORDER BY 1"
        ).fetchall()
        names = [d.name for d in db.execute("SELECT * FROM category_request_counts(now())")
                 .description or ()]  # fmt: skip
    finally:
        db.execute("RESET ROLE")
    assert names == ["words_key", "requests", "tenants"]
    assert rows == [("(other, single tenant)", 2, 2), ("pet beds", 3, 2)]


def test_counts_omits_the_folded_row_when_nothing_is_folded(db: Conn) -> None:
    a, b = seed_tenant(db), seed_tenant(db)
    for side in (a, b):
        f.category_request(db, side.tenant_id, side.user_id, words="Pet beds", words_key="pet beds")
    db.execute("SET ROLE app_platform_ro")
    try:
        rows = db.execute(
            "SELECT * FROM category_request_counts(now() - interval '1 hour')"
        ).fetchall()
        none = db.execute("SELECT count(*) FROM category_request_counts(now() + interval '1 day')")
        empty = none.fetchone()
    finally:
        db.execute("RESET ROLE")
    assert rows == [("pet beds", 2, 2)]
    assert empty == (0,)
