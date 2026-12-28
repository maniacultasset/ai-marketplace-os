"""v2_product_research: a stored research can belong to a product, one expand-only revision

CANON.md ledger row 0054 (V2 Week 2, T10, for T14 and T15 too; chained on `0051_v2_fee_tables`, the
single `alembic heads` output when the step started; 0053 is not in the chain). Record:
DATABASE.md Appendix I. It adds to the one table `comparables` and restates one function.

Runs as migrator, in one transaction, `SET lock_timeout = '5s'` first (`sql/0054/`, each an
up/down pair):
* `01_product_owner`: `listing_id` may be NULL; `product_id` and `own_price` are new and nullable;
  a CHECK for exactly one owner (`listing_id` or `product_id`) and one for `own_price` (an object
  of at most 1 KiB); the product index; the read roles see `product_id`, never `own_price`.
* `02_account_purge`: `purge_marketplace_account()` is 0050's body, whose lease check and job
  DELETE also match a `competitor_refresh` job by the account its payload names (the entity of a
  product's research is the product, not a listing of the account).
* `03_fks`: the FK to `products` on (tenant_id, product_id), CASCADE, last.

Old rows keep their listing, with no backfill. Code from before runs on this schema: it writes
`listing_id` and never names the new columns. RLS, the app_rw grants, `purge_tenant_order()` and
`audit_allowlist()` do not change: they already cover the new rows.

Downgrade (local and CI only, RULES.md "No prod downgrade") refuses first (GRD01) while a set has
a product or an own price, then runs the down files in reverse in the same transaction (the
account purge back to 0050's body byte for byte). A row written between the refusal and the drop
is not refused (acceptable off prod).

Squawk (report-only): "adding foreign key", "adding check constraint" and "creating index" notices
are expected: the table is small (at most 10 rows per listing) and the locks are bounded.

Revision ID: 0054_v2_product_research
Revises: 0051_v2_fee_tables
Create Date: 2026-12-28

"""

from collections.abc import Sequence
from pathlib import Path
from typing import Final

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0054_v2_product_research"
down_revision: str | Sequence[str] | None = "0051_v2_fee_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SQL_DIR: Final = Path(__file__).resolve().parents[1] / "sql" / "0054"
LOCK_TIMEOUT: Final = "SET lock_timeout = '5s'"

STEPS: Final = (
    "01_product_owner",
    "02_account_purge",
    "03_fks",
)

# The refusal runs before anything is dropped, so a refused downgrade changes nothing.
REFUSE: Final = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.comparables
              WHERE product_id IS NOT NULL OR own_price IS NOT NULL) THEN
    RAISE EXCEPTION '0054 downgrade refused: product research or own prices exist'
      USING ERRCODE = 'GRD01';
  END IF;
END
$$;
"""


def _execute(statement: str) -> None:
    # Every colon is escaped (as in 0042), so `text()` never reads one as a bind.
    op.execute(sa.text(statement.replace(":", "\\:")))


def _run_sql(name: str) -> None:
    _execute((SQL_DIR / name).read_text(encoding="utf-8"))


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    for step in STEPS:
        _run_sql(f"{step}.up.sql")


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    _execute(REFUSE)
    for step in reversed(STEPS):
        _run_sql(f"{step}.down.sql")
