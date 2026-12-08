"""v2_week1_v11: the Week 1 v1.1 schema (health contract, fix safety, bulk reliability, adapter
contract), one expand-only revision

CANON.md ledger row 0046 (chained on `0045_v2_bulk_draft`, the single `alembic heads` output).
Design: docs/plans/V2-0046-DESIGN.md, narrowed: no `fix_failed` listing event or worker restore
(a failed fix leaves the listing as V1 does), and loose bounds on points not yet confirmed. Runs as migrator; every phase starts with
`SET lock_timeout = '5s'`, so a busy table makes the step fail fast instead of queueing writers.

No table is scanned while ACCESS EXCLUSIVE is held.

**Phase A1** (autocommit, one idempotent `ALTER TABLE` per table, so a rerun repeats it as a
no-op): on the busy or growing tables `agent_runs`, `health_scans` and `listing_snapshots`, the
new nullable columns with no default (catalog only) and each CHECK as `DROP CONSTRAINT IF EXISTS`
plus `ADD CONSTRAINT ... NOT VALID` in the same statement (the 0022 form: there is never a moment
without the constraint). ACCESS EXCLUSIVE is held for milliseconds and nothing is scanned.
* `agent_runs`: `marketplace`, `feature` and `sku`, the cost-report tags (DOC:412, 462). A tag
  CHECK must never fail a cost-record write, so `marketplace` allows the five contract
  `Marketplace` values (the record field is typed `Marketplace`, so the app cannot write another
  value; a unit parity test pins the list to the enum) and `feature` is a snake_case shape only:
  the closed `RunFeature` list lives in the contract, not here. `sku` is 1..200 characters, as
  `listing_snapshots.seller_sku`.
* `health_scans`: the v1.1 summary columns `content_band`, `compliance_score`,
  `compliance_state`, `compliance_coverage` and `category_pack_version`. `band` keeps meaning
  `overall` (no `overall` column; a comment says so). Nothing ties `content_band` or
  `compliance_state` to `hard_gates`: the gate list is not confirmed (DOC:153).
* `listing_snapshots`: `field_digests` (field path -> hex sha256) and `normalised_errors`
  (`NormalisedError` items); its marketplace CHECK takes the five values (the account FK still
  refuses a marketplace with no account).
`listings` is not touched in phase A: its only planned change was the `fix_failed` event, which
the overrides removed.

**Phase A2** (autocommit): `VALIDATE CONSTRAINT` for every A1 constraint, generated from the same
list. SHARE UPDATE EXCLUSIVE, so reads and writes go on; every new value is NULL or in a superset.

**Phase A3** (autocommit): `uq_optimization_versions_open` takes `validated` into its predicate,
rebuilt CONCURRENTLY under a temporary name and renamed, so the name `app/db/integrity.py` maps to
`LISTING_BUSY` is kept. A `DO` block first finishes an interrupted swap (old name gone, `_next`
valid: rename only), so a rerun never drops the only index.

**Phase B** (one transaction, `sql/0046/`, each an up/down pair):
1. `01_v2_marketplaces`: `evaluation_dimensions` and `evaluation_checks` take the five values.
2. `02_marketplace_capabilities`: the platform capability matrix (content immutable, only
   `is_current` moves, never deleted; SELECT only for the app roles). Rows come from the
   `capabilities load` CLI, not from this migration.
3. `03_audit_allowlist`: `marketplace_capabilities` audited on `is_current`.
4. `04_fix_state`: the `validated` fix state and `validated_at`.
5. `05_fix_events`: the append-only fix history (RLS, the 0042/07 append-only guard, read roles
   see no listing text), a backfilled `state` row per existing fix, and the log triggers that
   write a `state` row for every new fix and every state move, whichever image wrote it.
6. `06_fix_guard`: `optimization_versions_guard()` with `validated`; the legacy
   `proposed -> approved` edge stays open only for a fix with no `validation` event.
7. `07_batch_items`: one row per bulk-draft item (RLS, app_rw updates the progress columns only).
8. `08_purge_order`, `09_account_purge`: both purges take the two new tables.
9. `10_late_fks`: the FKs to `listings`, `listing_versions` and `products`, last, so the SHARE ROW
   EXCLUSIVE lock on those busy tables is held only until the commit.
If B fails it rolls back on its own and A stays (an expansion only); a rerun repeats A as no-ops,
then B. Alembic stamps the revision at the end of B.

Downgrade (local and CI only, RULES.md "No prod downgrade") refuses first (GRD01), before
anything changes, while any new row or value exists: a fix event other than a backfilled one, a
batch item, a `validated` fix or `validated_at`, a definition row on a new marketplace, a tag on
`agent_runs`, a v1.1 summary on `health_scans`, a digest, a normalised error or a new marketplace
on `listing_snapshots`. Then it swaps the open index back (autocommit), and in one transaction runs
the B down files in reverse and drops the A columns, restoring the snapshot marketplace CHECK.

Squawk (report-only): VALIDATE inside the transaction on the small `evaluation_*` and
`optimization_versions` tables, and the DROP COLUMNs of the downgrade, are expected.

Revision ID: 0046_v2_week1_v11
Revises: 0045_v2_bulk_draft
Create Date: 2026-12-08

"""

from collections.abc import Sequence
from pathlib import Path
from typing import Final

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0046_v2_week1_v11"
down_revision: str | Sequence[str] | None = "0045_v2_bulk_draft"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SQL_DIR: Final = Path(__file__).resolve().parents[1] / "sql" / "0046"
LOCK_TIMEOUT: Final = "SET lock_timeout = '5s'"
# = mkos_schemas.enums.Marketplace (tests/unit/test_0046_sql_parity.py)
MARKETPLACES: Final = "('amazon', 'flipkart', 'myntra', 'meesho', 'nykaa')"

# Phase A1: (table, new columns, constraints). Every column is nullable with no default.
HOT: Final[tuple[tuple[str, tuple[tuple[str, str], ...], tuple[tuple[str, str], ...]], ...]] = (
    (
        "agent_runs",
        (("marketplace", "text"), ("feature", "text"), ("sku", "text")),
        (
            ("ck_agent_runs_marketplace", f"marketplace IN {MARKETPLACES}"),
            ("ck_agent_runs_feature", "feature ~ '^[a-z][a-z0-9_]{0,31}$'"),
            ("ck_agent_runs_sku", "char_length(sku) BETWEEN 1 AND 200"),
        ),
    ),
    (
        "health_scans",
        (
            ("content_band", "text"),
            ("compliance_score", "numeric(5, 2)"),
            ("compliance_state", "text"),
            ("compliance_coverage", "numeric(5, 4)"),
            ("category_pack_version", "integer"),
        ),
        (
            (
                "ck_health_scans_content_band",
                "content_band IN ('healthy', 'needs_work', 'at_risk', 'critical')",
            ),
            ("ck_health_scans_compliance_score", "compliance_score BETWEEN 0 AND 100"),
            (
                "ck_health_scans_compliance_state",
                "compliance_state IN ('clear', 'issues', 'blocked')",
            ),
            ("ck_health_scans_compliance_coverage", "compliance_coverage BETWEEN 0 AND 1"),
            ("ck_health_scans_category_pack_version", "category_pack_version >= 1"),
            # a compliance section has its state and coverage; its score may be null
            (
                "ck_health_scans_compliance",
                "(compliance_state IS NULL) = (compliance_coverage IS NULL) "
                "AND (compliance_score IS NULL OR compliance_state IS NOT NULL)",
            ),
        ),
    ),
    (
        "listing_snapshots",
        (("field_digests", "jsonb"), ("normalised_errors", "jsonb")),
        (
            ("ck_listing_snapshots_marketplace", f"marketplace IN {MARKETPLACES}"),
            # field path -> lowercase hex sha256 of that field (DOC:398)
            (
                "ck_listing_snapshots_field_digests",
                "jsonb_typeof(field_digests) = 'object' "
                "AND pg_column_size(field_digests) <= 262144 "
                "AND NOT jsonb_path_exists(field_digests, "
                '\'$.* ? (@.type() != "string" || !(@ like_regex "^[0-9a-f]{64}$"))\')',
            ),
            (
                "ck_listing_snapshots_normalised_errors",
                "jsonb_typeof(normalised_errors) = 'array' "
                "AND pg_column_size(normalised_errors) <= 1048576",
            ),
        ),
    ),
)
HEALTH_SCAN_SUMMARY: Final = (
    "content_band, compliance_score, compliance_state, compliance_coverage, category_pack_version"
)
BAND_COMMENT: Final = (
    "COMMENT ON COLUMN public.health_scans.band IS 'The overall band: the worse of Content "
    "Quality (content_band) and the compliance gate. score, coverage and confidence are Content "
    "Quality.'"
)

OPEN_INDEX: Final = "uq_optimization_versions_open"
OPEN_STATES: Final = "('proposed', 'validated', 'approved', 'published')"
OPEN_STATES_0042: Final = "('proposed', 'approved', 'published')"

STEPS: Final = (
    "01_v2_marketplaces",
    "02_marketplace_capabilities",
    "03_audit_allowlist",
    "04_fix_state",
    "05_fix_events",
    "06_fix_guard",
    "07_batch_items",
    "08_purge_order",
    "09_account_purge",
    "10_late_fks",
)

# Every refusal runs before anything is dropped, so a refused downgrade changes nothing.
REFUSE: Final = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.fix_events WHERE reason_code IS DISTINCT FROM 'backfilled_0046')
     OR EXISTS (SELECT 1 FROM public.batch_items)
     OR EXISTS (SELECT 1 FROM public.optimization_versions
                 WHERE state = 'validated' OR validated_at IS NOT NULL)
     OR EXISTS (SELECT 1 FROM public.evaluation_dimensions
                 WHERE marketplace NOT IN ('amazon', 'flipkart'))
     OR EXISTS (SELECT 1 FROM public.evaluation_checks
                 WHERE marketplace NOT IN ('amazon', 'flipkart'))
     OR EXISTS (SELECT 1 FROM public.agent_runs
                 WHERE marketplace IS NOT NULL OR feature IS NOT NULL OR sku IS NOT NULL)
     OR EXISTS (SELECT 1 FROM public.health_scans
                 WHERE content_band IS NOT NULL OR compliance_score IS NOT NULL
                    OR compliance_state IS NOT NULL OR compliance_coverage IS NOT NULL
                    OR category_pack_version IS NOT NULL)
     OR EXISTS (SELECT 1 FROM public.listing_snapshots
                 WHERE field_digests IS NOT NULL OR normalised_errors IS NOT NULL
                    OR marketplace NOT IN ('amazon', 'flipkart')) THEN
    RAISE EXCEPTION '0046 downgrade refused: v1.1 rows or values exist' USING ERRCODE = 'GRD01';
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
    statements.append(
        f"GRANT SELECT ({HEALTH_SCAN_SUMMARY}) ON public.health_scans TO app_ro, app_platform_ro"
    )
    statements.append(BAND_COMMENT)
    return statements


def _a2_statements() -> list[str]:
    return [
        f"ALTER TABLE public.{table} VALIDATE CONSTRAINT {name}"
        for table, _columns, checks in HOT
        for name, _definition in checks
    ]


def _swap_open_index(states: str) -> list[str]:
    """Phase A3 (and its down): the open-fix index rebuilt CONCURRENTLY with `states`, same name."""
    finish = f"""
DO $$
BEGIN
  IF to_regclass('public.{OPEN_INDEX}') IS NULL
     AND EXISTS (SELECT 1 FROM pg_index i
                  WHERE i.indexrelid = to_regclass('public.{OPEN_INDEX}_next')
                    AND i.indisvalid) THEN
    ALTER INDEX public.{OPEN_INDEX}_next RENAME TO {OPEN_INDEX};
  END IF;
END
$$;
"""  # noqa: S608 - module constants only, no input
    return [
        finish,
        f"DROP INDEX CONCURRENTLY IF EXISTS public.{OPEN_INDEX}_next",
        f"CREATE UNIQUE INDEX CONCURRENTLY {OPEN_INDEX}_next ON public.optimization_versions "
        f"(tenant_id, listing_id) WHERE state IN {states}",
        f"DROP INDEX CONCURRENTLY IF EXISTS public.{OPEN_INDEX}",
        f"ALTER INDEX public.{OPEN_INDEX}_next RENAME TO {OPEN_INDEX}",
    ]


def _autocommit(statements: list[str]) -> None:
    with op.get_context().autocommit_block():
        op.execute(LOCK_TIMEOUT)
        for statement in statements:
            _execute(statement)


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    _autocommit(_a1_statements())  # A1
    _autocommit(_a2_statements())  # A2
    _autocommit(_swap_open_index(OPEN_STATES))  # A3
    # B: the session setting survives each block's commit; restated for the transaction
    op.execute(LOCK_TIMEOUT)
    for step in STEPS:
        _run_sql(f"{step}.up.sql")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    _execute(REFUSE)
    _autocommit(_swap_open_index(OPEN_STATES_0042))
    op.execute(LOCK_TIMEOUT)
    for step in reversed(STEPS):
        _run_sql(f"{step}.down.sql")
    # A down, in the same transaction (local and CI only)
    _execute("COMMENT ON COLUMN public.health_scans.band IS NULL")
    for table, columns, _checks in reversed(HOT):
        drops = ", ".join(f"DROP COLUMN IF EXISTS {name}" for name, _kind in columns)
        _execute(f"ALTER TABLE public.{table} {drops}")
    _execute(
        "ALTER TABLE public.listing_snapshots "
        "DROP CONSTRAINT IF EXISTS ck_listing_snapshots_marketplace, "
        "ADD CONSTRAINT ck_listing_snapshots_marketplace "
        "CHECK (marketplace IN ('amazon', 'flipkart')) NOT VALID"
    )
    _execute(
        "ALTER TABLE public.listing_snapshots VALIDATE CONSTRAINT ck_listing_snapshots_marketplace"
    )
