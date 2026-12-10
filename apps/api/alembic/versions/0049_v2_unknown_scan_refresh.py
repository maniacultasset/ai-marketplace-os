"""v2_unknown_scan_refresh: the three CHECKs the owner-approved 3.0.0 values need (10 Dec)

CANON.md ledger row 0049 (chained on `0046_v2_week1_v11`, the single `alembic heads` output on
main; 0047 and 0048 stay reserved for market data and the category registry). Runs as migrator,
expand only, no new column, table or grant; every phase starts with `SET lock_timeout = '5s'`.

* `ck_health_scans_band` (0042) takes `insufficient_data`: `band` holds the report's `overall`
  (`OverallBand`), which reads "not enough data" on an empty or thin scan.
* `ck_health_scans_compliance_state` (0046) takes `unknown`: no C check could be scored.
* `ck_listing_snapshots_origin` (0042) takes `scan_refresh`: the fresh read a scan of a published
  listing makes before it scores (P0-3).

`ck_health_scans_content_band` is unchanged: Content Quality's band stays a `HealthBand`.

**Phase A1** (autocommit, one idempotent `ALTER TABLE` per table): each CHECK as `DROP CONSTRAINT
IF EXISTS` plus `ADD CONSTRAINT ... NOT VALID` in the same statement (the 0022 and 0046 form: there
is never a moment without the constraint). ACCESS EXCLUSIVE for milliseconds, nothing scanned.

**Phase A2** (autocommit): `VALIDATE CONSTRAINT` for each, under SHARE UPDATE EXCLUSIVE, so reads
and writes go on; every existing value is in the wider list. A rerun repeats both as no-ops.

Downgrade (local and CI only, RULES.md "No prod downgrade") refuses first (GRD01) while any row
holds a new value, then restores the 0042 and 0046 lists in the same two phases.

Revision ID: 0049_v2_unknown_scan_refresh
Revises: 0046_v2_week1_v11
Create Date: 2026-12-10

"""

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0049_v2_unknown_scan_refresh"
down_revision: str | Sequence[str] | None = "0046_v2_week1_v11"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT: Final = "SET lock_timeout = '5s'"
# = mkos_schemas.health.OverallBand, ComplianceState and the API's SnapshotOrigin
# (tests/unit/test_0049_sql_parity.py)
BANDS: Final = "('healthy', 'needs_work', 'at_risk', 'critical', 'insufficient_data')"
STATES: Final = "('clear', 'issues', 'blocked', 'unknown')"
ORIGINS: Final = "('status_sync', 'catalog_import', 'monitor', 'fix_verify', 'scan_refresh')"
# what the downgrade puts back (0042/05, 0046 A1 and 0042/04)
BANDS_0042: Final = "('healthy', 'needs_work', 'at_risk', 'critical')"
STATES_0046: Final = "('clear', 'issues', 'blocked')"
ORIGINS_0042: Final = "('status_sync', 'catalog_import', 'monitor', 'fix_verify')"

# (table, constraint, column, up list, down list)
CHECKS: Final[tuple[tuple[str, str, str, str, str], ...]] = (
    ("health_scans", "ck_health_scans_band", "band", BANDS, BANDS_0042),
    (
        "health_scans",
        "ck_health_scans_compliance_state",
        "compliance_state",
        STATES,
        STATES_0046,
    ),
    ("listing_snapshots", "ck_listing_snapshots_origin", "origin", ORIGINS, ORIGINS_0042),
)

# Before anything is dropped, so a refused downgrade changes nothing.
REFUSE: Final = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.health_scans
              WHERE band = 'insufficient_data' OR compliance_state = 'unknown')
     OR EXISTS (SELECT 1 FROM public.listing_snapshots WHERE origin = 'scan_refresh') THEN
    RAISE EXCEPTION '0049 downgrade refused: insufficient_data, unknown or scan_refresh rows exist'
      USING ERRCODE = 'GRD01';
  END IF;
END
$$;
"""


def _execute(statement: str) -> None:
    # Every colon is escaped (as in 0042 and 0046), so `text()` never reads one as a bind.
    op.execute(sa.text(statement.replace(":", "\\:")))


def _a1_statements(down: bool) -> list[str]:
    tables: dict[str, list[str]] = {}
    for table, name, column, up_list, down_list in CHECKS:
        values = down_list if down else up_list
        tables.setdefault(table, []).extend(
            [
                f"DROP CONSTRAINT IF EXISTS {name}",
                f"ADD CONSTRAINT {name} CHECK ({column} IN {values}) NOT VALID",
            ]
        )
    return [
        f"ALTER TABLE public.{table} " + ", ".join(actions) for table, actions in tables.items()
    ]


def _a2_statements() -> list[str]:
    return [f"ALTER TABLE public.{table} VALIDATE CONSTRAINT {name}" for table, name, *_ in CHECKS]


def _autocommit(statements: list[str]) -> None:
    with op.get_context().autocommit_block():
        op.execute(LOCK_TIMEOUT)
        for statement in statements:
            _execute(statement)


def upgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    _autocommit(_a1_statements(down=False))  # A1
    _autocommit(_a2_statements())  # A2
    op.execute(LOCK_TIMEOUT)


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    _execute(REFUSE)
    _autocommit(_a1_statements(down=True))
    _autocommit(_a2_statements())
    op.execute(LOCK_TIMEOUT)
