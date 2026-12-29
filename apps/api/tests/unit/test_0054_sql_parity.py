"""0054 (V2 Week 2, T10: research of a product) without a database: one head, chained on 0051;
`comparables` takes a product as its owner and the own price that was used, and nothing it held
is dropped or tightened for a listing row; the account purge is 0050's body with exactly the
product jobs added to its lease check and its job delete, and its down file is 0050's body byte
for byte; the tenant purge and the allow-list are untouched; the FK to `products` comes last;
the read roles see whose research it is and never the price; the downgrade refuses while a new
kind of row exists; the ORM declares the same names."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from alembic.script import ScriptDirectory

ALEMBIC = Path(__file__).resolve().parents[2] / "alembic"
SQL = ALEMBIC / "sql" / "0054"
SQL_0050 = ALEMBIC / "sql" / "0050"
REVISION = "0054_v2_product_research"
OWNER_SQL = SQL / "01_product_owner.up.sql"

LISTING_JOB = "OR (j.entity_type = 'competitor_refresh' AND j.entity_id = ANY (doomed)))"
LEASE_0050 = f"                     {LISTING_JOB}\n"
LEASE_0054 = (
    "                     OR (j.entity_type = 'competitor_refresh'\n"
    "                         AND (j.entity_id = ANY (doomed)\n"
    "                              OR j.payload_json ->> 'marketplace_account_id' = a::text)))\n"
)
JOBS_0050 = f"          {LISTING_JOB};\n"
JOBS_0054 = (
    "          OR (j.entity_type = 'competitor_refresh'\n"
    "              AND (j.entity_id = ANY (doomed)\n"
    "                   OR j.payload_json ->> 'marketplace_account_id' = a::text)));\n"
)


def _module() -> Any:
    import importlib.util

    path = ALEMBIC / "versions" / f"{REVISION}.py"
    spec = importlib.util.spec_from_file_location("rev_0054", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _code(text: str) -> str:
    """The SQL without any `--` comment, so a word in a comment never passes a check."""
    return "\n".join(line.split("--", 1)[0] for line in text.splitlines())


def _function(text: str) -> str:
    return text[text.index("CREATE OR REPLACE FUNCTION") :]


def test_single_head_chained_on_0051() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    assert script.get_heads() == [REVISION]
    module = _module()
    assert module.revision == REVISION
    assert module.down_revision == "0051_v2_fee_tables"


def test_every_step_has_a_down_file_and_nothing_else_is_there() -> None:
    module = _module()
    files = {p.name for p in SQL.iterdir()}
    want = {f"{step}.{way}.sql" for step in module.STEPS for way in ("up", "down")}
    assert files == want
    assert module.STEPS == ("01_product_owner", "02_account_purge", "03_fks")


def test_colons_are_escaped_for_text() -> None:
    """`a::text` reaches the database as written, never as a `:text` bind."""
    module = _module()
    executed: list[Any] = []
    module.op = type("Op", (), {"execute": staticmethod(executed.append)})()
    for step in module.STEPS:
        module._run_sql(f"{step}.up.sql")
    assert len(executed) == len(module.STEPS)
    for clause in executed:
        assert clause._bindparams == {}
    assert "= a::text" in str(executed[1])


# ---- the table (01) and its FK (03) ----


def test_the_table_step_only_adds_or_loosens() -> None:
    code = _code(_read(OWNER_SQL))
    assert re.findall(r"ALTER COLUMN (\w+) (.+?),?\n", code) == [("listing_id", "DROP NOT NULL")]
    assert re.findall(r"ADD COLUMN (\w+) (\w+)(.*?),?\n", code) == [
        ("product_id", "uuid", ""),
        ("own_price", "jsonb", ""),
    ]
    for word in ("DROP COLUMN", "DROP CONSTRAINT", "DROP TABLE", "SET NOT NULL", "UPDATE ",
                 "INSERT ", "DELETE ", "REVOKE", "POLICY"):  # fmt: skip
        assert word not in code, word
    # a row has exactly one owner, so every row stored before passes with its listing
    assert "CHECK (num_nonnulls(listing_id, product_id) = 1)" in code
    assert set(re.findall(r"ADD CONSTRAINT (\w+)", code)) == {
        "ck_comparables_owner",
        "ck_comparables_own_price",
    }


def test_own_price_is_an_optional_small_object() -> None:
    code = " ".join(_code(_read(OWNER_SQL)).split())
    assert (
        "own_price IS NULL OR (jsonb_typeof(own_price) = 'object' "
        "AND pg_column_size(own_price) <= 1024)"
    ) in code


def test_read_roles_see_the_product_and_never_the_own_price() -> None:
    grants = re.findall(r"GRANT ([^;]+);", _code(_read(OWNER_SQL)))
    assert [" ".join(g.split()) for g in grants] == [
        "SELECT (product_id) ON public.comparables TO app_ro, app_platform_ro"
    ]


def test_fk_step_names_products_only_and_binds_the_tenant() -> None:
    assert "REFERENCES" not in _code(_read(OWNER_SQL))
    fks = _code(_read(SQL / "03_fks.up.sql"))
    assert re.findall(r"REFERENCES public\.(\w+)", fks) == ["products"]
    flat = " ".join(fks.split())
    assert (
        "ADD CONSTRAINT fk_comparables_product_id FOREIGN KEY (tenant_id, product_id) "
        "REFERENCES public.products (tenant_id, id) ON DELETE CASCADE"
    ) in flat
    down = _read(SQL / "03_fks.down.sql")
    assert re.findall(r"DROP CONSTRAINT IF EXISTS (\w+)", down) == ["fk_comparables_product_id"]


def test_downgrade_refuses_while_a_new_kind_of_row_exists() -> None:
    refuse = _module().REFUSE
    assert "FROM public.comparables" in refuse
    assert "product_id IS NOT NULL OR own_price IS NOT NULL" in refuse
    assert "ERRCODE = 'GRD01'" in refuse


# ---- the account purge (02) ----


def test_account_purge_is_0050_plus_the_jobs_that_name_the_account() -> None:
    parent = _function(_read(SQL_0050 / "03_account_purge.up.sql"))
    head = _function(_read(SQL / "02_account_purge.up.sql"))
    assert parent.count(LEASE_0050) == 1 and parent.count(JOBS_0050) == 1
    assert head.count(LEASE_0054) == 1 and head.count(JOBS_0054) == 1
    assert head.replace(LEASE_0054, LEASE_0050).replace(JOBS_0054, JOBS_0050) == parent


def test_account_purge_down_restores_0050_byte_for_byte() -> None:
    assert _function(_read(SQL / "02_account_purge.down.sql")) == _function(
        _read(SQL_0050 / "03_account_purge.up.sql")
    )


def test_the_purge_reads_the_key_the_job_payload_has() -> None:
    from app.workers.payloads import CompetitorRefreshPayload

    assert "marketplace_account_id" in CompetitorRefreshPayload.model_fields


def test_the_tenant_purge_and_the_allowlist_are_untouched() -> None:
    """`comparables` already goes before `products` (0050), and `product` is already audited."""
    for path in SQL.iterdir():
        text = _read(path)
        assert "FUNCTION public.purge_tenant_order" not in text, path.name
        assert "audit_allowlist" not in text, path.name
    order = _read(ALEMBIC / "sql" / "0051" / "03_purge_order.up.sql")
    assert order.index("'comparables'") < order.index("'products'")


# ---- the ORM ----


def test_orm_declares_the_same_names() -> None:
    from app.db.models.market import Comparable

    table: Any = Comparable.__table__
    assert table.c.listing_id.nullable and table.c.product_id.nullable
    assert table.c.own_price.nullable
    # a missing own price is SQL NULL, never the JSON null the CHECK refuses
    assert table.c.own_price.type.none_as_null is True
    index = next(i for i in table.indexes if i.name == "ix_comparables_product")
    assert "WHERE product_id IS NOT NULL" in _read(OWNER_SQL)
    assert str(index.dialect_options["postgresql"]["where"]) == "product_id IS NOT NULL"
    (fk,) = (c for c in table.foreign_key_constraints if c.name == "fk_comparables_product_id")
    assert fk.ondelete == "CASCADE" and fk.column_keys == ["tenant_id", "product_id"]
