"""0050 (V2 Week 3, v2-6 W3CA-08, 10, 11) without a database: chained on 0048 (0054 is the head); the
tenant purge order is 0048's plus exactly `comparables` right after `listing_keyword_sets`, the
account purge is 0047's plus one counted `comparables` DELETE before the job, listing and account
deletes, and both down files restore the previous bodies byte for byte; every step has its down
file; the table step has no FK and the FK step locks `tenants` first; no gaps column; the read
roles never see the items, own item, query or pricing; app_rw holds DELETE and no UPDATE; RLS is
the 0005 template; the ORM declares the same names, with what 0054 added on top."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, get_args

from alembic.script import ScriptDirectory

ALEMBIC = Path(__file__).resolve().parents[2] / "alembic"
SQL = ALEMBIC / "sql" / "0050"
SQL_0048 = ALEMBIC / "sql" / "0048"
SQL_0047 = ALEMBIC / "sql" / "0047"
SQL_0054 = ALEMBIC / "sql" / "0054"
REVISION = "0050_v2_competitor_snapshots"
TABLE_SQL = SQL / "01_comparables.up.sql"


def _module() -> Any:
    import importlib.util

    path = ALEMBIC / "versions" / f"{REVISION}.py"
    spec = importlib.util.spec_from_file_location("rev_0050", path)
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


def test_chained_on_0048() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    # 0052_v2_fix_not_applied sits on top, then 0051_v2_fee_tables, then 0054_v2_product_research
    # (`test_0052_sql_parity.py`, `test_0051_sql_parity.py`, `test_0054_sql_parity.py`)
    assert len(script.get_heads()) == 1
    assert REVISION in {r.revision for r in script.walk_revisions()}
    module = _module()
    assert module.revision == REVISION
    assert module.down_revision == "0048_v2_category_registry"


def test_every_step_has_a_down_file_and_nothing_else_is_there() -> None:
    module = _module()
    files = {p.name for p in SQL.iterdir()}
    want = {f"{step}.{way}.sql" for step in module.STEPS for way in ("up", "down")}
    assert files == want
    assert module.STEPS[-1] == "04_fks"


# ---- the tenant purge (02) ----


def test_purge_order_is_0048_plus_comparables_after_the_keyword_sets() -> None:
    head = _order(_read(SQL / "02_purge_order.up.sql"))
    parent = _order(_read(SQL_0048 / "02_purge_order.up.sql"))
    assert [t for t in head if t != "comparables"] == parent
    assert head.count("comparables") == 1
    assert head.index("listing_keyword_sets") + 1 == head.index("comparables")
    # ahead of every table it references
    for target in ("job_runs", "health_scans", "listings", "marketplace_accounts"):
        assert head.index("comparables") < head.index(target), target
    assert head[:2] == ["photo_links", "image_candidates"]
    up = _body(_read(SQL / "02_purge_order.up.sql"))
    added = "    'comparables',\n"
    assert up.count(added) == 1
    assert up.replace(added, "") == _body(_read(SQL_0048 / "02_purge_order.up.sql"))


def test_purge_down_restores_0048_byte_for_byte() -> None:
    assert _body(_read(SQL / "02_purge_order.down.sql")) == _body(
        _read(SQL_0048 / "02_purge_order.up.sql")
    )


# ---- the account purge (03) ----


# the refresh-job branch 0050 adds to the lease check and to the job delete (a competitor
# refresh keeps listing_id NULL; its listing is its entity_id)
LEASE_0047 = (
    "WHERE j.tenant_id = t AND j.listing_id = ANY (doomed) AND j.status = 'running'\n"
    "                AND j.lease_expires_at > now()) THEN"
)
LEASE_0050 = (
    "WHERE j.tenant_id = t\n"
    "                AND (j.listing_id = ANY (doomed)\n"
    "                     OR (j.entity_type = 'competitor_refresh' AND j.entity_id = ANY (doomed)))\n"
    "                AND j.status = 'running'\n"
    "                AND j.lease_expires_at > now()) THEN"
)
JOBS_0047 = "DELETE FROM public.job_runs j WHERE j.tenant_id = t AND j.listing_id = ANY (doomed);"
JOBS_0050 = (
    "DELETE FROM public.job_runs j\n"
    "   WHERE j.tenant_id = t\n"
    "     AND (j.listing_id = ANY (doomed)\n"
    "          OR (j.entity_type = 'competitor_refresh' AND j.entity_id = ANY (doomed)));"
)


def test_account_purge_is_0047_plus_the_comparables_delete_and_refresh_jobs() -> None:
    parent = _read(SQL_0047 / "03_account_purge.up.sql")
    body = parent[parent.index("CREATE OR REPLACE FUNCTION") :]
    head = _read(SQL / "03_account_purge.up.sql")
    added = head[head.index("  -- 0050:") : head.index("  -- 0046:")]
    function = head[head.index("CREATE OR REPLACE FUNCTION") :]
    assert function.count(LEASE_0050) == 1 and function.count(JOBS_0050) == 1
    restored = function.replace(added, "").replace(LEASE_0050, LEASE_0047)
    assert restored.replace(JOBS_0050, JOBS_0047) == body
    assert "cs.listing_id = ANY (doomed) OR cs.marketplace_account_id = a" in added
    assert "jsonb_build_object('comparables', n)" in added
    # before the job, listing and account deletes it must precede
    deletes = re.findall(r"DELETE FROM public\.(\w+) ", head)
    for target in ("job_runs", "listings", "marketplace_accounts"):
        assert deletes.index("comparables") < deletes.index(target), target


def test_account_purge_down_restores_0047_byte_for_byte() -> None:
    parent = _read(SQL_0047 / "03_account_purge.up.sql")
    down = _read(SQL / "03_account_purge.down.sql")
    assert (
        down[down.index("CREATE OR REPLACE FUNCTION") :]
        == parent[parent.index("CREATE OR REPLACE FUNCTION") :]
    )


def test_0048_never_touched_the_account_purge() -> None:
    for path in SQL_0048.iterdir():
        assert "purge_marketplace_account" not in _read(path), path.name


# ---- the table (01) and its FKs (04) ----


def test_table_step_has_no_fk_and_fk_step_locks_tenants_first() -> None:
    assert "REFERENCES" not in _read(TABLE_SQL)
    fks = _read(SQL / "04_fks.up.sql")
    referenced = re.findall(r"REFERENCES public\.(\w+)", fks)
    assert referenced == ["tenants", "listings", "marketplace_accounts", "job_runs"]
    statements = [s for s in fks.split(";") if "ALTER TABLE" in s]
    assert len(statements) == 2 and "public.tenants" in statements[0]
    assert "public.tenants" not in statements[1]
    assert "REFERENCES public.listings (tenant_id, id) ON DELETE CASCADE" in statements[1]
    account = statements[1][statements[1].index("public.marketplace_accounts") :]
    assert account.split("\n")[0].rstrip(",") == "public.marketplace_accounts (tenant_id, id)"
    assert "ON DELETE SET NULL (job_run_id)" in statements[1]
    down = _read(SQL / "04_fks.down.sql")
    assert set(re.findall(r"DROP CONSTRAINT IF EXISTS (\w+)", down)) == set(
        re.findall(r"ADD CONSTRAINT (\w+)", fks)
    )


def test_no_gaps_column_or_health_scans_fk() -> None:
    """W3-ADV-PRE: the gaps columns and their `health_scans` FK are a later nullable expand."""
    assert "gaps" not in _body(_read(TABLE_SQL))
    assert "health_scans" not in _body(_read(SQL / "04_fks.up.sql"))


def test_caps_match_the_frozen_models() -> None:
    from app.api.v1.schemas import competitors as models

    text = _read(TABLE_SQL)
    assert f"jsonb_array_length(items) <= {models.MAX_COMPARABLES}" in text
    assert f"jsonb_array_length(query) <= {models.MAX_QUERY_TERMS}" in text
    assert text.count("<= 262144") == 3
    assert "anchor_asin ~ '^[A-Z0-9]{10}$'" in text
    pricing = re.search(r"pricing IN \(([^)]*)\)", text)
    assert pricing is not None
    assert set(re.findall(r"'(\w+)'", pricing.group(1))) == set(get_args(models.PricingState))
    reasons = text[text.index("cannot_measure <@ ARRAY[") : text.index("]::text[]")]
    assert re.findall(r"'(\w+)'", reasons) == list(get_args(models.CannotMeasure))
    assert f"cardinality(cannot_measure) <= {len(get_args(models.CannotMeasure))}" in text


def test_money_is_never_a_number_column() -> None:
    text = _body(_read(TABLE_SQL))
    for word in ("numeric", "paise", "bigint", "integer", "money"):
        assert word not in text.lower(), word


def test_read_roles_never_see_items_own_query_or_pricing() -> None:
    text = _read(TABLE_SQL)
    grant = text[text.index("GRANT SELECT (") : text.index("TO app_ro, app_platform_ro")]
    columns = set(re.findall(r"\w+", grant[grant.index("(") : grant.index(")")]))
    assert columns.isdisjoint({"items", "own", "query", "pricing"})
    assert grant.count("GRANT") == 1


def test_app_rw_deletes_and_never_updates() -> None:
    text = _read(TABLE_SQL)
    assert "REVOKE UPDATE, TRUNCATE ON public.comparables FROM app_rw;" in text
    assert "GRANT UPDATE" not in text
    revokes = re.findall(r"REVOKE ([A-Z, ]+) ON public\.comparables", text)
    assert revokes == ["UPDATE, TRUNCATE"]
    # no append-only guard: the keep-10 prune and the job SET NULL both need to run
    assert "TRIGGER" not in text


def test_rls_is_forced_on_the_0005_template() -> None:
    text = _read(TABLE_SQL)
    assert "ALTER TABLE public.comparables ENABLE ROW LEVEL SECURITY;" in text
    assert "ALTER TABLE public.comparables FORCE ROW LEVEL SECURITY;" in text
    assert set(re.findall(r"CREATE POLICY (\w+) ON public\.comparables", text)) == {
        "t_tenant",
        "t_platform",
        "t_migrator",
    }
    assert "tenant_id = (SELECT public.app_tenant_id())" in text


def test_colons_are_escaped_for_text() -> None:
    """`'[]'::jsonb` reaches the database as written, never as a `:jsonb` bind."""
    module = _module()
    executed: list[Any] = []
    module.op = type("Op", (), {"execute": staticmethod(executed.append)})()
    module._run_sql("01_comparables.up.sql")
    (clause,) = executed
    assert clause._bindparams == {}
    assert "'[]'::jsonb" in str(clause)


def test_orm_declares_the_same_names() -> None:
    from app.db.models.market import Comparable

    table: Any = Comparable.__table__
    sql = _read(TABLE_SQL) + _read(SQL / "04_fks.up.sql")
    # 0054 gives a set a second kind of owner: its columns, its index and its FK
    sql += _read(SQL_0054 / "01_product_owner.up.sql") + _read(SQL_0054 / "03_fks.up.sql")
    names = {c.name for c in table.constraints if c.name} | {i.name for i in table.indexes}
    in_sql = set(re.findall(r"(?:CONSTRAINT|INDEX) ((?:fk|uq|pk|ix)_comparables\w*)", sql))
    assert names == in_sql
    assert set(table.c.keys()) == {
        "id",
        "tenant_id",
        "listing_id",
        "product_id",
        "own_price",
        "marketplace_account_id",
        "job_run_id",
        "anchor_sku",
        "anchor_asin",
        "query",
        "own",
        "items",
        "pricing",
        "cannot_measure",
        "partial",
        "fetched_at",
        "created_at",
    }
    ondelete = {fk.name: fk.ondelete for fk in table.foreign_key_constraints}
    assert ondelete == {
        "fk_comparables_tenant_id_tenants": "CASCADE",
        "fk_comparables_listing_id": "CASCADE",
        "fk_comparables_marketplace_account_id": None,
        "fk_comparables_job_run_id": "SET NULL (job_run_id)",
        "fk_comparables_product_id": "CASCADE",
    }


def test_downgrade_refuses_while_sets_exist() -> None:
    refuse = _module().REFUSE
    assert "FROM public.comparables" in refuse
    assert "ERRCODE = 'GRD01'" in refuse
