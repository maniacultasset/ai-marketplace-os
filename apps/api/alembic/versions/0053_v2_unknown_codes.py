"""v2_unknown_codes: unknown marketplace codes of the import and the monitor reach staff

CANON.md ledger row 0053. Record: DATABASE.md Appendix I. No table, column or stored row changes.

Runs as migrator, in one transaction, `SET lock_timeout = '5s'` first (`sql/0053/`, each an
up/down pair):
* `01_unknown_codes`: the SECURITY DEFINER aggregate `snapshot_unknown_codes()` over
  `listing_snapshots.normalised_errors` (codes, counts and dates only; EXECUTE for
  app_platform_ro only).
* `02_catalog`: `marketplace_error_catalog` is 0022's body plus the trailing column
  `from_snapshot`, plus the codes only a snapshot has shown.

The code before this revision reads the view by column name, so it runs on it unchanged: its
diagnosis pass finds no issue for a snapshot code and skips it.

Downgrade (local and CI only, RULES.md "No prod downgrade"): the 0022 view, then the function goes.
Nothing is stored, so nothing is refused.

Revision ID: 0053_v2_unknown_codes
Revises: 0051_v2_fee_tables
Create Date: 2026-12-23

"""

from collections.abc import Sequence
from pathlib import Path
from typing import Final

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0053_v2_unknown_codes"
down_revision: str | Sequence[str] | None = "0051_v2_fee_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SQL_DIR: Final = Path(__file__).resolve().parents[1] / "sql" / "0053"
LOCK_TIMEOUT: Final = "SET lock_timeout = '5s'"

STEPS: Final = ("01_unknown_codes", "02_catalog")


def _run_sql(name: str) -> None:
    # Every colon is escaped (as in 0042), so `text()` never reads one as a bind.
    op.execute(sa.text((SQL_DIR / name).read_text(encoding="utf-8").replace(":", "\\:")))


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    for step in STEPS:
        _run_sql(f"{step}.up.sql")


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    for step in reversed(STEPS):
        _run_sql(f"{step}.down.sql")
