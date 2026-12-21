"""v2_fee_tables: the Week 4 fee tables, one expand-only revision

CANON.md ledger row 0051 (the reserved name, the last of the Week 3 chain 0047 -> 0048 -> 0050
-> 0051; claimed with Profit, decision 33; chained on `0052_v2_fix_not_applied`: it was chained
on `0050_v2_competitor_snapshots` when the step started and was re-parented onto 0052 because 0052
shipped to prod first). Record: DATABASE.md Appendix H. It holds the
tenant table `fee_tables` only (v2-6 PROFIT-06a..c, CODE-PLAN T16 without `fee_estimates`, which
waits on Q42).

Runs as migrator, in one transaction, `SET lock_timeout = '5s'` first (`sql/0051/`, each an
up/down pair):
* `01_fee_tables`: the tenant table with no FK. `id` has no default (uuid5 from the service);
  `UNIQUE (tenant_id, marketplace, category)`; the marketplace CHECK takes all 5 `Marketplace`
  values (Q48); `category` is a slug (checked against category_templates in the service, Q49);
  `rules` is an opaque jsonb object of at most 16 KiB; `version >= 1`. No row is seeded, so a
  missing pair reads `not_set` (Q37: tenant-owned). app_rw SELECT, INSERT and UPDATE of `rules`,
  `version`, `updated_by` and `updated_at` only; no DELETE. The read roles never see `rules`. RLS
  template.
* `02_audit_allowlist`: `audit_allowlist()` is 0046's body plus `fee_table` (marketplace,
  category, version and a rules digest; never the rules).
* `03_purge_order`: `purge_tenant_order()` is 0050's body plus `fee_tables` last. The account
  purge is untouched: fee tables have no account and stay when an account goes.
* `04_fks`: `tenants` first (CASCADE), then `tenant_memberships` for `updated_by` (NO ACTION).

Downgrade (local and CI only, RULES.md "No prod downgrade") refuses first (GRD01) while a fee
table exists, then runs the down files in reverse in the same transaction (the allow-list and the
purge order back to their previous bodies byte for byte). A row written between the refusal and
the drop is not refused (acceptable off prod).

Squawk (report-only): "adding foreign key" notices on the empty table are expected.

Revision ID: 0051_v2_fee_tables
Revises: 0052_v2_fix_not_applied
Create Date: 2026-12-18

"""

from collections.abc import Sequence
from pathlib import Path
from typing import Final

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0051_v2_fee_tables"
down_revision: str | Sequence[str] | None = "0052_v2_fix_not_applied"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SQL_DIR: Final = Path(__file__).resolve().parents[1] / "sql" / "0051"
LOCK_TIMEOUT: Final = "SET lock_timeout = '5s'"

STEPS: Final = (
    "01_fee_tables",
    "02_audit_allowlist",
    "03_purge_order",
    "04_fks",
)

# The refusal runs before anything is dropped, so a refused downgrade changes nothing.
REFUSE: Final = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.fee_tables) THEN
    RAISE EXCEPTION '0051 downgrade refused: fee tables exist' USING ERRCODE = 'GRD01';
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
