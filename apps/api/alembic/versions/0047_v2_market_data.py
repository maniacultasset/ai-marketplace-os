"""v2_market_data: the Week 2 schema (keyword sets, the monitor's acknowledged columns and the
snapshot event-window index), one expand-only revision

CANON.md ledger row 0047 (the reserved name, chained on `0049_v2_unknown_scan_refresh`, the
single `alembic heads` output once 0049 merged; it was `0046_v2_week1_v11` before). Record:
DATABASE.md Appendix D. Runs as migrator; every phase starts with `SET lock_timeout = '5s'`, so
a busy table makes the step fail fast instead of queueing writers. No table is scanned while ACCESS EXCLUSIVE is held, and no existing table is
held in ACCESS EXCLUSIVE beyond one catalog-only statement.

**Phase A1a** (autocommit, one idempotent `ALTER TABLE`, the 0046 `HOT` form): on
`listing_issues` only, `acknowledged_at` and `acknowledged_by_user_id` (nullable, no default,
catalog only) and `ck_listing_issues_acknowledged` (both or neither) as `DROP CONSTRAINT IF
EXISTS` plus `ADD CONSTRAINT ... NOT VALID`. An acknowledged alert keeps `status = 'open'`, so the
status CHECK, the open-row unique index and the issue guard are untouched; which sources may be
acknowledged, and set-once, are repository rules.

**Phase A1b** (autocommit, its own statement): `fk_listing_issues_acknowledged_by_user_id` to
`tenant_memberships (tenant_id, user_id)`, NOT VALID, added only when `pg_constraint` has no such
name (a DO block, so `alembic --sql` renders it offline too), never with a `DROP CONSTRAINT`: that
would raise the lock on `listing_issues` to ACCESS EXCLUSIVE. The FK takes SHARE ROW EXCLUSIVE on
both tables; readers go on, writers wait at most the 5 s lock_timeout. It is split from A1a
because `tenant_memberships` is written on every sign-in.

**Phase A2** (autocommit): `VALIDATE CONSTRAINT` for the A1a CHECK and the A1b FK (a NOT VALID FK
left by a failed run is validated here). SHARE UPDATE EXCLUSIVE; every existing value is NULL.

**Phase A3** (autocommit): `ix_listing_snapshots_account_created (tenant_id,
marketplace_account_id, created_at)` CONCURRENTLY, after dropping an INVALID leftover, with
`lock_timeout = 0` and `statement_timeout = 120s`: the monitor's daily event window per account.

**Phase B** (one transaction, `sql/0047/`, each an up/down pair):
* `01_listing_keyword_sets`: the append-only tenant table, with no FK (RLS, the 0042/07 guard,
  read roles see no engine text).
* `02_purge_order`, `03_account_purge`: 0046's bodies plus the new table.
* `04_fks`: every FK of the new table, `tenants` first, then listings, versions, snapshots and
  scans, so the busy tables are locked only at B's tail.
If B fails it rolls back on its own and A stays (an expansion only); a rerun repeats A1a, A1b and
A2 as no-ops and A3 as IF NOT EXISTS, then B. Alembic stamps the revision at the end of B.

No prune function and no `digest_version` column (design 2.2, 2.5); no `comparables` (design 3).

Downgrade (local and CI only, RULES.md "No prod downgrade") refuses first (GRD01) while a keyword
set or an acknowledged alert exists. Then it drops the index CONCURRENTLY (autocommit), and in one
transaction runs the B down files in reverse (the purges back to 0046's bodies byte for byte) and
drops the A columns (their CHECK and FK go with them). A row written between the refusal and the
transaction is not refused (acceptable off prod).

Squawk (report-only): the downgrade's DROP COLUMNs and the DO block's plain `DROP INDEX` of an
INVALID leftover (rerun only) are expected.

Revision ID: 0047_v2_market_data
Revises: 0049_v2_unknown_scan_refresh
Create Date: 2026-12-09

"""

from collections.abc import Sequence
from pathlib import Path
from typing import Final

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0047_v2_market_data"
down_revision: str | Sequence[str] | None = "0049_v2_unknown_scan_refresh"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SQL_DIR: Final = Path(__file__).resolve().parents[1] / "sql" / "0047"
LOCK_TIMEOUT: Final = "SET lock_timeout = '5s'"

# Phase A1a: (table, new columns, CHECKs). Every column is nullable with no default.
HOT: Final[tuple[tuple[str, tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]], ...]] = (
    (
        "listing_issues",
        (("acknowledged_at", "timestamptz"), ("acknowledged_by_user_id", "uuid")),
        (
            (
                "ck_listing_issues_acknowledged",
                "(acknowledged_at IS NULL) = (acknowledged_by_user_id IS NULL)",
            ),
        ),
    ),
)
# Phase A1b: (table, FK name, definition), each its own guarded statement.
HOT_FKS: Final[tuple[tuple[str, str, str], ...]] = (
    (
        "listing_issues",
        "fk_listing_issues_acknowledged_by_user_id",
        "FOREIGN KEY (tenant_id, acknowledged_by_user_id) "
        "REFERENCES public.tenant_memberships (tenant_id, user_id)",
    ),
)

EVENT_INDEX: Final = "ix_listing_snapshots_account_created"
# The concurrent statements wait for older transactions, not for a table lock a writer holds, so
# they wait without the 5s limit (no app lock conflicts with theirs) but never past 120s each.
CONCURRENT_START: Final = ("SET lock_timeout = '0'", "SET statement_timeout = '120s'")
CONCURRENT_END: Final = ("SET statement_timeout = DEFAULT", LOCK_TIMEOUT)

STEPS: Final = (
    "01_listing_keyword_sets",
    "02_purge_order",
    "03_account_purge",
    "04_fks",
)

# Every refusal runs before anything is dropped, so a refused downgrade changes nothing.
REFUSE: Final = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.listing_keyword_sets)
     OR EXISTS (SELECT 1 FROM public.listing_issues WHERE acknowledged_at IS NOT NULL) THEN
    RAISE EXCEPTION '0047 downgrade refused: Week 2 rows or values exist' USING ERRCODE = 'GRD01';
  END IF;
END
$$;
"""


def _execute(statement: str) -> None:
    # Every colon is escaped (as in 0042), so `text()` never reads one as a bind.
    op.execute(sa.text(statement.replace(":", "\\:")))


def _run_sql(name: str) -> None:
    _execute((SQL_DIR / name).read_text(encoding="utf-8"))


def _a1_statements() -> list[str]:
    statements = []
    for table, columns, checks in HOT:
        actions = [f"ADD COLUMN IF NOT EXISTS {name} {kind}" for name, kind in columns]
        for name, definition in checks:
            actions.append(f"DROP CONSTRAINT IF EXISTS {name}")
            actions.append(f"ADD CONSTRAINT {name} CHECK ({definition}) NOT VALID")
        statements.append(f"ALTER TABLE public.{table} " + ", ".join(actions))
    return statements


def _a1b_statements() -> list[str]:
    """Each FK added NOT VALID only when absent: no DROP CONSTRAINT, so the statement takes
    SHARE ROW EXCLUSIVE on both tables and never ACCESS EXCLUSIVE."""
    return [f"""
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{name}'
                    AND conrelid = 'public.{table}'::regclass) THEN
    ALTER TABLE public.{table} ADD CONSTRAINT {name} {definition} NOT VALID;
  END IF;
END
$$;
""" for table, name, definition in HOT_FKS]  # noqa: S608 - module constants only, no input


def _a2_statements() -> list[str]:
    checks = [
        f"ALTER TABLE public.{table} VALIDATE CONSTRAINT {name}"
        for table, _columns, constraints in HOT
        for name, _definition in constraints
    ]
    fks = [
        f"ALTER TABLE public.{table} VALIDATE CONSTRAINT {name}"
        for table, name, _definition in HOT_FKS
    ]
    return checks + fks


def _concurrently(statement: str) -> list[str]:
    return [*CONCURRENT_START, statement, *CONCURRENT_END]


def _drop_if_invalid(index: str) -> str:
    """A leftover INVALID index from a stopped CONCURRENTLY build: a plain DROP (no scan, the
    table's lock held for milliseconds under lock_timeout), as `DROP INDEX CONCURRENTLY` cannot
    run in a DO block."""
    return f"""
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_index i
              WHERE i.indexrelid = to_regclass('public.{index}') AND NOT i.indisvalid) THEN
    DROP INDEX public.{index};
  END IF;
END
$$;
"""  # noqa: S608 - module constants only, no input


def _a3_statements() -> list[str]:
    return [
        _drop_if_invalid(EVENT_INDEX),
        *_concurrently(
            f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {EVENT_INDEX} "
            "ON public.listing_snapshots (tenant_id, marketplace_account_id, created_at)"
        ),
    ]


def _autocommit(statements: list[str]) -> None:
    with op.get_context().autocommit_block():
        op.execute(LOCK_TIMEOUT)
        for statement in statements:
            _execute(statement)


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    _autocommit(_a1_statements())  # A1a
    _autocommit(_a1b_statements())  # A1b
    _autocommit(_a2_statements())  # A2
    _autocommit(_a3_statements())  # A3
    # B: the session setting survives each block's commit; restated for the transaction
    op.execute(LOCK_TIMEOUT)
    for step in STEPS:
        _run_sql(f"{step}.up.sql")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    _execute(REFUSE)
    _autocommit(_concurrently(f"DROP INDEX CONCURRENTLY IF EXISTS public.{EVENT_INDEX}"))
    op.execute(LOCK_TIMEOUT)
    for step in reversed(STEPS):
        _run_sql(f"{step}.down.sql")
    # A down, in the same transaction (local and CI only): a dropped column takes its CHECK and
    # its FK with it
    for table, columns, _checks in reversed(HOT):
        drops = ", ".join(f"DROP COLUMN IF EXISTS {name}" for name, _kind in reversed(columns))
        _execute(f"ALTER TABLE public.{table} {drops}")
