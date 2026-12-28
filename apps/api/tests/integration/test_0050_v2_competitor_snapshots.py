"""Revision 0050_v2_competitor_snapshots (V2 Week 3, v2-6 W3CA-08, 10, 11, 12; DATABASE.md
Appendix F): the chain (and a guard that sees a second head), the round trip (both purge bodies
back to their previous ones), the rerun after the FK tail times out, the downgrade refusal, every
constraint validated, the CHECKs (11 items, 300 KiB, the ASIN, the pricing state, the closed
reasons), the tenant-bound FKs and their delete actions (listing CASCADE, account NO ACTION, job
SET NULL), the grants (no items, own, query or pricing for the read roles; app_rw INSERT and
DELETE, never UPDATE), RLS, the tenant purge order and the account purge (its sets, and the
refresh jobs of its listings, found by entity: a live lease refuses it)."""

from __future__ import annotations

import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg.types.json import Jsonb

from . import factories as f
from .conftest import ScratchDb, expect_sqlstate, sync_dictionary_on
from .integrity_support import as_app_rw, as_migrator, scalar
from .ops_support import job_run, seed_tenant

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

Conn = psycopg.Connection[tuple[Any, ...]]
MakeConfig = Callable[[Path | None], Config]

PREVIOUS = "0048_v2_category_registry"
REVISION = "0050_v2_competitor_snapshots"
TABLE = "comparables"
FUNCTIONS = (
    "public.purge_tenant_order()",
    "public.purge_marketplace_account(uuid, uuid, boolean)",
)
FKS = (
    "fk_comparables_tenant_id_tenants",
    "fk_comparables_listing_id",
    "fk_comparables_marketplace_account_id",
    "fk_comparables_job_run_id",
    "fk_comparables_product_id",  # 0054 (`test_0054_v2_product_research.py`)
)
HIDDEN = ("items", "own", "query", "pricing", "own_price")
SHOWN = (
    "id", "tenant_id", "listing_id", "marketplace_account_id", "job_run_id", "anchor_sku",
    "anchor_asin", "cannot_measure", "partial", "fetched_at", "created_at", "product_id",
)  # fmt: skip
FORCE = "SELECT purge_marketplace_account(%s, %s, force => true)"


def _tables(conn: Conn) -> set[str]:
    rows = conn.execute(
        "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
    ).fetchall()
    return {str(r[0]) for r in rows}


def _shape(conn: Conn) -> dict[str, Any]:
    """What 0050 changes, read from the catalog."""
    shape: dict[str, Any] = {"tables": _tables(conn)}
    for function in FUNCTIONS:
        shape[function] = scalar(
            conn, "SELECT md5(pg_get_functiondef(%s::regprocedure))", (function,)
        )
    return shape


def _version(conn: Conn) -> str:
    return str(scalar(conn, "SELECT version_num FROM alembic_version"))


def _incompressible(kib: int) -> str:
    """Text TOAST cannot squeeze under the 256 KiB cap."""
    return "".join(uuid4().hex for _ in range(kib * 1024 // 32))


def _count(db: Conn, where: str, *args: Any) -> int:
    return int(scalar(db, f"SELECT count(*) FROM comparables WHERE {where}", args))  # noqa: S608


# ---- the chain, the round trip, the rerun, the refusal ----


def test_chained_on_0048_single_head() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    # 0052_v2_fix_not_applied sits on top, then 0051_v2_fee_tables, then 0054_v2_product_research
    # (`test_0052_v2_fix_not_applied.py`, `test_0051_v2_fee_tables.py`,
    # `test_0054_v2_product_research.py`)
    assert len(script.get_heads()) == 1
    assert REVISION in {r.revision for r in script.walk_revisions()}
    rev = script.get_revision(REVISION)
    assert rev is not None and rev.down_revision == PREVIOUS


def test_a_second_head_is_seen(tmp_path: Path) -> None:
    """Guard-must-fail for the one-head check: in a scratch copy whose 0050 chains on 0048's
    parent, the same check sees two heads."""
    from app.db.migrations import alembic_config

    source = Path(ScriptDirectory.from_config(alembic_config()).dir)
    copy = tmp_path / "alembic"
    shutil.copytree(source, copy, ignore=shutil.ignore_patterns("__pycache__"))
    revision = copy / "versions" / f"{REVISION}.py"
    text = revision.read_text(encoding="utf-8")
    wrong = 'down_revision: str | Sequence[str] | None = "0047_v2_market_data"'
    revision.write_text(
        text.replace(f'down_revision: str | Sequence[str] | None = "{PREVIOUS}"', wrong),
        encoding="utf-8",
    )
    cfg = Config()
    cfg.set_main_option("script_location", str(copy))
    heads = set(ScriptDirectory.from_config(cfg).get_heads())
    # 0048 loses its child; the head (0054, on 0051, on 0052, on 0050) stays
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
        order = list(scalar(conn, "SELECT purge_tenant_order()"))
        assert [t for t in order if t != TABLE] == order_before
        # both purges are restated
        for function in FUNCTIONS:
            assert after[function] != before[function], function
        assert scalar(
            conn, "SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE relname = %s",
            (TABLE,),
        )  # fmt: skip
    command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == before  # both bodies back byte for byte
        assert _version(conn) == PREVIOUS
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == after
    # `alembic check` compares at head; 0052, 0051 and then 0054 (which changes this table) sit on
    # top and the ORM mirrors them all
    command.upgrade(cfg, "head")
    command.check(cfg)  # the ORM mirrors the table, its keys, its FKs and its indexes


def test_rerun_after_the_fk_tail_times_out(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    """`job_runs` held: the last FK (step 04) times out, the one transaction rolls back (no
    table, both previous purge bodies), and a rerun reaches head."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        before = _shape(conn)
    with psycopg.connect(scratch_db.libpq) as blocker:
        blocker.execute("LOCK TABLE job_runs IN SHARE MODE")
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
        row = f.comparable(conn, side.tenant_id, side.listing_id, side.account_id)
        before = _shape(conn)
    with pytest.raises(Exception, match="0050 downgrade refused"):
        command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION
        assert _shape(conn) == before
        conn.execute("DELETE FROM comparables WHERE id = %s", (row,))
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
        "pk_comparables",
        "uq_comparables_tenant_id_id",
        "uq_comparables_job_run_id",
        "ix_comparables_listing",
        "ix_comparables_marketplace_account",
        "ix_comparables_product",  # 0054
    }
    fks = db.execute(
        "SELECT conname, confdeltype, confdelsetcols::text FROM pg_constraint "
        "WHERE conrelid = %s::regclass AND contype = 'f'",
        (f"public.{TABLE}",),
    ).fetchall()
    # the job FK nulls only job_run_id (attribute 5), never tenant_id
    job_col = scalar(
        db, "SELECT attnum::text FROM pg_attribute WHERE attrelid = %s::regclass "
        "AND attname = 'job_run_id'", (f"public.{TABLE}",),
    )  # fmt: skip
    assert {str(r[0]): (str(r[1]), r[2]) for r in fks} == {
        "fk_comparables_tenant_id_tenants": ("c", None),
        "fk_comparables_listing_id": ("c", None),
        "fk_comparables_marketplace_account_id": ("a", None),
        "fk_comparables_job_run_id": ("n", "{" + str(job_col) + "}"),
        "fk_comparables_product_id": ("c", None),  # 0054
    }


def test_checks_refuse_what_the_models_refuse(db: Conn) -> None:
    side = seed_tenant(db)
    items = [f.comparable_item(f"B{n:09d}") for n in range(11)]
    big = [f.comparable_item(f"B{n:09d}", title="x" * 500) for n in range(10)]
    for n, item in enumerate(big):
        item["attributes"] = [{"name": f"a{n}{k}", "value": "y" * 200} for k in range(20)]
    huge = {**f.comparable_item("B000000001"), "pad": _incompressible(300)}
    for columns, constraint in (
        ({"items": Jsonb(items)}, "ck_comparables_items"),
        ({"items": Jsonb({"not": "an array"})}, "ck_comparables_items"),
        ({"query": Jsonb(["a", "b", "c", "d"])}, "ck_comparables_query"),
        ({"own": Jsonb(huge)}, "ck_comparables_own"),
        ({"own": Jsonb(["no"])}, "ck_comparables_own"),
        ({"anchor_asin": "b000000001"}, "ck_comparables_anchor_asin"),
        ({"anchor_asin": "B00000001"}, "ck_comparables_anchor_asin"),
        ({"anchor_sku": ""}, "ck_comparables_anchor_sku"),
        ({"anchor_sku": "x" * 201}, "ck_comparables_anchor_sku"),
        ({"pricing": "unknown"}, "ck_comparables_pricing"),
        ({"cannot_measure": ["reviews", "stars"]}, "ck_comparables_cannot_measure"),
        ({"cannot_measure": ["reviews", None]}, "ck_comparables_cannot_measure"),
        ({"cannot_measure": ["reviews"] * 11}, "ck_comparables_cannot_measure"),
    ):
        with pytest.raises(psycopg.errors.CheckViolation) as refused, db.transaction():
            f.comparable(db, side.tenant_id, side.listing_id, side.account_id, **columns)
        assert refused.value.diag.constraint_name == constraint, columns
    # 300 KiB of items
    noisy = [{**f.comparable_item(f"B{n:09d}"), "pad": _incompressible(30)} for n in range(10)]
    with pytest.raises(psycopg.errors.CheckViolation) as refused, db.transaction():
        f.comparable(db, side.tenant_id, side.listing_id, side.account_id, items=Jsonb(noisy))
    assert refused.value.diag.constraint_name == "ck_comparables_items"
    # the bounds themselves: 10 full items, 3 terms, no ASIN (a draft), no own item, all reasons
    f.comparable(
        db, side.tenant_id, side.listing_id, side.account_id, items=Jsonb(big),
        query=Jsonb(["a", "b", "c"]), anchor_asin=None, own=None, pricing="role_missing",
        cannot_measure=["reviews", "ratings", "product_type", "sales_rank", "price", "currency",
                        "too_few_prices", "pricing_role_missing", "marketplace_unsupported",
                        "marketplace_access_pending"],
    )  # fmt: skip


def test_amounts_are_stored_exactly_as_given(db: Conn) -> None:
    side = seed_tenant(db)
    items = [f.comparable_item("B0COMP0001", price="1299.000"), f.comparable_item("B0COMP0002")]
    items[1]["price"] = {"amount": "19.99", "currency": "USD"}
    row = f.comparable(db, side.tenant_id, side.listing_id, side.account_id, items=Jsonb(items))
    stored = scalar(db, "SELECT items FROM comparables WHERE id = %s", (row,))
    assert [i["price"] for i in stored] == [
        {"amount": "1299.000", "currency": "INR"},
        {"amount": "19.99", "currency": "USD"},
    ]


def test_one_row_per_job_and_many_without(db: Conn) -> None:
    side = seed_tenant(db)
    job = job_run(db, side.tenant_id)
    f.comparable(db, side.tenant_id, side.listing_id, side.account_id, job_run_id=job)
    with pytest.raises(psycopg.errors.UniqueViolation) as refused, db.transaction():
        f.comparable(db, side.tenant_id, side.listing_id, side.account_id, job_run_id=job)
    assert refused.value.diag.constraint_name == "uq_comparables_job_run_id"
    for _ in range(2):
        f.comparable(db, side.tenant_id, side.listing_id, side.account_id)
    assert _count(db, "tenant_id = %s", side.tenant_id) == 3


def _refused_by(db: Conn, keep: str, build: Callable[[], Any]) -> None:
    """Run `build()` in a savepoint with every other FK of the table dropped, and assert the
    insert fails on `keep` itself, so each case pins one FK by name."""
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
        "fk_comparables_listing_id",
        lambda: f.comparable(db, mine.tenant_id, theirs.listing_id, mine.account_id),
    )
    _refused_by(
        db,
        "fk_comparables_marketplace_account_id",
        lambda: f.comparable(db, mine.tenant_id, mine.listing_id, theirs.account_id),
    )
    their_job = job_run(db, theirs.tenant_id)
    _refused_by(
        db,
        "fk_comparables_job_run_id",
        lambda: f.comparable(
            db, mine.tenant_id, mine.listing_id, mine.account_id, job_run_id=their_job
        ),
    )
    _refused_by(
        db,
        "fk_comparables_tenant_id_tenants",
        lambda: f.comparable(db, uuid4(), mine.listing_id, mine.account_id),
    )


def test_job_delete_clears_only_the_job_link(db: Conn) -> None:
    side = seed_tenant(db)
    job = job_run(db, side.tenant_id)
    row = f.comparable(db, side.tenant_id, side.listing_id, side.account_id, job_run_id=job)
    with as_migrator(db):
        db.execute("DELETE FROM job_runs WHERE id = %s", (job,))
    got = db.execute(
        "SELECT job_run_id, tenant_id FROM comparables WHERE id = %s", (row,)
    ).fetchone()
    assert got == (None, side.tenant_id)


def test_listing_delete_cascades_and_account_delete_is_refused(db: Conn) -> None:
    side = seed_tenant(db)
    row = f.comparable(db, side.tenant_id, side.listing_id, side.account_id)
    # an account no listing names, so only this table's key refers to it
    spare = f.marketplace_account(
        db, side.tenant_id, marketplace="flipkart", connected_by_user_id=side.user_id
    )
    f.comparable(db, side.tenant_id, side.listing_id, spare)
    expect_sqlstate(
        db, "23503", "DELETE FROM marketplace_accounts WHERE id = %s", (spare,),
        constraint="fk_comparables_marketplace_account_id",
    )  # fmt: skip
    bare = f.listing(db, side.tenant_id, marketplace_account_id=side.account_id)
    other = f.comparable(db, side.tenant_id, bare, side.account_id)
    with as_migrator(db):
        db.execute("DELETE FROM listings WHERE id = %s", (bare,))
    assert _count(db, "id = %s", other) == 0
    assert _count(db, "id = %s", row) == 1


def test_read_roles_never_see_items_own_query_or_pricing(db: Conn) -> None:
    for role in ("app_ro", "app_platform_ro"):
        for column in HIDDEN:
            assert not scalar(
                db, "SELECT has_column_privilege(%s, %s, %s, 'SELECT')", (role, TABLE, column)
            ), (role, column)
        for column in SHOWN:
            assert scalar(
                db, "SELECT has_column_privilege(%s, %s, %s, 'SELECT')", (role, TABLE, column)
            ), (role, column)
        for privilege in ("INSERT", "UPDATE", "DELETE"):
            assert not scalar(
                db, "SELECT has_table_privilege(%s, %s, %s)", (role, TABLE, privilege)
            ), (role, privilege)
    side = seed_tenant(db)
    f.comparable(db, side.tenant_id, side.listing_id, side.account_id)
    for role in ("app_ro", "app_platform_ro"):
        db.execute(f"SET ROLE {role}")
        try:
            for column in HIDDEN:
                expect_sqlstate(db, "42501", f"SELECT {column} FROM comparables")  # noqa: S608
            assert _count(db, "tenant_id = %s", side.tenant_id) == 1
        finally:
            db.execute("RESET ROLE")


def test_app_rw_inserts_and_deletes_and_never_updates(db: Conn) -> None:
    side = seed_tenant(db)
    row = f.comparable(db, side.tenant_id, side.listing_id, side.account_id)
    with as_app_rw(db, side.tenant_id):
        kept = f.comparable(db, side.tenant_id, side.listing_id, side.account_id)
        for column, value in (
            ("items", Jsonb([])),
            ("pricing", "partial"),
            ("job_run_id", None),
            ("fetched_at", "2026-01-01T00:00:00Z"),
        ):
            expect_sqlstate(
                db, "42501", f"UPDATE comparables SET {column} = %s WHERE id = %s",  # noqa: S608
                (value, row),
            )  # fmt: skip
        expect_sqlstate(db, "42501", "TRUNCATE comparables")
        db.execute("DELETE FROM comparables WHERE id = %s", (row,))
        assert _count(db, "listing_id = %s", side.listing_id) == 1
    assert _count(db, "id = %s", kept) == 1


def test_rls_hides_another_tenants_sets(db: Conn) -> None:
    mine, theirs = seed_tenant(db), seed_tenant(db)
    their_row = f.comparable(db, theirs.tenant_id, theirs.listing_id, theirs.account_id)
    with as_app_rw(db, mine.tenant_id):
        assert scalar(db, "SELECT count(*) FROM comparables") == 0
        with pytest.raises(psycopg.errors.InsufficientPrivilege), db.transaction():
            f.comparable(db, theirs.tenant_id, theirs.listing_id, theirs.account_id)
        db.execute("DELETE FROM comparables WHERE id = %s", (their_row,))
        f.comparable(db, mine.tenant_id, mine.listing_id, mine.account_id)
        assert scalar(db, "SELECT count(*) FROM comparables") == 1
    assert _count(db, "id = %s", their_row) == 1


# ---- purges ----


def test_tenant_purge_order_puts_sets_before_their_parents(db: Conn) -> None:
    order = list(scalar(db, "SELECT purge_tenant_order()"))
    assert order.count(TABLE) == 1
    assert order.index("listing_keyword_sets") + 1 == order.index(TABLE)
    for parent in ("job_runs", "health_scans", "listings", "marketplace_accounts"):
        assert order.index(TABLE) < order.index(parent), parent
    assert order[:2] == ["photo_links", "image_candidates"]


def _sets(db: Conn, tenant_id: UUID) -> set[UUID]:
    rows = db.execute("SELECT id FROM comparables WHERE tenant_id = %s", (tenant_id,)).fetchall()
    return {r[0] for r in rows}


def test_account_purge_takes_the_account_sets(db: Conn) -> None:
    """The account's sets (of its listings, with or without a job, and a set read through the
    account for a listing a reconnect moved to another account) go, counted, before the jobs,
    listings and the account; another account's set stays. (Against 0047's body the account FK
    refuses the purge.)"""
    side = seed_tenant(db)
    t = side.tenant_id
    other = f.marketplace_account(db, t, marketplace="flipkart", connected_by_user_id=side.user_id)
    moved = f.listing(db, t, marketplace="flipkart", marketplace_account_id=other)
    kept = f.comparable(db, t, moved, other)
    job = job_run(db, t)
    f.comparable(db, t, side.listing_id, side.account_id, job_run_id=job)
    f.comparable(db, t, side.listing_id, side.account_id)
    f.comparable(db, t, moved, side.account_id)  # read before the listing moved
    with as_migrator(db):
        result = db.execute(FORCE, (t, side.account_id)).fetchone()
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")
    assert result is not None
    assert result[0]["row_counts"]["comparables"] == 3
    assert _sets(db, t) == {kept}
    assert int(scalar(db, "SELECT count(*) FROM listings WHERE id = %s", (moved,))) == 1
    assert int(scalar(db, "SELECT count(*) FROM job_runs WHERE id = %s", (job,))) == 1


def test_account_purge_leaves_another_tenant_alone(db: Conn) -> None:
    mine, theirs = seed_tenant(db), seed_tenant(db)
    their_row = f.comparable(db, theirs.tenant_id, theirs.listing_id, theirs.account_id)
    f.comparable(db, mine.tenant_id, mine.listing_id, mine.account_id)
    with as_migrator(db):
        db.execute(FORCE, (mine.tenant_id, mine.account_id))
    assert _sets(db, mine.tenant_id) == set()
    assert _sets(db, theirs.tenant_id) == {their_row}


def _refresh_job(db: Conn, t: UUID, listing: UUID, account: UUID, **columns: Any) -> UUID:
    """A competitor refresh job as the repository enqueues it: entity `competitor_refresh` about
    the listing, `listing_id` NULL on the row (payloads.CompetitorRefreshPayload, D5)."""
    payload = {"op": "competitor_refresh", "listing_id": str(listing),
               "marketplace_account_id": str(account)}  # fmt: skip
    return job_run(
        db, t, entity_type="competitor_refresh", entity_id=listing, payload_json=payload, **columns
    )


def _jobs(db: Conn, *ids: UUID) -> int:
    return int(scalar(db, "SELECT count(*) FROM job_runs WHERE id = ANY (%s)", (list(ids),)))


def test_account_purge_takes_the_account_refresh_jobs(db: Conn) -> None:
    """A refresh job keeps `listing_id` NULL, so the purge finds it by its entity: the account's
    refresh jobs (one with a stored set) go, counted; a refresh of another account's listing and
    another entity's job naming the same id stay. (Against the listing_id-only predicate the
    jobs outlive the account.)"""
    side = seed_tenant(db)
    t = side.tenant_id
    other = f.marketplace_account(db, t, marketplace="flipkart", connected_by_user_id=side.user_id)
    elsewhere = f.listing(db, t, marketplace="flipkart", marketplace_account_id=other)
    gone = _refresh_job(db, t, side.listing_id, side.account_id)
    stored = _refresh_job(db, t, side.listing_id, side.account_id)
    f.comparable(db, t, side.listing_id, side.account_id, job_run_id=stored)
    kept = _refresh_job(db, t, elsewhere, other)
    unrelated = job_run(db, t, entity_id=side.listing_id)  # an `import` entity, same id
    with as_migrator(db):
        result = db.execute(FORCE, (t, side.account_id)).fetchone()
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")
    assert result is not None
    assert result[0]["row_counts"]["job_runs"] == 2
    assert _jobs(db, gone, stored) == 0
    assert _jobs(db, kept, unrelated) == 2


def test_a_leased_refresh_job_blocks_the_account_purge(db: Conn) -> None:
    """A running refresh of one of the account's listings with a live lease refuses even a
    forced purge (it would later write a set for a listing that is gone); once its lease has
    expired the purge goes ahead and takes it."""
    side = seed_tenant(db)
    t = side.tenant_id
    running = {"status": "running", "attempt": 1, "started_at": "2026-12-01T00:00:00Z"}
    live = _refresh_job(
        db, t, side.listing_id, side.account_id, lease_expires_at="2099-01-01T00:00:00Z",
        **running,
    )  # fmt: skip
    with as_migrator(db):
        expect_sqlstate(db, "GRD01", FORCE, (t, side.account_id))
    db.execute("SET LOCAL session_replication_role = replica")  # past the job guard, set-up only
    db.execute(
        "UPDATE job_runs SET lease_expires_at = now() - interval '10 minutes' WHERE id = %s",
        (live,),
    )
    db.execute("SET LOCAL session_replication_role = origin")
    with as_migrator(db):
        db.execute(FORCE, (t, side.account_id))
    assert _jobs(db, live) == 0
