"""0048 (V2 Week 3, v2-7 P4) without a database: chained on 0047 (0050 sits on top); the purge order is
0047's plus exactly `category_requests` ahead of `products`, and its down file restores 0047's
body byte for byte; the account purge is untouched; every step has its down file; the table step
has no FK and the FK step locks `tenants` first; the read roles never see the words; app_rw holds
no DELETE and updates only the words, the key and the time; RLS is the 0005 template; the ORM
declares the same names."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from alembic.script import ScriptDirectory

ALEMBIC = Path(__file__).resolve().parents[2] / "alembic"
SQL = ALEMBIC / "sql" / "0048"
SQL_0047 = ALEMBIC / "sql" / "0047"
REVISION = "0048_v2_category_registry"


def _module() -> Any:
    import importlib.util

    path = ALEMBIC / "versions" / f"{REVISION}.py"
    spec = importlib.util.spec_from_file_location("rev_0048", path)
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


def test_chained_on_0047() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    # the Week 3 0050_v2_competitor_snapshots sits on top (`test_0050_sql_parity.py`)
    assert len(script.get_heads()) == 1
    assert REVISION in {r.revision for r in script.walk_revisions()}
    module = _module()
    assert module.revision == REVISION
    assert module.down_revision == "0047_v2_market_data"


def test_every_step_has_a_down_file_and_nothing_else_is_there() -> None:
    module = _module()
    files = {p.name for p in SQL.iterdir()}
    want = {f"{step}.{way}.sql" for step in module.STEPS for way in ("up", "down")}
    assert files == want


def test_purge_order_is_0047_plus_category_requests_before_products() -> None:
    head = _order(_read(SQL / "02_purge_order.up.sql"))
    parent = _order(_read(SQL_0047 / "02_purge_order.up.sql"))
    assert [t for t in head if t != "category_requests"] == parent
    assert head.count("category_requests") == 1
    assert head.index("category_requests") + 1 == head.index("product_colourways")
    assert head.index("category_requests") < head.index("products")
    # no FK target of the table may come before it (tenant_memberships is never in the array)
    assert "tenant_memberships" not in head
    # main's test_0018 prefix pin holds unchanged
    assert head[:2] == ["photo_links", "image_candidates"]
    up = _body(_read(SQL / "02_purge_order.up.sql"))
    added = "    'category_requests',\n"
    assert up.count(added) == 1
    assert up.replace(added, "") == _body(_read(SQL_0047 / "02_purge_order.up.sql"))


def test_purge_down_restores_0047_byte_for_byte() -> None:
    assert _body(_read(SQL / "02_purge_order.down.sql")) == _body(
        _read(SQL_0047 / "02_purge_order.up.sql")
    )


def test_account_purge_is_untouched() -> None:
    for path in SQL.iterdir():
        assert "purge_marketplace_account" not in _read(path), path.name


def test_table_step_has_no_fk_and_fk_step_locks_tenants_first() -> None:
    table = _read(SQL / "01_category_requests.up.sql")
    assert "REFERENCES" not in table
    fks = _read(SQL / "03_fks.up.sql")
    referenced = re.findall(r"REFERENCES public\.(\w+)", fks)
    assert referenced == ["tenants", "products", "tenant_memberships"]
    statements = [s for s in fks.split(";") if "ALTER TABLE" in s]
    assert len(statements) == 2 and "public.tenants" in statements[0]
    assert "public.tenants" not in statements[1]
    # only the tenant FK cascades; the purge deletes the requests before the products
    assert fks.count("ON DELETE") == 1 and "ON DELETE CASCADE" in statements[0]
    down = _read(SQL / "03_fks.down.sql")
    assert set(re.findall(r"DROP CONSTRAINT IF EXISTS (\w+)", down)) == set(
        re.findall(r"ADD CONSTRAINT (\w+)", fks)
    )


def test_read_roles_never_see_the_words() -> None:
    text = _read(SQL / "01_category_requests.up.sql")
    grant = text[text.index("GRANT SELECT (") : text.index("TO app_ro, app_platform_ro")]
    assert "words" not in grant
    assert grant.count("GRANT") == 1


def test_app_rw_updates_only_the_words_and_never_deletes() -> None:
    text = _read(SQL / "01_category_requests.up.sql")
    assert "REVOKE UPDATE, DELETE, TRUNCATE ON public.category_requests FROM app_rw" in text
    assert (
        "GRANT UPDATE (words, words_key, updated_at) ON public.category_requests TO app_rw" in text
    )
    assert "GRANT DELETE" not in text


def test_rls_is_forced_on_the_0005_template() -> None:
    text = _read(SQL / "01_category_requests.up.sql")
    assert "ALTER TABLE public.category_requests ENABLE ROW LEVEL SECURITY;" in text
    assert "ALTER TABLE public.category_requests FORCE ROW LEVEL SECURITY;" in text
    assert set(re.findall(r"CREATE POLICY (\w+) ON public\.category_requests", text)) == {
        "t_tenant",
        "t_platform",
        "t_migrator",
    }
    assert "tenant_id = (SELECT public.app_tenant_id())" in text


def test_words_checks_bound_the_length_and_refuse_control_characters() -> None:
    text = _read(SQL / "01_category_requests.up.sql")
    assert "char_length(words) BETWEEN 1 AND 120 AND words !~ '[[:cntrl:]]'" in text
    assert "char_length(words_key) BETWEEN 1 AND 360" in text


def test_colons_are_escaped_for_text() -> None:
    """`[[:cntrl:]]` reaches the database as written, never as a `:cntrl` bind."""
    module = _module()
    executed: list[Any] = []
    module.op = type("Op", (), {"execute": staticmethod(executed.append)})()
    module._run_sql("01_category_requests.up.sql")
    (clause,) = executed
    assert clause._bindparams == {}
    assert "[[:cntrl:]]" in str(clause)


def test_orm_declares_the_same_names() -> None:
    from app.db.models.catalog import CategoryRequest

    table: Any = CategoryRequest.__table__
    sql = _read(SQL / "01_category_requests.up.sql") + _read(SQL / "03_fks.up.sql")
    names = {c.name for c in table.constraints if c.name} | {i.name for i in table.indexes}
    in_sql = set(re.findall(r"(?:CONSTRAINT|INDEX) ((?:fk|uq|pk|ix)_category_requests\w*)", sql))
    assert names == in_sql
    assert set(table.c.keys()) == {
        "id",
        "tenant_id",
        "product_id",
        "words",
        "words_key",
        "created_by",
        "created_at",
        "updated_at",
    }


def test_downgrade_refuses_while_requests_exist() -> None:
    refuse = _module().REFUSE
    assert "FROM public.category_requests" in refuse
    assert "ERRCODE = 'GRD01'" in refuse


# ---- the staff aggregate (v2-7 CODE-PLAN B7): the only read of the words_key ----

COUNTS = "public.category_request_counts(timestamptz)"


def test_counts_function_is_the_last_step() -> None:
    assert _module().STEPS[-1] == "04_category_request_counts"


def test_counts_function_is_a_pinned_definer_for_the_platform_role_only() -> None:
    text = _body(_read(SQL / "04_category_request_counts.up.sql"))
    head = text[text.index("CREATE FUNCTION") : text.index("BEGIN ATOMIC")]
    assert "SECURITY DEFINER" in head
    assert "STABLE" in head
    assert "SET search_path = pg_catalog, public, pg_temp" in head
    # the result names no tenant, product or member
    returns = head[head.index("RETURNS TABLE (") : head.index(")", head.index("RETURNS TABLE ("))]
    assert re.findall(r"(\w+) (?:text|bigint)", returns) == ["words_key", "requests", "tenants"]
    assert f"REVOKE ALL ON FUNCTION {COUNTS} FROM PUBLIC;" in text
    grants = re.findall(r"GRANT EXECUTE ON FUNCTION (\S+) TO (\w+);", text)
    assert grants == [(COUNTS, "app_platform_ro")]


def test_counts_function_shows_shared_keys_and_folds_the_rest() -> None:
    body = _body(_read(SQL / "04_category_request_counts.up.sql"))
    assert "count(DISTINCT r.tenant_id) >= 2" in body
    assert "'(other, single tenant)'" in body
    assert "created_at >= since" in body


def test_counts_function_down_drops_it() -> None:
    down = _read(SQL / "04_category_request_counts.down.sql")
    assert f"DROP FUNCTION {COUNTS};" in down
