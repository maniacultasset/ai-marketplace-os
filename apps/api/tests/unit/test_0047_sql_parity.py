"""0047 (V2 Week 2) without a database: the purge bodies are 0046's plus exactly the new table,
each down file restores 0046's body byte for byte, every step has its down file, A2 validates
exactly the A1a CHECKs and the A1b FKs, the new table carries 0042/07's append-only triggers,
its FKs come only in step 04 (tenants first) and the ORM declares the same names."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

ALEMBIC = Path(__file__).resolve().parents[2] / "alembic"
SQL = ALEMBIC / "sql" / "0047"
SQL_0046 = ALEMBIC / "sql" / "0046"
SQL_0042 = ALEMBIC / "sql" / "0042"


def _module() -> Any:
    import importlib.util

    path = ALEMBIC / "versions" / "0047_v2_market_data.py"
    spec = importlib.util.spec_from_file_location("rev_0047", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _body(text: str) -> str:
    """The file without its leading header comment."""
    lines = text.splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines) if not line.startswith("--"))
    return "".join(lines[start:])


def _order(text: str) -> list[str]:
    array = text[text.index("ARRAY[") : text.index("];")]
    return re.findall(r"'([a-z_]+)'", array)


def test_chained_on_0049() -> None:
    # 0049 changes no purge body, so the purges below still start from 0046's
    module = _module()
    assert module.revision == "0047_v2_market_data"
    assert module.down_revision == "0049_v2_unknown_scan_refresh"


def test_every_step_has_a_down_file_and_nothing_else_is_there() -> None:
    module = _module()
    files = {p.name for p in SQL.iterdir()}
    want = {f"{step}.{way}.sql" for step in module.STEPS for way in ("up", "down")}
    assert files == want


def test_purge_order_is_0046_plus_keyword_sets_before_health_check_results() -> None:
    head = _order(_read(SQL / "02_purge_order.up.sql"))
    parent = _order(_read(SQL_0046 / "08_purge_order.up.sql"))
    assert [t for t in head if t != "listing_keyword_sets"] == parent
    assert head.count("listing_keyword_sets") == 1
    assert head.index("listing_keyword_sets") + 1 == head.index("health_check_results")
    # it goes before everything it references
    for target in ("health_scans", "listing_snapshots", "listing_versions", "listings"):
        assert head.index("listing_keyword_sets") < head.index(target), target
    # main's test_0018 prefix pin holds unchanged
    assert head[:2] == ["photo_links", "image_candidates"]
    up = _body(_read(SQL / "02_purge_order.up.sql"))
    added = "    'listing_keyword_sets',\n"
    assert up.count(added) == 1
    assert up.replace(added, "") == _body(_read(SQL_0046 / "08_purge_order.up.sql"))


def test_account_purge_is_0046_plus_one_block() -> None:
    up = _body(_read(SQL / "03_account_purge.up.sql"))
    parent = _body(_read(SQL_0046 / "09_account_purge.up.sql"))
    block = up[up.index("  -- 0047:") : up.index("  -- 0046:")]
    assert up.replace(block, "") == parent
    assert block.count("DELETE FROM") == 1
    assert "DELETE FROM public.listing_keyword_sets k" in block
    assert "WHERE k.tenant_id = t" in block
    assert "jsonb_build_object('listing_keyword_sets', n)" in block
    # after the doomed scans are collected, before any scan, snapshot or fix delete
    assert up.index("INTO scans FROM doomed_scans d;") < up.index("  -- 0047:")
    for later in (
        "DELETE FROM public.fix_events",
        "DELETE FROM public.health_scans",
        "DELETE FROM public.listing_snapshots",
    ):
        assert up.index("  -- 0047:") < up.index(later), later


@pytest.mark.parametrize(
    ("down", "parent"),
    [
        ("02_purge_order.down.sql", "08_purge_order.up.sql"),
        ("03_account_purge.down.sql", "09_account_purge.up.sql"),
    ],
)
def test_down_files_restore_0046_byte_for_byte(down: str, parent: str) -> None:
    assert _body(_read(SQL / down)) == _body(_read(SQL_0046 / parent))


def test_a2_validates_exactly_the_a1_constraints() -> None:
    module = _module()
    checks = [name for _t, _c, constraints in module.HOT for name, _d in constraints]
    fks = [name for _t, name, _d in module.HOT_FKS]
    validated = [s.rsplit(" ", 1)[-1] for s in module._a2_statements()]
    assert validated == checks + fks
    assert checks == ["ck_listing_issues_acknowledged"]
    assert fks == ["fk_listing_issues_acknowledged_by_user_id"]


def test_a1a_touches_listing_issues_only_and_a1b_never_drops() -> None:
    module = _module()
    (a1a,) = module._a1_statements()
    assert a1a.startswith("ALTER TABLE public.listing_issues ")
    assert "FOREIGN KEY" not in a1a
    for statement in module._a1b_statements():
        assert "DROP" not in statement
        assert "IF NOT EXISTS (SELECT 1 FROM pg_constraint" in statement
        assert "NOT VALID" in statement
        assert "REFERENCES public.tenant_memberships (tenant_id, user_id)" in statement


def test_a3_builds_the_event_index_concurrently() -> None:
    module = _module()
    statements = module._a3_statements()
    assert "NOT i.indisvalid" in statements[0]
    create = next(s for s in statements if s.startswith("CREATE INDEX"))
    assert create == (
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_listing_snapshots_account_created "
        "ON public.listing_snapshots (tenant_id, marketplace_account_id, created_at)"
    )
    assert statements.index(create) == statements.index("SET lock_timeout = '0'") + 2


def test_append_only_triggers_equal_0042s() -> None:
    def triggers(text: str) -> set[tuple[str, str]]:
        return set(
            re.findall(
                r"CREATE TRIGGER (\w+) (BEFORE [A-Z ]+?) ON public\.\w+\s", text, re.MULTILINE
            )
        )

    guard = triggers(_read(SQL_0042 / "07_append_only_guard.up.sql"))
    ours = triggers(_read(SQL / "01_listing_keyword_sets.up.sql"))
    assert ours == guard
    assert {name for name, _when in ours} == {
        "listing_health_append_only",
        "listing_health_append_only_truncate",
    }


def test_table_step_has_no_fk_and_fk_step_locks_tenants_first() -> None:
    table = _read(SQL / "01_listing_keyword_sets.up.sql")
    assert "REFERENCES" not in table
    fks = _read(SQL / "04_fks.up.sql")
    referenced = re.findall(r"REFERENCES public\.(\w+)", fks)
    assert referenced == [
        "tenants",
        "listings",
        "listing_versions",
        "listing_versions",
        "listing_snapshots",
        "health_scans",
    ]
    statements = [s for s in fks.split(";") if "ALTER TABLE" in s]
    assert len(statements) == 2 and "public.tenants" in statements[0]
    assert "public.tenants" not in statements[1]


def test_read_roles_never_see_engine_text() -> None:
    text = _read(SQL / "01_listing_keyword_sets.up.sql")
    grant = text[text.index("GRANT SELECT (") : text.index("TO app_ro, app_platform_ro")]
    assert "clusters" not in grant and "coverage" not in grant
    assert "REVOKE UPDATE, DELETE, TRUNCATE ON public.listing_keyword_sets FROM app_rw" in text


def test_shape_checks_carry_no_closed_keyword_list() -> None:
    """The keyword `source` list and the demand rule live in the contract and the store hook
    (design 2.3): no jsonpath, no source value in the DB CHECKs."""
    text = _read(SQL / "01_listing_keyword_sets.up.sql")
    assert "jsonb_path" not in text
    for word in ("source", "volume", "external_demand", "provider"):
        assert re.search(rf"CHECK[^;]*{word}", text) is None, word


def test_orm_declares_the_same_names() -> None:
    from app.db.models.issues import ListingIssue
    from app.db.models.listing_health import ListingSnapshot
    from app.db.models.market import ListingKeywordSet

    table: Any = ListingKeywordSet.__table__
    issues: Any = ListingIssue.__table__
    snapshots: Any = ListingSnapshot.__table__
    sql = _read(SQL / "01_listing_keyword_sets.up.sql") + _read(SQL / "04_fks.up.sql")
    names = {c.name for c in table.constraints if c.name} | {i.name for i in table.indexes}
    in_sql = set(re.findall(r"(?:CONSTRAINT|INDEX) ((?:fk|uq|pk|ix)_listing_keyword_sets\w*)", sql))
    assert names == in_sql
    assert "fk_listing_issues_acknowledged_by_user_id" in {c.name for c in issues.constraints}
    assert {"acknowledged_at", "acknowledged_by_user_id"} <= set(issues.c.keys())
    assert "ix_listing_snapshots_account_created" in {i.name for i in snapshots.indexes}


def test_downgrade_refuses_while_week2_rows_exist() -> None:
    refuse = _module().REFUSE
    assert "FROM public.listing_keyword_sets" in refuse
    assert "acknowledged_at IS NOT NULL" in refuse
    assert "ERRCODE = 'GRD01'" in refuse
