"""0051 (V2 Week 4, v2-6 PROFIT-06a..c) without a database: chained on 0052 (0054 sits on top); the tenant
purge order is 0050's plus exactly `fee_tables` last, the audit allow-list is 0046's plus exactly
the `fee_table` entry, and both down files restore the previous bodies byte for byte; the account
purge is untouched; every step has its down file; the table step has no FK and no seeded row, and
the FK step locks `tenants` first; the marketplace CHECK is the 5 `Marketplace` values (Q48) and
the category CHECK is the `Slug` pattern (Q49); `rules` is an opaque object of at most 16 KiB and
`id` has no default; the read roles never see `rules`; app_rw updates only the rules, version,
who and when, and never deletes; RLS is the 0005 template; the ORM declares the same names."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from alembic.script import ScriptDirectory

ALEMBIC = Path(__file__).resolve().parents[2] / "alembic"
SQL = ALEMBIC / "sql" / "0051"
SQL_0050 = ALEMBIC / "sql" / "0050"
SQL_0046 = ALEMBIC / "sql" / "0046"
REVISION = "0051_v2_fee_tables"
TABLE_SQL = SQL / "01_fee_tables.up.sql"
ENTRY = "    WHEN 'fee_table' THEN ARRAY['marketplace', 'category', 'version', 'rules_digest']\n"


def _module() -> Any:
    import importlib.util

    path = ALEMBIC / "versions" / f"{REVISION}.py"
    spec = importlib.util.spec_from_file_location("rev_0051", path)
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


def _code(text: str) -> str:
    """The SQL without any `--` comment, so a word in a comment never passes a check."""
    return "\n".join(line.split("--", 1)[0] for line in text.splitlines())


def test_chained_on_0052() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    # the V2 Week 2 0054_v2_product_research sits on top (`test_0054_sql_parity.py`)
    assert len(script.get_heads()) == 1
    assert REVISION in {r.revision for r in script.walk_revisions()}
    module = _module()
    assert module.revision == REVISION
    assert module.down_revision == "0052_v2_fix_not_applied"  # re-parented: 0052 shipped first


def test_every_step_has_a_down_file_and_nothing_else_is_there() -> None:
    module = _module()
    files = {p.name for p in SQL.iterdir()}
    want = {f"{step}.{way}.sql" for step in module.STEPS for way in ("up", "down")}
    assert files == want
    assert module.STEPS[-1] == "04_fks"


def test_downgrade_refuses_while_fee_tables_exist() -> None:
    refuse = _module().REFUSE
    assert "FROM public.fee_tables" in refuse
    assert "ERRCODE = 'GRD01'" in refuse


def test_colons_are_escaped_for_text() -> None:
    module = _module()
    executed: list[Any] = []
    module.op = type("Op", (), {"execute": staticmethod(executed.append)})()
    for step in module.STEPS:
        module._run_sql(f"{step}.up.sql")
    assert len(executed) == len(module.STEPS)
    for clause in executed:
        assert clause._bindparams == {}


# ---- the audit allow-list (02) ----


def test_audit_allowlist_is_0046_plus_the_fee_table_entry() -> None:
    up = _body(_read(SQL / "02_audit_allowlist.up.sql"))
    assert up.count(ENTRY) == 1
    assert up.replace(ENTRY, "") == _body(_read(SQL_0046 / "03_audit_allowlist.up.sql"))


def test_audit_allowlist_down_restores_0046_byte_for_byte() -> None:
    assert _body(_read(SQL / "02_audit_allowlist.down.sql")) == _body(
        _read(SQL_0046 / "03_audit_allowlist.up.sql")
    )


def test_no_later_revision_restated_the_allowlist() -> None:
    """0046 is the body 0051 restates: 0047, 0048 and 0050 never touched it."""
    for revision in ("0047", "0048", "0050"):
        for path in (ALEMBIC / "sql" / revision).iterdir():
            assert "audit_allowlist" not in _read(path), path


def test_the_audit_entry_never_keeps_the_rules() -> None:
    keys = re.findall(r"'(\w+)'", ENTRY.split("ARRAY", 1)[1])
    assert "rules" not in keys
    assert keys == ["marketplace", "category", "version", "rules_digest"]


def test_fee_table_is_an_audited_entity() -> None:
    from app.repositories.audit import AUDITED_ENTITIES

    assert "fee_table" in AUDITED_ENTITIES


# ---- the purges (03) ----


def test_purge_order_is_0050_plus_fee_tables_last() -> None:
    head = _order(_read(SQL / "03_purge_order.up.sql"))
    parent = _order(_read(SQL_0050 / "02_purge_order.up.sql"))
    assert head == [*parent, "fee_tables"]
    assert head[:2] == ["photo_links", "image_candidates"]
    up = _body(_read(SQL / "03_purge_order.up.sql"))
    old = "'invitations', 'rules'];\n"
    new = "'invitations', 'rules',\n    'fee_tables'];\n"
    assert up.count(new) == 1
    assert up.replace(new, old) == _body(_read(SQL_0050 / "02_purge_order.up.sql"))


def test_purge_down_restores_0050_byte_for_byte() -> None:
    assert _body(_read(SQL / "03_purge_order.down.sql")) == _body(
        _read(SQL_0050 / "02_purge_order.up.sql")
    )


def test_account_purge_is_untouched() -> None:
    """Fee tables have no account: they stay when an account goes (v2-6 "fee_tables stay")."""
    for path in SQL.iterdir():
        assert "purge_marketplace_account" not in _read(path), path.name


# ---- the table (01) and its FKs (04) ----


def test_table_step_has_no_fk_and_fk_step_locks_tenants_first() -> None:
    assert "REFERENCES" not in _read(TABLE_SQL)
    fks = _read(SQL / "04_fks.up.sql")
    assert re.findall(r"REFERENCES public\.(\w+)", fks) == ["tenants", "tenant_memberships"]
    statements = [s for s in fks.split(";") if "ALTER TABLE" in s]
    assert len(statements) == 2 and "public.tenants" in statements[0]
    assert "ON DELETE CASCADE" in statements[0]
    # the membership FK is NO ACTION (a membership is only deactivated, never deleted)
    assert "ON DELETE" not in statements[1]
    assert "REFERENCES public.tenant_memberships (tenant_id, user_id)" in statements[1]
    down = _read(SQL / "04_fks.down.sql")
    assert set(re.findall(r"DROP CONSTRAINT IF EXISTS (\w+)", down)) == set(
        re.findall(r"ADD CONSTRAINT (\w+)", fks)
    )


def test_nothing_is_seeded_and_no_money_column() -> None:
    """Q37: tenant-owned, no seeded rates. The rules are opaque jsonb, never a number column."""
    for path in SQL.iterdir():
        code = _code(_read(path))
        assert "INSERT" not in code.upper(), path.name
        assert "COPY " not in code.upper(), path.name
    table = _code(_read(TABLE_SQL)).lower()
    for word in ("numeric", "paise", "bigint", "money", "bps", "rate"):
        assert word not in table, word


def test_marketplace_check_is_every_marketplace_value() -> None:
    from mkos_schemas.enums import Marketplace

    text = _read(TABLE_SQL)
    check = re.search(r"marketplace IN \(([^)]*)\)", text)
    assert check is not None
    assert re.findall(r"'(\w+)'", check.group(1)) == [m.value for m in Marketplace]


def test_category_check_is_the_slug_pattern() -> None:
    from mkos_schemas.base import Slug
    from pydantic import TypeAdapter

    pattern = TypeAdapter(Slug).json_schema()["pattern"]
    assert pattern == "^[a-z0-9_]{2,64}$"
    assert f"category ~ '{pattern}'" in _read(TABLE_SQL)


def test_rules_is_an_opaque_object_of_at_most_16_kib() -> None:
    text = _read(TABLE_SQL)
    assert "jsonb_typeof(rules) = 'object' AND pg_column_size(rules) <= 16384" in text
    # nothing inside the rules is checked here: the API model checks the shape
    assert "rules ->" not in text and "rules->" not in text and "jsonb_path" not in text


def test_version_starts_at_one_and_id_has_no_default() -> None:
    text = _read(TABLE_SQL)
    assert "CONSTRAINT ck_fee_tables_version CHECK (version >= 1)" in text
    assert re.search(r"^  id uuid NOT NULL,$", text, re.MULTILINE)
    assert "gen_random_uuid" not in text
    assert "CONSTRAINT uq_fee_tables_pair UNIQUE (tenant_id, marketplace, category)" in text


def test_read_roles_never_see_the_rules() -> None:
    text = _read(TABLE_SQL)
    grant = text[text.index("GRANT SELECT (") : text.index("TO app_ro, app_platform_ro")]
    columns = set(re.findall(r"\w+", grant[grant.index("(") : grant.index(")")]))
    assert "rules" not in columns
    assert columns == {
        "id", "tenant_id", "marketplace", "category", "version", "updated_by", "updated_at",
        "created_at",
    }  # fmt: skip


def test_app_rw_updates_only_the_rules_version_who_and_when_and_never_deletes() -> None:
    text = _read(TABLE_SQL)
    assert re.findall(r"REVOKE ([A-Z, ]+) ON public\.fee_tables", text) == [
        "UPDATE, DELETE, TRUNCATE"
    ]
    grants = re.findall(r"GRANT UPDATE \(([^)]*)\) ON public\.fee_tables TO app_rw;", text)
    assert grants == ["rules, version, updated_by, updated_at"]
    # so tenant_id, marketplace and category never change after the insert
    for column in ("tenant_id", "marketplace", "category", "id", "created_at"):
        assert column not in grants[0].split(", ")
    assert "GRANT DELETE" not in text


def test_rls_is_forced_on_the_0005_template() -> None:
    text = _read(TABLE_SQL)
    assert "ALTER TABLE public.fee_tables ENABLE ROW LEVEL SECURITY;" in text
    assert "ALTER TABLE public.fee_tables FORCE ROW LEVEL SECURITY;" in text
    assert set(re.findall(r"CREATE POLICY (\w+) ON public\.fee_tables", text)) == {
        "t_tenant",
        "t_platform",
        "t_migrator",
    }
    assert "tenant_id = (SELECT public.app_tenant_id())" in text


def test_orm_declares_the_same_names() -> None:
    from app.db.models.market import FeeTable

    table: Any = FeeTable.__table__
    sql = _read(TABLE_SQL) + _read(SQL / "04_fks.up.sql")
    names = {c.name for c in table.constraints if c.name} | {i.name for i in table.indexes}
    in_sql = set(re.findall(r"(?:CONSTRAINT|INDEX) ((?:fk|uq|pk|ix)_fee_tables\w*)", sql))
    assert names == in_sql
    assert set(table.c.keys()) == {
        "id", "tenant_id", "marketplace", "category", "rules", "version", "updated_by",
        "updated_at", "created_at",
    }  # fmt: skip
    assert table.c.id.server_default is None
    ondelete = {fk.name: fk.ondelete for fk in table.foreign_key_constraints}
    assert ondelete == {
        "fk_fee_tables_tenant_id_tenants": "CASCADE",
        "fk_fee_tables_updated_by": None,
    }
