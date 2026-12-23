"""Revision 0053_v2_unknown_codes (ERR-01; DATABASE.md Appendix I): the single head, the round trip
back to the 0022 view and its grants, and what the staff read shows: codes, counts and dates, never
text or an id, and never to app_rw."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import ScratchDb, expect_sqlstate
from .integrity_support import scalar

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

Conn = psycopg.Connection[tuple[Any, ...]]
MakeConfig = Callable[[Path | None], Config]
PREVIOUS = "0051_v2_fee_tables"
REVISION = "0053_v2_unknown_codes"
VIEW = "public.marketplace_error_catalog"
FUNCTION = "public.snapshot_unknown_codes()"


def _shape(conn: Conn) -> dict[str, Any]:
    one = "SELECT {} FROM pg_class WHERE oid = to_regclass(%s)"
    return {
        "view": scalar(conn, "SELECT pg_get_viewdef(to_regclass(%s))", (VIEW,)),
        "options": scalar(conn, one.format("reloptions"), (VIEW,)),
        "grants": sorted(
            str(scalar(conn, one.format("relacl::text"), (VIEW,))).strip("{}").split(",")
        ),
        "function": scalar(conn, "SELECT to_regprocedure(%s) IS NOT NULL", (FUNCTION,)),
    }


def test_single_head_chained_on_0051() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    assert script.get_heads() == [REVISION]
    rev = script.get_revision(REVISION)
    assert rev is not None and rev.down_revision == PREVIOUS


def test_upgrade_downgrade_upgrade(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    cfg = alembic_env(None)

    def shape() -> dict[str, Any]:
        with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
            return _shape(conn)

    command.upgrade(cfg, PREVIOUS)
    before = shape()
    assert before["function"] is False and "from_snapshot" not in before["view"]
    command.upgrade(cfg, REVISION)
    after = shape()
    assert after["function"] is True and "from_snapshot" in after["view"]
    for same in ("options", "grants"):  # CREATE OR REPLACE kept both
        assert after[same] == before[same], same
    assert after["options"] == ["security_invoker=true"]
    command.downgrade(cfg, PREVIOUS)
    assert shape() == before
    command.upgrade(cfg, REVISION)
    assert shape() == after
    command.check(cfg)


def _snapshot(db: Conn, errors: Any, *, tenant: Any = None, **columns: Any) -> Any:
    tenant = tenant or f.tenant(db)
    f.listing_snapshot(
        db,
        tenant,
        f.marketplace_account(db, tenant),
        normalised_errors=None if errors is None else Jsonb(errors),
        **columns,
    )
    return tenant


def _item(code: Any, error_class: str = "unknown") -> dict[str, Any]:
    return {
        "marketplace": "amazon", "raw_code": code, "raw_text": "seller words",
        "error_code": "MARKETPLACE_UNKNOWN_ERROR", "error_class": error_class,
    }  # fmt: skip


def test_the_function_returns_codes_and_counts_only(db: Conn) -> None:
    _snapshot(db, [_item("991"), _item("a code with words"), _item("none"), _item("992", "x")])
    _snapshot(db, [_item("991")], seller_sku="S-1")
    _snapshot(db, None)
    _snapshot(db, [])
    with db.transaction():
        db.execute("SET LOCAL ROLE app_platform_ro")
        found = db.execute("SELECT * FROM snapshot_unknown_codes()")
        names = [d.name for d in found.description or ()]
        rows = found.fetchall()
    assert names == [
        "marketplace", "marketplace_code", "error_code", "listings", "occurrences", "tenants",
        "first_seen", "last_seen",
    ]  # fmt: skip
    assert [r[:6] for r in rows] == [("amazon", "991", "MARKETPLACE_UNKNOWN_ERROR", 2, 2, 2)]


def test_a_code_the_map_now_names_is_left_out(db: Conn) -> None:
    _snapshot(db, [_item("993"), _item("994")])
    db.execute(
        "INSERT INTO marketplace_error_map (marketplace, match_on, raw_value, version, error_code,"
        " error_class, retry_class, severity, auto_fixable, plain_text, enabled) VALUES"
        " ('amazon', 'code', '993', 1, 'INVALID_VALUE', 'invalid_value', 'user_action', 'error',"
        " false, 'x', true)"
    )
    codes = [r[0] for r in db.execute("SELECT marketplace_code FROM snapshot_unknown_codes()")]
    assert codes == ["994"]


def test_only_staff_may_read_it_and_the_column_stays_closed(db: Conn) -> None:
    _snapshot(db, [_item("995")])
    for role, query in (
        ("app_rw", "SELECT * FROM snapshot_unknown_codes()"),
        ("app_rw", "SELECT * FROM marketplace_error_catalog"),
        ("app_platform_ro", "SELECT normalised_errors FROM listing_snapshots"),
        ("app_ro", "SELECT normalised_errors FROM listing_snapshots"),
    ):
        with db.transaction():
            db.execute(f"SET LOCAL ROLE {role}")
            expect_sqlstate(db, "42501", query)
