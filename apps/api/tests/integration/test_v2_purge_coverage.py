"""W4-R07 over the migrated database (the head): the purge functions cover every V2 table.

The V2 tables come from the SQL files (tests/support/v2_purge.py); the FKs, the purge order and
the account purge body come from the catalog, so a table or FK added outside the SQL files is
still seen. The same rules on the files alone: tests/unit/test_v2_purge_coverage.py."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from tests.support import v2_purge as v

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

Conn = psycopg.Connection[tuple[Any, ...]]

# confdeltype: a = NO ACTION, r = RESTRICT, c = CASCADE, n = SET NULL, d = SET DEFAULT
FKS = """
SELECT c.conname, src.relname, dst.relname, c.confdeltype::text
FROM pg_constraint c
JOIN pg_class src ON src.oid = c.conrelid
JOIN pg_class dst ON dst.oid = c.confrelid
JOIN pg_namespace n ON n.oid = src.relnamespace
WHERE c.contype = 'f' AND n.nspname = 'public'
"""


def _tenant_tables(db: Conn) -> set[str]:
    rows = db.execute(
        "SELECT table_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND column_name = 'tenant_id'"
    ).fetchall()
    return {str(r[0]) for r in rows}


def _account_purge(db: Conn) -> str:
    row = db.execute(
        "SELECT pg_get_functiondef(p.oid) FROM pg_proc p "
        "JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'public' AND p.proname = 'purge_marketplace_account'"
    ).fetchone()
    assert row is not None
    # the stored source keeps its `--` comments: drop them, as the file check does
    return "\n".join(line.split("--", 1)[0] for line in str(row[0]).splitlines())


def _v2_tenant_tables(db: Conn) -> set[str]:
    """The V2 tables the database gives a tenant_id; each must match the SQL files' view."""
    files = v.v2_tables()
    present = _tenant_tables(db) & set(files)
    assert present == {name for name, has_tenant in files.items() if has_tenant}
    return present


def test_every_v2_tenant_table_is_in_the_tenant_purge(db: Conn) -> None:
    row = db.execute("SELECT purge_tenant_order()").fetchone()
    assert row is not None
    order = set(row[0])
    missing = _v2_tenant_tables(db) - order
    assert not missing, missing


def test_the_account_purge_covers_every_v2_table_that_points_at_a_doomed_row(db: Conn) -> None:
    deleted = v.deleted_by(_account_purge(db))
    doomed = v.PURGE_TARGETS | deleted
    v2 = _v2_tenant_tables(db)
    linked: dict[str, set[str]] = {}
    for _name, table, target, action in db.execute(FKS).fetchall():
        if table in v2 and target in doomed:
            linked.setdefault(str(table), set()).add(str(action))
    assert {"comparables", "listing_snapshots", "batch_items"} <= set(linked)
    for table, actions in linked.items():
        if table in v.CLEARED_BY_FK:
            assert table not in deleted, table
            assert actions <= {"n", "c"}, (table, actions)
        else:
            assert table in deleted, table
    for table in v.ACCOUNT_PURGE_EXCEPTIONS:
        assert table in v2 and table not in linked and table not in deleted, table
    assert v2 - set(linked) == set(v.ACCOUNT_PURGE_EXCEPTIONS), v2 - set(linked)
