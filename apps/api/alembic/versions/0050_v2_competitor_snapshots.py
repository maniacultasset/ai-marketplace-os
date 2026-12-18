"""v2_competitor_snapshots: the Week 3 comparables table, one expand-only revision

CANON.md ledger row 0050 (the reserved name, the second of the Week 3 chain 0047 -> 0048 -> 0050
-> 0051; chained on `0048_v2_category_registry`, the single `alembic heads` output when the step
started). Record: DATABASE.md Appendix F. It holds the tenant table `comparables` only (v2-6
W3CA-08, CODE-PLAN T15 without the gaps columns and their `health_scans` FK: W3-ADV-PRE, Q14).

Runs as migrator, in one transaction, `SET lock_timeout = '5s'` first (`sql/0050/`, each an
up/down pair):
* `01_comparables`: the tenant table with no FK (CHECKs: items at most 10, query at most 3, each
  jsonb at most 256 KiB, the ASIN pattern, the pricing state, the closed `cannot_measure` list;
  the listing and account indexes; app_rw SELECT, INSERT and DELETE, no UPDATE; the read roles
  see no items, own item, query or pricing state; RLS template). Money is kept as given:
  `MarketAmount` text plus currency inside the jsonb, no conversion.
* `02_purge_order`: `purge_tenant_order()` is 0048's body plus `comparables` right after
  `listing_keyword_sets` (ahead of job_runs, health_scans, listings and marketplace_accounts).
* `03_account_purge`: `purge_marketplace_account()` is 0047's body (0048 does not touch it) plus
  one counted `comparables` DELETE (the sets of a doomed listing or read through the account)
  before the job, listing and account deletes; its lease check and job DELETE also match a
  doomed listing's `competitor_refresh` jobs by `entity_id` (their `listing_id` is NULL).
* `04_fks`: every FK of the new table, `tenants` first, then listings (CASCADE), marketplace
  accounts (NO ACTION) and job runs (`SET NULL (job_run_id)`), so the referenced tables are
  locked (SHARE ROW EXCLUSIVE, writers wait at most 5 s) only at the tail. A failed run rolls
  back whole; a rerun starts again.

Downgrade (local and CI only, RULES.md "No prod downgrade") refuses first (GRD01) while a set
exists, then runs the down files in reverse in the same transaction (both purges back to their
previous bodies byte for byte). A row written between the refusal and the drop is not refused
(acceptable off prod).

Squawk (report-only): "adding foreign key" notices on the empty table are expected.

Revision ID: 0050_v2_competitor_snapshots
Revises: 0048_v2_category_registry
Create Date: 2026-12-14

"""

from collections.abc import Sequence
from pathlib import Path
from typing import Final

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0050_v2_competitor_snapshots"
down_revision: str | Sequence[str] | None = "0048_v2_category_registry"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SQL_DIR: Final = Path(__file__).resolve().parents[1] / "sql" / "0050"
LOCK_TIMEOUT: Final = "SET lock_timeout = '5s'"

STEPS: Final = (
    "01_comparables",
    "02_purge_order",
    "03_account_purge",
    "04_fks",
)

# The refusal runs before anything is dropped, so a refused downgrade changes nothing.
REFUSE: Final = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.comparables) THEN
    RAISE EXCEPTION '0050 downgrade refused: comparable sets exist' USING ERRCODE = 'GRD01';
  END IF;
END
$$;
"""


def _execute(statement: str) -> None:
    # Every colon is escaped (as in 0042), so `text()` never reads one as a bind (`'[]'::jsonb`).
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
