"""Revision 0051_v2_fee_tables (V2 Week 4, v2-6 PROFIT-06a..c; DATABASE.md Appendix H): the chain
(and a guard that sees a second head), the round trip (the allow-list and purge bodies back to
their previous ones, the account purge untouched), the rerun after the FK tail times out, the
downgrade refusal, every constraint validated, the CHECKs (all 5 marketplaces, the slug, version
1 and up, a rules object of at most 16 KiB), one table per pair, the tenant-bound membership FK,
the grants (no rules for the read roles; app_rw never changes tenant_id, marketplace or category
and never deletes), RLS, the purge order and the audit entry."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from mkos_schemas.enums import Marketplace
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import ScratchDb, expect_sqlstate
from .integrity_support import as_app_rw, scalar
from .ops_support import seed_tenant

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

Conn = psycopg.Connection[tuple[Any, ...]]
MakeConfig = Callable[[Path | None], Config]

PREVIOUS = "0052_v2_fix_not_applied"  # re-parented: 0052 shipped first
REVISION = "0051_v2_fee_tables"
TABLE = "fee_tables"
FUNCTIONS = (
    "public.purge_tenant_order()",
    "public.audit_allowlist(text)",
    "public.purge_marketplace_account(uuid, uuid, boolean)",
)
FKS = ("fk_fee_tables_tenant_id_tenants", "fk_fee_tables_updated_by")
SHOWN = (
    "id", "tenant_id", "marketplace", "category", "version", "updated_by", "updated_at",
    "created_at",
)  # fmt: skip
INSERT = (
    "INSERT INTO fee_tables (id, tenant_id, marketplace, category, rules, version, updated_by) "
    "VALUES (%s, %s, %s, %s, %s, %s, %s)"
)


def _tables(conn: Conn) -> set[str]:
    rows = conn.execute(
        "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
    ).fetchall()
    return {str(r[0]) for r in rows}


def _shape(conn: Conn) -> dict[str, Any]:
    """What 0051 changes (and the account purge it must not), read from the catalog."""
    shape: dict[str, Any] = {"tables": _tables(conn)}
    for function in FUNCTIONS:
        shape[function] = scalar(
            conn, "SELECT md5(pg_get_functiondef(%s::regprocedure))", (function,)
        )
    return shape


def _version(conn: Conn) -> str:
    return str(scalar(conn, "SELECT version_num FROM alembic_version"))


def _incompressible(kib: int) -> str:
    """Text TOAST cannot squeeze under the 16 KiB cap."""
    return "".join(uuid4().hex for _ in range(kib * 1024 // 32))


# ---- the chain, the round trip, the rerun, the refusal ----


def test_chained_on_0052_single_head() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    # the V2 Week 2 0054_v2_product_research sits on top (`test_0054_v2_product_research.py`)
    assert len(script.get_heads()) == 1
    assert REVISION in {r.revision for r in script.walk_revisions()}
    rev = script.get_revision(REVISION)
    assert rev is not None and rev.down_revision == PREVIOUS


def test_a_second_head_is_seen(tmp_path: Path) -> None:
    """Guard-must-fail for the one-head check: in a scratch copy whose 0051 chains on 0052's
    parent, the same check sees two heads."""
    from app.db.migrations import alembic_config

    source = Path(ScriptDirectory.from_config(alembic_config()).dir)
    copy = tmp_path / "alembic"
    shutil.copytree(source, copy, ignore=shutil.ignore_patterns("__pycache__"))
    revision = copy / "versions" / f"{REVISION}.py"
    text = revision.read_text(encoding="utf-8")
    wrong = 'down_revision: str | Sequence[str] | None = "0050_v2_competitor_snapshots"'
    revision.write_text(
        text.replace(f'down_revision: str | Sequence[str] | None = "{PREVIOUS}"', wrong),
        encoding="utf-8",
    )
    cfg = Config()
    cfg.set_main_option("script_location", str(copy))
    heads = set(ScriptDirectory.from_config(cfg).get_heads())
    # 0052 loses its child; the head (0054, on 0051) stays
    assert heads == {ScriptDirectory.from_config(alembic_config()).get_current_head(), PREVIOUS}


def test_upgrade_downgrade_upgrade(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        before = _shape(conn)
        order_before = list(scalar(conn, "SELECT purge_tenant_order()"))
    assert TABLE not in before["tables"]
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        after = _shape(conn)
        assert after["tables"] == before["tables"] | {TABLE}
        assert list(scalar(conn, "SELECT purge_tenant_order()")) == [*order_before, TABLE]
        assert after[FUNCTIONS[0]] != before[FUNCTIONS[0]]
        assert after[FUNCTIONS[1]] != before[FUNCTIONS[1]]
        # the account purge is untouched
        assert after[FUNCTIONS[2]] == before[FUNCTIONS[2]]
        assert scalar(
            conn, "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE relname = %s",
            (TABLE,),
        )  # fmt: skip
    command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == before  # both bodies back byte for byte
        assert _version(conn) == PREVIOUS
        expect_sqlstate(conn, "GRD01", "SELECT audit_allowlist('fee_table')")
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == after
    # `alembic check` compares at head; 0054 sits on top and the ORM mirrors both
    command.upgrade(cfg, "head")
    command.check(cfg)  # the ORM mirrors the table, its keys, its FKs and its index


def test_rerun_after_the_fk_tail_times_out(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    """`tenant_memberships` held: the last FK (step 04) times out, the one transaction rolls back
    (no table, the previous bodies), and a rerun reaches head."""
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
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        tenant = f.tenant(conn)
        row = f.fee_table(conn, tenant, f.member(conn, tenant))
        before = _shape(conn)
    with pytest.raises(Exception, match="0051 downgrade refused"):
        command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert _shape(conn) == before
        conn.execute("DELETE FROM fee_tables WHERE id = %s", (row,))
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
        "pk_fee_tables",
        "uq_fee_tables_tenant_id_id",
        "uq_fee_tables_pair",
        "ix_fee_tables_updated_by",
    }
    fks = db.execute(
        "SELECT conname, confdeltype FROM pg_constraint WHERE conrelid = %s::regclass "
        "AND contype = 'f'",
        (f"public.{TABLE}",),
    ).fetchall()
    assert {str(r[0]): str(r[1]) for r in fks} == {
        "fk_fee_tables_tenant_id_tenants": "c",
        "fk_fee_tables_updated_by": "a",
    }


def test_checks_refuse_bad_rows(db: Conn) -> None:
    side = seed_tenant(db)
    t, m = side.tenant_id, side.user_id
    rules = Jsonb({"shape": "opaque"})
    for marketplace, category, value, version, constraint in (
        ("amazon_in", "kurta", rules, 1, "ck_fee_tables_marketplace"),
        ("Amazon", "kurta", rules, 1, "ck_fee_tables_marketplace"),
        ("amazon", "Kurta", rules, 1, "ck_fee_tables_category"),
        ("amazon", "k", rules, 1, "ck_fee_tables_category"),
        ("amazon", "x" * 65, rules, 1, "ck_fee_tables_category"),
        ("amazon", "kurta", Jsonb([]), 1, "ck_fee_tables_rules"),
        ("amazon", "kurta", Jsonb("x"), 1, "ck_fee_tables_rules"),
        ("amazon", "kurta", Jsonb({"blob": _incompressible(20)}), 1, "ck_fee_tables_rules"),
        ("amazon", "kurta", rules, 0, "ck_fee_tables_version"),
        ("amazon", "kurta", rules, -1, "ck_fee_tables_version"),
    ):
        expect_sqlstate(
            db, "23514", INSERT, (uuid4(), t, marketplace, category, value, version, m),
            constraint=constraint,
        )  # fmt: skip
    # every marketplace value is taken (Q48), and the rules are opaque: any object fits
    for market in Marketplace:
        db.execute(INSERT, (uuid4(), t, market.value, "kurta", rules, 1, m))
    db.execute(INSERT, (uuid4(), t, "amazon", "x" * 64, Jsonb({}), 1, m))
    db.execute(INSERT, (uuid4(), t, "amazon", "ab", Jsonb({"blob": _incompressible(8)}), 1, m))


def test_id_has_no_default(db: Conn) -> None:
    side = seed_tenant(db)
    expect_sqlstate(
        db, "23502",
        "INSERT INTO fee_tables (tenant_id, marketplace, category, rules, version, updated_by) "
        "VALUES (%s, 'amazon', 'kurta', '{}'::jsonb, 1, %s)",
        (side.tenant_id, side.user_id),
    )  # fmt: skip


def test_one_table_per_pair(db: Conn) -> None:
    side = seed_tenant(db)
    f.fee_table(db, side.tenant_id, side.user_id, category="kurta")
    with pytest.raises(psycopg.errors.UniqueViolation) as refused, db.transaction():
        f.fee_table(db, side.tenant_id, side.user_id, category="kurta")
    assert refused.value.diag.constraint_name == "uq_fee_tables_pair"
    # another marketplace, or another tenant, may hold the same category
    f.fee_table(db, side.tenant_id, side.user_id, marketplace="flipkart", category="kurta")
    other = seed_tenant(db)
    f.fee_table(db, other.tenant_id, other.user_id, category="kurta")


def test_updated_by_is_a_member_of_the_same_tenant(db: Conn) -> None:
    mine, theirs = seed_tenant(db), seed_tenant(db)
    for stranger in (theirs.user_id, f.user(db)):
        with pytest.raises(psycopg.errors.ForeignKeyViolation) as refused, db.transaction():
            f.fee_table(db, mine.tenant_id, stranger)
        assert refused.value.diag.constraint_name == "fk_fee_tables_updated_by"
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as refused, db.transaction():
        f.fee_table(db, uuid4(), mine.user_id)
    assert refused.value.diag.constraint_name in FKS


def test_read_roles_never_see_the_rules(db: Conn) -> None:
    for role in ("app_ro", "app_platform_ro"):
        assert not scalar(
            db, "SELECT has_column_privilege(%s, %s, 'rules', 'SELECT')", (role, TABLE)
        ), role
        for column in SHOWN:
            assert scalar(
                db, "SELECT has_column_privilege(%s, %s, %s, 'SELECT')", (role, TABLE, column)
            ), (role, column)
        for privilege in ("INSERT", "UPDATE", "DELETE"):
            assert not scalar(
                db, "SELECT has_table_privilege(%s, %s, %s)", (role, TABLE, privilege)
            ), (role, privilege)
    side = seed_tenant(db)
    f.fee_table(db, side.tenant_id, side.user_id)
    db.execute("SET ROLE app_platform_ro")
    try:
        expect_sqlstate(db, "42501", "SELECT rules FROM fee_tables")
        assert scalar(db, "SELECT count(*) FROM fee_tables WHERE tenant_id = %s",
                      (side.tenant_id,)) == 1  # fmt: skip
    finally:
        db.execute("RESET ROLE")


def test_app_rw_saves_the_rules_and_never_moves_or_deletes_a_table(db: Conn) -> None:
    side = seed_tenant(db)
    row = f.fee_table(db, side.tenant_id, side.user_id, category="kurta")
    teammate = f.member(db, side.tenant_id, "admin")
    other = seed_tenant(db)
    with as_app_rw(db, side.tenant_id):
        db.execute(
            "UPDATE fee_tables SET rules = %s, version = version + 1, updated_by = %s, "
            "updated_at = now() WHERE id = %s",
            (Jsonb({"shape": "changed"}), teammate, row),
        )
        for column, value in (
            ("tenant_id", other.tenant_id),
            ("marketplace", "flipkart"),
            ("category", "saree"),
            ("id", uuid4()),
            ("created_at", "2020-01-01T00:00:00Z"),
        ):
            expect_sqlstate(
                db, "42501", f"UPDATE fee_tables SET {column} = %s WHERE id = %s",  # noqa: S608
                (value, row),
            )  # fmt: skip
        expect_sqlstate(db, "42501", "DELETE FROM fee_tables WHERE id = %s", (row,))
        expect_sqlstate(db, "42501", "TRUNCATE fee_tables")
    assert db.execute(
        "SELECT version, updated_by, rules FROM fee_tables WHERE id = %s", (row,)
    ).fetchone() == (2, teammate, {"shape": "changed"})


def test_rls_hides_another_tenants_tables(db: Conn) -> None:
    mine, theirs = seed_tenant(db), seed_tenant(db)
    row = f.fee_table(db, theirs.tenant_id, theirs.user_id)
    with as_app_rw(db, mine.tenant_id):
        assert scalar(db, "SELECT count(*) FROM fee_tables") == 0
        expect_sqlstate(
            db, "42501", INSERT,
            (uuid4(), theirs.tenant_id, "amazon", "kurta", Jsonb({}), 1, theirs.user_id),
        )  # fmt: skip
        changed = db.execute("UPDATE fee_tables SET version = 9 WHERE id = %s", (row,))
        assert changed.rowcount == 0
        f.fee_table(db, mine.tenant_id, mine.user_id)
        assert scalar(db, "SELECT count(*) FROM fee_tables") == 1


def test_tenant_purge_order_ends_with_fee_tables(db: Conn) -> None:
    order = list(scalar(db, "SELECT purge_tenant_order()"))
    assert order.count(TABLE) == 1
    assert order[-1] == TABLE and order[-2] == "rules"
    assert order[:2] == ["photo_links", "image_candidates"]


def test_audit_allowlist_keeps_the_pair_the_version_and_a_digest_only(db: Conn) -> None:
    keep = scalar(db, "SELECT audit_allowlist('fee_table')")
    assert list(keep) == ["marketplace", "category", "version", "rules_digest"]


def test_an_account_purge_leaves_the_fee_tables(db: Conn) -> None:
    """Fee tables have no account: they stay when an account goes (v2-6 "fee_tables stay")."""
    side = seed_tenant(db)
    row = f.fee_table(db, side.tenant_id, side.user_id)
    db.execute(
        "SELECT purge_marketplace_account(%s, %s, force => true)", (side.tenant_id, side.account_id)
    )
    assert scalar(db, "SELECT count(*) FROM fee_tables WHERE id = %s", (row,)) == 1
