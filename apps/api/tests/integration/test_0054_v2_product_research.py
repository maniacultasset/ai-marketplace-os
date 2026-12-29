"""Revision 0054_v2_product_research (V2 Week 2, T10; DATABASE.md Appendix I): a stored research
can belong to a product with no listing. The chain (and a guard that sees a second head), the
round trip over stored rows (no old row changes in a byte or is written again), the rerun after
the FK tail times out, the downgrade refusal for each new kind of row, exactly one owner, the
own-price CHECK, the tenant-bound product key, the grants (the read roles see the product, never
the price), RLS, the product's own delete, and both purges: the job of a product's research stops
the purge of its account while it runs and its row goes with the account (before 0054 neither)."""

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
from .ops_support import TenantSeed, job_run, seed_tenant

pytestmark = pytest.mark.allow_hosts(["localhost", "127.0.0.1", "::1"])

Conn = psycopg.Connection[tuple[Any, ...]]
MakeConfig = Callable[[Path | None], Config]

PREVIOUS = "0051_v2_fee_tables"
REVISION = "0054_v2_product_research"
TABLE = "comparables"
FUNCTIONS = (
    "public.purge_marketplace_account(uuid, uuid, boolean)",
    "public.purge_tenant_order()",
    "public.audit_allowlist(text)",
)
OLD_COLUMNS = (
    "id", "tenant_id", "listing_id", "marketplace_account_id", "job_run_id", "anchor_sku",
    "anchor_asin", "query", "own", "items", "pricing", "cannot_measure", "partial", "fetched_at",
    "created_at",
)  # fmt: skip
OWN_PRICE = {
    "amount": "699.00", "currency": "INR", "source": "kuinn", "at": "2026-12-28T09:00:00+00:00",
}  # fmt: skip
FORCE = "SELECT purge_marketplace_account(%s, %s, force => true)"
# what the code before 0054 runs: it never names the new columns
OLD_INSERT = (
    "INSERT INTO comparables (tenant_id, listing_id, marketplace_account_id, anchor_sku, pricing, "
    "fetched_at) VALUES (%s, %s, %s, 'SKU', 'ok', now()) RETURNING id"
)
PRODUCT_INSERT = (
    "INSERT INTO comparables (tenant_id, product_id, marketplace_account_id, anchor_sku, pricing, "
    "fetched_at) VALUES (%s, %s, %s, 'SKU', 'ok', now()) RETURNING id"
)


def _shape(conn: Conn) -> dict[str, Any]:
    """The table and the functions as the catalog has them, by name."""
    shape: dict[str, Any] = {
        "columns": conn.execute(
            "SELECT column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s ORDER BY 1", (TABLE,),
        ).fetchall(),
        "constraints": conn.execute(
            "SELECT conname, pg_get_constraintdef(oid), convalidated FROM pg_constraint "
            "WHERE conrelid = %s::regclass ORDER BY 1", (TABLE,),
        ).fetchall(),
        "indexes": conn.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = %s ORDER BY 1", (TABLE,),
        ).fetchall(),
        "policies": conn.execute(
            "SELECT policyname, roles::text, cmd, qual, with_check FROM pg_policies "
            "WHERE tablename = %s ORDER BY 1", (TABLE,),
        ).fetchall(),
        "grants": conn.execute(
            "SELECT grantee, column_name, privilege_type FROM information_schema.column_privileges "
            "WHERE table_name = %s ORDER BY 1, 2, 3", (TABLE,),
        ).fetchall(),
    }  # fmt: skip
    for function in FUNCTIONS:
        shape[function] = scalar(
            conn, "SELECT md5(pg_get_functiondef(%s::regprocedure))", (function,)
        )
    return shape


def _stored(conn: Conn) -> list[Any]:
    """Every column a row had before 0054, as text, with where the row version is and who wrote
    it: the same `ctid` and `xmin` mean that the row was not even written again."""
    columns = ", ".join(f"c.{name}::text" for name in OLD_COLUMNS)
    return conn.execute(
        f"SELECT ctid::text, xmin::text, {columns} FROM comparables c ORDER BY id"  # noqa: S608
    ).fetchall()


def _version(conn: Conn) -> str:
    return str(scalar(conn, "SELECT version_num FROM alembic_version"))


def _count(db: Conn, where: str, *args: Any) -> int:
    return int(scalar(db, f"SELECT count(*) FROM comparables WHERE {where}", args))  # noqa: S608


def _jobs(db: Conn, *ids: UUID) -> int:
    return int(scalar(db, "SELECT count(*) FROM job_runs WHERE id = ANY (%s)", (list(ids),)))


def _product_job(db: Conn, t: UUID, product: UUID, account: UUID, **columns: Any) -> UUID:
    """The job of a product's research (T15): the entity is the product and the payload names the
    account the reads go through."""
    payload = {"op": "competitor_refresh", "product_id": str(product),
               "marketplace_account_id": str(account)}  # fmt: skip
    return job_run(
        db, t, entity_type="competitor_refresh", entity_id=product, payload_json=payload, **columns
    )


RUNNING: dict[str, Any] = {
    "status": "running", "attempt": 1, "started_at": "2026-12-01T00:00:00Z",
    "lease_expires_at": "2099-01-01T00:00:00Z",
}  # fmt: skip


def _expire(db: Conn, job: UUID) -> None:
    db.execute("SET LOCAL session_replication_role = replica")  # past the job guard, set-up only
    db.execute(
        "UPDATE job_runs SET lease_expires_at = now() - interval '10 minutes' WHERE id = %s", (job,)
    )
    db.execute("SET LOCAL session_replication_role = origin")


def _world(conn: Conn) -> TenantSeed:
    """Stored research as brands have it today: priced, with no own item and no price, and an
    empty one read with a job."""
    side = seed_tenant(conn)
    t, listing, account = side.tenant_id, side.listing_id, side.account_id
    f.comparable(conn, t, listing, account)
    f.comparable(
        conn, t, listing, account, own=None, anchor_asin=None, pricing="role_missing",
        partial=True, cannot_measure=["reviews", "ratings", "price", "pricing_role_missing"],
    )  # fmt: skip
    f.comparable(
        conn, t, listing, account, job_run_id=job_run(conn, t), items=Jsonb([]), query=Jsonb([])
    )
    other = seed_tenant(conn)
    item = {
        **f.comparable_item("B0COMP0009", price="1299.000"),
        "title": "Kurta \u0915\u0941\u0930\u094d\u0924\u093e \u20b9",
        "attributes": [{"name": "color", "value": "Blue"}],
    }
    f.comparable(conn, other.tenant_id, other.listing_id, other.account_id, items=Jsonb([item]))
    return side


# ---- the chain, the round trip, the rerun, the refusal ----


def test_chained_on_0051_single_head() -> None:
    from app.db.migrations import alembic_config

    script = ScriptDirectory.from_config(alembic_config())
    assert script.get_heads() == [REVISION]
    rev = script.get_revision(REVISION)
    assert rev is not None and rev.down_revision == PREVIOUS


def test_a_second_head_is_seen(tmp_path: Path) -> None:
    """Guard-must-fail for the one-head check: in a scratch copy whose 0054 chains on 0051's
    parent, the same check sees two heads."""
    from app.db.migrations import alembic_config

    source = Path(ScriptDirectory.from_config(alembic_config()).dir)
    copy = tmp_path / "alembic"
    shutil.copytree(source, copy, ignore=shutil.ignore_patterns("__pycache__"))
    revision = copy / "versions" / f"{REVISION}.py"
    text = revision.read_text(encoding="utf-8")
    line = 'down_revision: str | Sequence[str] | None = "{}"'
    assert line.format(PREVIOUS) in text
    revision.write_text(
        text.replace(line.format(PREVIOUS), line.format("0052_v2_fix_not_applied")),
        encoding="utf-8",
    )
    cfg = Config()
    cfg.set_main_option("script_location", str(copy))
    assert set(ScriptDirectory.from_config(cfg).get_heads()) == {REVISION, PREVIOUS}


def test_up_down_up_keeps_every_stored_row_as_it_was(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    sync_dictionary_on(scratch_db.url)  # the facts guard reads it when a product is written
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        side = _world(conn)
        before, rows = _shape(conn), _stored(conn)
        assert len(rows) == 4
        # before 0054 a research of a product cannot be stored
        expect_sqlstate(
            conn, "42703", PRODUCT_INSERT, (side.tenant_id, side.product_id, side.account_id)
        )
    command.upgrade(cfg, REVISION)
    command.check(cfg)  # the ORM mirrors the columns, the key and the index
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        after = _shape(conn)
        assert _stored(conn) == rows
        assert _count(conn, "product_id IS NULL AND own_price IS NULL") == 4
        added = {c[0] for c in after["columns"]} - {c[0] for c in before["columns"]}
        assert added == {"product_id", "own_price"}
        # nothing that was there is gone, and only `listing_id` is looser
        changed = {c[0] for c in set(before["columns"]) - set(after["columns"])}
        assert changed == {"listing_id"}
        for part in ("constraints", "indexes", "grants"):
            assert set(before[part]) <= set(after[part]), part
        assert after["policies"] == before["policies"]
        assert after[FUNCTIONS[0]] != before[FUNCTIONS[0]]
        for untouched in FUNCTIONS[1:]:
            assert after[untouched] == before[untouched], untouched
        assert all(valid for _name, _definition, valid in after["constraints"])
    command.downgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == PREVIOUS
        assert _shape(conn) == before  # the account purge back byte for byte
        assert _stored(conn) == rows
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _shape(conn) == after
        assert _stored(conn) == rows
        conn.execute(PRODUCT_INSERT, (side.tenant_id, side.product_id, side.account_id))
        conn.execute(OLD_INSERT, (side.tenant_id, side.listing_id, side.account_id))


def test_before_0054_the_account_purge_misses_a_product_job(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    """The fault 0054 corrects, on 0051: a running product job does not stop the purge, and its
    row outlives the account."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    sync_dictionary_on(scratch_db.url)
    with psycopg.connect(scratch_db.libpq) as conn:
        side = seed_tenant(conn)
        job = _product_job(conn, side.tenant_id, side.product_id, side.account_id, **RUNNING)
        with as_migrator(conn):
            conn.execute(FORCE, (side.tenant_id, side.account_id))
        assert _jobs(conn, job) == 1
        conn.rollback()


def test_rerun_after_the_fk_tail_times_out(alembic_env: MakeConfig, scratch_db: ScratchDb) -> None:
    """`products` held: the last step times out, the one transaction rolls back whole, and a rerun
    reaches the head."""
    cfg = alembic_env(None)
    command.upgrade(cfg, PREVIOUS)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        before = _shape(conn)
    with psycopg.connect(scratch_db.libpq) as blocker:
        blocker.execute("LOCK TABLE products IN ROW EXCLUSIVE MODE")
        with pytest.raises(Exception, match="lock timeout"):
            command.upgrade(cfg, REVISION)
        blocker.rollback()
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == PREVIOUS
        assert _shape(conn) == before
    command.upgrade(cfg, REVISION)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        assert _version(conn) == REVISION


def test_downgrade_refuses_each_new_kind_of_row_and_changes_nothing(
    alembic_env: MakeConfig, scratch_db: ScratchDb
) -> None:
    cfg = alembic_env(None)
    command.upgrade(cfg, REVISION)
    sync_dictionary_on(scratch_db.url)
    with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
        side = _world(conn)
        before = _shape(conn)
    t, account = side.tenant_id, side.account_id
    kinds: tuple[Callable[[Conn], UUID], ...] = (
        lambda c: f.product_comparable(c, t, side.product_id, account),
        # a listing's research that kept its own price (T14)
        lambda c: f.comparable(c, t, side.listing_id, account, own_price=Jsonb(OWN_PRICE)),
    )
    for store in kinds:
        with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
            row = store(conn)
            rows = _stored(conn)
        with pytest.raises(Exception, match="0054 downgrade refused"):
            command.downgrade(cfg, PREVIOUS)
        with psycopg.connect(scratch_db.libpq, autocommit=True) as conn:
            assert _version(conn) == REVISION
            assert _shape(conn) == before
            assert _stored(conn) == rows
            conn.execute("DELETE FROM comparables WHERE id = %s", (row,))
    command.downgrade(cfg, PREVIOUS)
    command.upgrade(cfg, "head")


# ---- the table at head ----


def test_a_set_can_belong_to_a_product_with_no_listing(db: Conn) -> None:
    side = seed_tenant(db)
    product = f.product(db, side.tenant_id)
    row = f.product_comparable(
        db, side.tenant_id, product, side.account_id, own_price=Jsonb(OWN_PRICE)
    )
    assert db.execute(
        "SELECT listing_id, product_id, anchor_asin, own, own_price FROM comparables WHERE id = %s",
        (row,),
    ).fetchone() == (None, product, None, None, OWN_PRICE)


def test_a_set_has_exactly_one_owner(db: Conn) -> None:
    side = seed_tenant(db)
    for listing, product in ((None, None), (side.listing_id, side.product_id)):
        expect_sqlstate(
            db, "23514",
            "INSERT INTO comparables (tenant_id, listing_id, product_id, marketplace_account_id, "
            "anchor_sku, pricing, fetched_at) VALUES (%s, %s, %s, %s, 'SKU', 'ok', now())",
            (side.tenant_id, listing, product, side.account_id),
            constraint="ck_comparables_owner",
        )  # fmt: skip


def test_the_own_price_is_a_small_object_or_nothing(db: Conn) -> None:
    side = seed_tenant(db)
    noise = "".join(uuid4().hex for _ in range(64))  # 2 KiB that does not compress under 1 KiB
    for value in (Jsonb([]), Jsonb("699"), Jsonb(None), Jsonb({**OWN_PRICE, "pad": noise})):
        with pytest.raises(psycopg.errors.CheckViolation) as refused, db.transaction():
            f.comparable(db, side.tenant_id, side.listing_id, side.account_id, own_price=value)
        assert refused.value.diag.constraint_name == "ck_comparables_own_price"
    f.comparable(db, side.tenant_id, side.listing_id, side.account_id, own_price=None)
    f.comparable(db, side.tenant_id, side.listing_id, side.account_id, own_price=Jsonb(OWN_PRICE))


def test_a_set_cannot_name_another_brands_product(db: Conn) -> None:
    mine, theirs = seed_tenant(db), seed_tenant(db)
    with pytest.raises(psycopg.errors.ForeignKeyViolation) as refused, db.transaction():
        f.product_comparable(db, mine.tenant_id, theirs.product_id, mine.account_id)
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")
    assert refused.value.diag.constraint_name == "fk_comparables_product_id"


def test_a_deleted_product_takes_its_sets_and_no_other(db: Conn) -> None:
    side = seed_tenant(db)
    product = f.product(db, side.tenant_id)
    gone = f.product_comparable(db, side.tenant_id, product, side.account_id)
    kept = f.comparable(db, side.tenant_id, side.listing_id, side.account_id)
    with as_migrator(db):
        db.execute("DELETE FROM products WHERE id = %s", (product,))
    assert _count(db, "id = %s", gone) == 0
    assert _count(db, "id = %s", kept) == 1


def test_read_roles_see_the_product_and_never_the_own_price(db: Conn) -> None:
    side = seed_tenant(db)
    f.product_comparable(
        db, side.tenant_id, side.product_id, side.account_id, own_price=Jsonb(OWN_PRICE)
    )
    for role in ("app_ro", "app_platform_ro"):
        db.execute(f"SET ROLE {role}")
        try:
            assert scalar(
                db, "SELECT product_id FROM comparables WHERE tenant_id = %s", (side.tenant_id,)
            ) == side.product_id  # fmt: skip
            expect_sqlstate(db, "42501", "SELECT own_price FROM comparables")
        finally:
            db.execute("RESET ROLE")


def test_app_rw_writes_a_product_set_and_never_moves_it(db: Conn) -> None:
    mine, theirs = seed_tenant(db), seed_tenant(db)
    their_row = f.product_comparable(db, theirs.tenant_id, theirs.product_id, theirs.account_id)
    with as_app_rw(db, mine.tenant_id):
        row = f.product_comparable(
            db, mine.tenant_id, mine.product_id, mine.account_id, own_price=Jsonb(OWN_PRICE)
        )
        for column, value in (("product_id", mine.product_id), ("own_price", None)):
            expect_sqlstate(
                db, "42501", f"UPDATE comparables SET {column} = %s WHERE id = %s",  # noqa: S608
                (value, row),
            )  # fmt: skip
        assert scalar(db, "SELECT count(*) FROM comparables") == 1  # RLS: never theirs
        assert db.execute("DELETE FROM comparables WHERE id = %s", (their_row,)).rowcount == 0
        assert db.execute("DELETE FROM comparables WHERE id = %s", (row,)).rowcount == 1
    assert _count(db, "id = %s", their_row) == 1


# ---- purges ----


def test_a_running_product_job_blocks_the_account_purge(db: Conn) -> None:
    """The purge sees it by the account its payload names: it would later store a set for an
    account that is gone. Once its lease has expired the purge goes ahead and takes it."""
    side = seed_tenant(db)
    t = side.tenant_id
    live = _product_job(db, t, side.product_id, side.account_id, **RUNNING)
    with as_migrator(db):
        expect_sqlstate(db, "GRD01", FORCE, (t, side.account_id))
    assert _jobs(db, live) == 1
    _expire(db, live)
    with as_migrator(db):
        db.execute(FORCE, (t, side.account_id))
    assert _jobs(db, live) == 0


def test_account_purge_takes_product_research_and_its_jobs(db: Conn) -> None:
    """The sets read through the account and every refresh job that names it go, counted; the
    product stays, and so do research and running jobs of another account, of another brand, and
    a job of another kind whose payload names the account."""
    side, theirs = seed_tenant(db), seed_tenant(db)
    t = side.tenant_id
    other = f.marketplace_account(db, t, marketplace="flipkart", connected_by_user_id=side.user_id)
    product = f.product(db, t)
    queued = _product_job(db, t, product, side.account_id)
    stored = _product_job(db, t, side.product_id, side.account_id)
    f.product_comparable(db, t, side.product_id, side.account_id, job_run_id=stored)
    f.product_comparable(db, t, product, side.account_id)
    f.comparable(db, t, side.listing_id, side.account_id)
    kept_set = f.product_comparable(db, t, product, other)
    kept_job = _product_job(db, t, product, other, **RUNNING)
    unrelated = job_run(db, t, payload_json={"marketplace_account_id": str(side.account_id)})
    their_set = f.product_comparable(db, theirs.tenant_id, theirs.product_id, theirs.account_id)
    their_job = _product_job(db, theirs.tenant_id, theirs.product_id, theirs.account_id, **RUNNING)
    with as_migrator(db):
        result = db.execute(FORCE, (t, side.account_id)).fetchone()
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")
    assert result is not None
    assert result[0]["row_counts"]["comparables"] == 3
    assert result[0]["row_counts"]["job_runs"] == 2
    assert _jobs(db, queued, stored) == 0
    assert _jobs(db, kept_job, unrelated, their_job) == 3
    assert _count(db, "tenant_id = %s", t) == 1 and _count(db, "id = %s", kept_set) == 1
    assert _count(db, "id = %s", their_set) == 1
    assert int(scalar(db, "SELECT count(*) FROM products WHERE id = %s", (product,))) == 1


def test_the_brand_purge_takes_a_set_before_its_product(db: Conn) -> None:
    order = list(scalar(db, "SELECT purge_tenant_order()"))
    for parent in ("job_runs", "listings", "marketplace_accounts", "products"):
        assert order.index(TABLE) < order.index(parent), parent
    side, theirs = seed_tenant(db), seed_tenant(db)
    f.product_comparable(db, side.tenant_id, side.product_id, side.account_id)
    kept = f.product_comparable(db, theirs.tenant_id, theirs.product_id, theirs.account_id)
    with as_migrator(db):
        db.execute("SELECT purge_tenant(%s, 'data', force => true)", (side.tenant_id,))
        db.execute("SET CONSTRAINTS ALL IMMEDIATE")
    assert _count(db, "tenant_id = %s", side.tenant_id) == 0
    assert int(scalar(db, "SELECT count(*) FROM products WHERE tenant_id = %s",
                      (side.tenant_id,))) == 0  # fmt: skip
    assert _count(db, "id = %s", kept) == 1
