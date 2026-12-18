"""v2_category_registry: the Week 3 category-request table, one expand-only revision

CANON.md ledger row 0048 (the reserved name, chained on `0047_v2_market_data`, the single
`alembic heads` output when the step started). Record: DATABASE.md Appendix E. It holds the tenant
table `category_requests` only; the reserved `category_registry` table is not created (the
registry is the data file `app/core/data/category_registry.json`, v2-7 D2).

Runs as migrator, in one transaction, `SET lock_timeout = '5s'` first (`sql/0048/`, each an
up/down pair):
* `01_category_requests`: the tenant table with no FK (CHECKs, the partial unique per product,
  the FK-side indexes, `set_updated_at`, app_rw SELECT, INSERT and UPDATE of the words, the key
  and `updated_at` only, read roles see no words, RLS template).
* `02_purge_order`: `purge_tenant_order()` is 0047's body plus the new table ahead of `products`.
  `purge_marketplace_account()` is untouched: a request names no account or listing.
* `03_fks`: every FK of the new table, `tenants` first, then `products` and `tenant_memberships`,
  so the referenced tables are locked (SHARE ROW EXCLUSIVE, writers wait at most 5 s) only at the
  tail; only 04's CREATE FUNCTION (no lock on another table, milliseconds) runs after them. A
  failed run rolls back whole; a rerun starts again.
* `04_category_request_counts`: the staff aggregate `category_request_counts(since)` (v2-7
  CODE-PLAN B7), migrator-owned SECURITY DEFINER with a pinned search_path, EXECUTE for
  app_platform_ro only: the keys at least two tenants typed with their counts, the rest folded
  into one row; no tenant, product or member id. It is the only read of `words_key` outside a
  tenant, so the staff CLI (W3C-39) needs no migration of its own.

Downgrade (local and CI only, RULES.md "No prod downgrade") refuses first (GRD01) while a request
exists, then runs the down files in reverse in the same transaction (the purge back to 0047's
body byte for byte). A row written between the refusal and the drop is not refused (acceptable
off prod).

Squawk (report-only): "adding foreign key" notices on the empty table are expected.

Revision ID: 0048_v2_category_registry
Revises: 0047_v2_market_data
Create Date: 2026-12-14

"""

from collections.abc import Sequence
from pathlib import Path
from typing import Final

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0048_v2_category_registry"
down_revision: str | Sequence[str] | None = "0047_v2_market_data"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SQL_DIR: Final = Path(__file__).resolve().parents[1] / "sql" / "0048"
LOCK_TIMEOUT: Final = "SET lock_timeout = '5s'"

STEPS: Final = (
    "01_category_requests",
    "02_purge_order",
    "03_fks",
    "04_category_request_counts",
)

# The refusal runs before anything is dropped, so a refused downgrade changes nothing.
REFUSE: Final = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.category_requests) THEN
    RAISE EXCEPTION '0048 downgrade refused: category requests exist' USING ERRCODE = 'GRD01';
  END IF;
END
$$;
"""


def _execute(statement: str) -> None:
    # Every colon is escaped (as in 0042), so `text()` never reads one as a bind
    # (`[[:cntrl:]]` in the CHECKs).
    op.execute(sa.text(statement.replace(":", "\\:")))


def _run_sql(name: str) -> None:
    _execute((SQL_DIR / name).read_text(encoding="utf-8"))


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    for step in STEPS:
        _run_sql(f"{step}.up.sql")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    _execute(REFUSE)
    for step in reversed(STEPS):
        _run_sql(f"{step}.down.sql")
