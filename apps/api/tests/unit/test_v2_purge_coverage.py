"""W4-R07, without a database: the purge functions at the head cover every V2 table.

- `purge_tenant_order()` names every V2 tenant table, and no V2 platform table.
- `purge_marketplace_account()` deletes every V2 table with an FK to an account, a listing or a
  row it deletes (so health_issues, through health_scans), except a table whose FK clears itself
  (`CLEARED_BY_FK`: batch_items). The deliberate exceptions (`ACCOUNT_PURGE_EXCEPTIONS`:
  category_requests and fee_tables) have no such FK and are not deleted by it.

The same rules over the migrated database: tests/integration/test_v2_purge_coverage.py."""

from __future__ import annotations

from tests.support import v2_purge as v


def test_the_v2_chain_runs_from_0042_to_the_head() -> None:
    chain = v.v2_revisions()
    assert chain[0] == "0042_v2_listing_health"
    assert "0051_v2_fee_tables" in chain and chain[-1] == "0054_v2_product_research"
    for revision in chain:
        if not v.up_files(revision):
            # 0045, 0049 and 0052 run their DDL from the version file: no table
            text = next((v.ALEMBIC / "versions").glob(f"{revision}.py")).read_text("utf-8")
            assert "CREATE TABLE" not in text and "create_table" not in text, revision


def test_the_parse_sees_the_tables_and_fks_it_must() -> None:
    """A parse that finds nothing would pass every rule below."""
    tables = v.v2_tables()
    assert {"health_scans", "comparables", "category_requests", "fee_tables"} <= set(tables)
    assert tables["marketplace_capabilities"] is False and tables["comparables"] is True
    targets = {(fk.table, fk.target) for fk in v.v2_foreign_keys()}
    assert ("comparables", "listings") in targets
    assert ("comparables", "products") in targets  # 0054, an FK added by ALTER TABLE
    assert ("listing_snapshots", "marketplace_accounts") in targets
    assert ("batch_items", "listings") in targets


def test_tenant_purge_names_every_v2_tenant_table() -> None:
    order = v.purge_order(v.head_body("purge_tenant_order"))
    assert len(order) == len(set(order))
    tables = v.v2_tables()
    tenant = {name for name, has_tenant in tables.items() if has_tenant}
    assert tenant <= set(order), tenant - set(order)
    platform = set(tables) - tenant
    assert platform and not platform & set(order), platform & set(order)


def _account_fks() -> dict[str, list[v.ForeignKey]]:
    """V2 tenant table -> its FKs to a row the account purge removes: the account, a listing, or
    a row of any table the purge deletes (a scan, a listing version, a job)."""
    tables = v.v2_tables()
    doomed = v.PURGE_TARGETS | v.deleted_by(v.head_body("purge_marketplace_account"))
    found: dict[str, list[v.ForeignKey]] = {}
    for fk in v.v2_foreign_keys():
        if fk.target in doomed and tables.get(fk.table):
            found.setdefault(fk.table, []).append(fk)
    return found


def test_account_purge_covers_every_v2_table_that_points_at_a_doomed_row() -> None:
    deleted = v.deleted_by(v.head_body("purge_marketplace_account"))
    for table, fks in _account_fks().items():
        if table in v.CLEARED_BY_FK:
            assert table not in deleted, table
            assert {fk.on_delete for fk in fks} <= {"SET NULL", "CASCADE"}, (table, fks)
        else:
            assert table in deleted, table


def test_the_named_exceptions_have_no_account_or_listing_fk() -> None:
    tables = v.v2_tables()
    deleted = v.deleted_by(v.head_body("purge_marketplace_account"))
    linked = set(_account_fks())
    for table in v.ACCOUNT_PURGE_EXCEPTIONS:
        assert tables.get(table) is True, table
        assert table not in linked, table
        assert table not in deleted, table
    # every V2 tenant table is either covered by the account purge or named here
    tenant = {name for name, has_tenant in tables.items() if has_tenant}
    assert tenant - linked == set(v.ACCOUNT_PURGE_EXCEPTIONS), tenant - linked
    assert not set(v.CLEARED_BY_FK) & set(v.ACCOUNT_PURGE_EXCEPTIONS)


def test_fee_tables_has_only_its_tenant_and_membership_fks() -> None:
    """The runbook S12 row and ACCOUNT_PURGE_EXCEPTIONS say this: no account or listing FK."""
    fks = {(fk.target, fk.on_delete) for fk in v.v2_foreign_keys() if fk.table == "fee_tables"}
    assert fks == {("tenants", "CASCADE"), ("tenant_memberships", "NO ACTION")}, fks
