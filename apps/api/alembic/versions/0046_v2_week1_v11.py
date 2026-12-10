"""v2_week1_v11: the Week 1 v1.1 schema (health contract, fix safety, bulk reliability, adapter
contract), one expand-only revision

CANON.md ledger row 0046 (chained on `0045_v2_bulk_draft`, the single `alembic heads` output).
Design: DATABASE.md Appendix C (the committed record), narrowed: no `fix_failed` listing event or
worker restore (a failed fix leaves the listing as V1 does), and loose bounds on points not yet
confirmed. Runs as migrator; every phase starts with `SET lock_timeout = '5s'`, so a busy table
makes the step fail fast instead of queueing writers.

No table is scanned while ACCESS EXCLUSIVE is held, and no existing table is held in ACCESS
EXCLUSIVE beyond one catalog-only statement.

**Phase A1** (autocommit, one idempotent `ALTER TABLE` per table, so a rerun repeats it as a
no-op): the new nullable columns with no default (catalog only) and each CHECK as `DROP CONSTRAINT
IF EXISTS` plus `ADD CONSTRAINT ... NOT VALID` in the same statement (the 0022 form: there is never
a moment without the constraint). ACCESS EXCLUSIVE is held for milliseconds and nothing is scanned.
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
* `evaluation_dimensions`, `evaluation_checks`: the marketplace CHECK takes the five values, so a
  pack can be seeded before a marketplace has an adapter. The V1 tables keep amazon and flipkart.
* `optimization_versions`: the `validated` state (it passed the safety checks and waits for
  review), `validated_at`, and `ck_optimization_versions_validated` (a validated fix has its time
  and its after-version); app_rw may update `validated_at`.
`listings` is not touched: its only planned change was the `fix_failed` event, which the
overrides removed.

**Phase A2** (autocommit): `VALIDATE CONSTRAINT` for every A1 constraint, generated from the same
list. SHARE UPDATE EXCLUSIVE, so reads and writes go on; every existing value is NULL or in a
superset.

**Phase A3** (autocommit, on `optimization_versions`):
* `uq_optimization_versions_open` takes `validated` into its predicate, rebuilt CONCURRENTLY as
  `_next` and renamed, so the name `app/db/integrity.py` maps to `LISTING_BUSY` is kept (`_next` is
  mapped too, for the moment between the drop and the rename). See `_swap_open_index` for each
  rerun case: one valid unique index is always there.
* `uq_optimization_versions_tenant_id_id_listing_id`, built CONCURRENTLY and attached as a
  constraint (no scan), the key B's `fk_fix_events_fix_id` references, so a fix event can only name
  its fix's own listing.
The concurrent statements run with `lock_timeout = 0` and `statement_timeout = 120s`: they wait for
older transactions, which no other lock setting bounds, and their own lock blocks no app writer.

**Phase B** (one transaction, `sql/0046/`, each an up/down pair; 01 and 04 of the first draft moved
into phase A and their numbers are kept free). It takes no ACCESS EXCLUSIVE on an existing table,
and locks the busy tables only at its tail, in the order the fix request takes them:
* `02_marketplace_capabilities`: the platform capability matrix (content immutable, only
  `is_current` moves, never deleted; SELECT only for the app roles). Rows come from the
  `capabilities load` CLI, not from this migration.
* `03_audit_allowlist`: `marketplace_capabilities` audited on `is_current`.
* `05_fix_events`: the append-only fix history (RLS, the 0042/07 append-only guard, read roles see
  no listing text) and its log function.
* `06_fix_guard`: `optimization_versions_guard()` with `validated`; the legacy
  `proposed -> approved` edge stays open only for a fix with no `validation` event.
* `07_batch_items`: one row per bulk-draft item (RLS, app_rw updates the progress columns only).
* `08_purge_order`, `09_account_purge`: both purges take the two new tables.
* `10_late_fks`: the FKs to `listings`, `listing_versions`, `products` and `batches` (SHARE ROW
  EXCLUSIVE: writers wait until the commit, readers do not).
* `11_fix_log`: `optimization_versions` in SHARE ROW EXCLUSIVE, the FK to the fix, a backfilled
  `state` row per existing fix, then the log triggers that write a `state` row for every new fix
  and every state move, whichever image wrote it. The lock closes the gap between the backfill and
  the triggers.
If B fails it rolls back on its own and A stays (an expansion only); a rerun repeats A (the index
swap rebuilds once more), then B. Alembic stamps the revision at the end of B. A writer path that
locks the busy tables in another order can still deadlock with B's tail: Postgres aborts one side
(a 500 for that request, or a failed migrate job that a rerun repeats).

Downgrade (local and CI only, RULES.md "No prod downgrade") refuses first (GRD01) while any new
row or value exists: a fix event other than a backfilled one, a batch item, a `validated` fix or
`validated_at`, a definition row on a new marketplace, a tag on `agent_runs`, a v1.1 summary on
`health_scans`, a digest, a normalised error or a new marketplace on `listing_snapshots`. The
refusal runs inside the migration transaction and the index swap commits after it, so a row
written in between is not refused (acceptable off prod). Then it swaps the open index back as
`_prev` (autocommit), and in one transaction runs the B down files in reverse, drops the fix key
and the A columns and restores the 0042 CHECKs.

Squawk (report-only): the downgrade's VALIDATEs inside the transaction, its DROP COLUMNs, and the
DO blocks' plain `DROP INDEX` of an INVALID leftover (rerun only) are expected.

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
V1_MARKETPLACES: Final = "('amazon', 'flipkart')"
FIX_STATES: Final = (
    "('proposed', 'validated', 'approved', 'rejected', 'published', 'verified_live', "
    "'verify_failed')"
)
FIX_STATES_0042: Final = (
    "('proposed', 'approved', 'rejected', 'published', 'verified_live', 'verify_failed')"
)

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
    # the two listing-health definition tables take the five contract marketplaces, so a pack can
    # be seeded for a marketplace before it has an adapter (the V1 tables keep amazon, flipkart)
    (
        "evaluation_dimensions",
        (),
        (("ck_evaluation_dimensions_marketplace", f"marketplace IN {MARKETPLACES}"),),
    ),
    (
        "evaluation_checks",
        (),
        (("ck_evaluation_checks_marketplace", f"marketplace IN {MARKETPLACES}"),),
    ),
    # a fix gains the state `validated` (it passed the safety checks and waits for review) and its
    # time; every fix-safety payload lives in `fix_events`
    (
        "optimization_versions",
        (("validated_at", "timestamptz"),),
        (
            ("ck_optimization_versions_state", f"state IN {FIX_STATES}"),
            # a validated fix has its time and its drafted after-version
            (
                "ck_optimization_versions_validated",
                "state <> 'validated' OR (validated_at IS NOT NULL "
                "AND after_version_id IS NOT NULL)",
            ),
        ),
    ),
)
# What the downgrade puts back: (table, constraint, the 0042 definition).
RESTORE: Final = (
    (
        "evaluation_dimensions",
        "ck_evaluation_dimensions_marketplace",
        f"marketplace IN {V1_MARKETPLACES}",
    ),
    ("evaluation_checks", "ck_evaluation_checks_marketplace", f"marketplace IN {V1_MARKETPLACES}"),
    ("optimization_versions", "ck_optimization_versions_state", f"state IN {FIX_STATES_0042}"),
    ("listing_snapshots", "ck_listing_snapshots_marketplace", f"marketplace IN {V1_MARKETPLACES}"),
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
# the key `fix_events` references, so an event names its fix's own listing
FIX_LISTING_KEY: Final = "uq_optimization_versions_tenant_id_id_listing_id"
# The concurrent statements wait for older transactions, not for a table lock a writer holds, so
# they wait without the 5s limit (no app lock conflicts with theirs) but never past 120s each.
CONCURRENT_START: Final = ("SET lock_timeout = '0'", "SET statement_timeout = '120s'")
CONCURRENT_END: Final = ("SET statement_timeout = DEFAULT", LOCK_TIMEOUT)

# Steps 01 and 04 of the first draft moved into phase A (the numbers are kept, so the files keep
# their names in the docs and the pins).
STEPS: Final = (
    "02_marketplace_capabilities",
    "03_audit_allowlist",
    "05_fix_events",
    "06_fix_guard",
    "07_batch_items",
    "08_purge_order",
    "09_account_purge",
    "10_late_fks",
    "11_fix_log",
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
    statements.append("GRANT UPDATE (validated_at) ON public.optimization_versions TO app_rw")
    statements.append(BAND_COMMENT)
    return statements


def _a2_statements() -> list[str]:
    return [
        f"ALTER TABLE public.{table} VALIDATE CONSTRAINT {name}"
        for table, _columns, checks in HOT
        for name, _definition in checks
    ]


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


def _swap_open_index(states: str, temp: str) -> list[str]:
    """Phase A3 (and its down): the open-fix index rebuilt CONCURRENTLY with `states` under the
    temporary name `temp`, then renamed, so the name stays. Each rerun case:
    * `temp` invalid (its build stopped): dropped, then built again;
    * `temp` valid and the old index gone or dead (its DROP CONCURRENTLY stopped after marking
      it invalid): the build is skipped (IF NOT EXISTS), the dead one dropped, `temp` renamed.
    `temp` is valid whenever the old index is not, so one valid unique index is always there."""
    return [
        _drop_if_invalid(temp),
        *_concurrently(
            f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {temp} "
            f"ON public.optimization_versions (tenant_id, listing_id) WHERE state IN {states}"
        ),
        *_concurrently(f"DROP INDEX CONCURRENTLY IF EXISTS public.{OPEN_INDEX}"),
        f"ALTER INDEX public.{temp} RENAME TO {OPEN_INDEX}",
    ]


def _fix_listing_key() -> list[str]:
    """Phase A3: the unique key (tenant_id, id, listing_id), built CONCURRENTLY and attached as
    a constraint (ACCESS EXCLUSIVE for milliseconds, no scan), so B's `fk_fix_events_fix_id` ties
    each event to its fix's own listing."""
    return [
        _drop_if_invalid(FIX_LISTING_KEY),
        *_concurrently(
            f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {FIX_LISTING_KEY} "
            "ON public.optimization_versions (tenant_id, id, listing_id)"
        ),
        f"""
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = '{FIX_LISTING_KEY}'
                    AND conrelid = 'public.optimization_versions'::regclass) THEN
    ALTER TABLE public.optimization_versions
      ADD CONSTRAINT {FIX_LISTING_KEY} UNIQUE USING INDEX {FIX_LISTING_KEY};
  END IF;
END
$$;
""",  # noqa: S608 - module constants only, no input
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
    _autocommit(_swap_open_index(OPEN_STATES, f"{OPEN_INDEX}_next") + _fix_listing_key())  # A3
    # B: the session setting survives each block's commit; restated for the transaction
    op.execute(LOCK_TIMEOUT)
    for step in STEPS:
        _run_sql(f"{step}.up.sql")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    _execute(REFUSE)
    _autocommit(_swap_open_index(OPEN_STATES_0042, f"{OPEN_INDEX}_prev"))
    op.execute(LOCK_TIMEOUT)
    for step in reversed(STEPS):
        _run_sql(f"{step}.down.sql")
    # A down, in the same transaction (local and CI only)
    _execute(
        f"ALTER TABLE public.optimization_versions DROP CONSTRAINT IF EXISTS {FIX_LISTING_KEY}"
    )
    _execute("COMMENT ON COLUMN public.health_scans.band IS NULL")
    for table, columns, _checks in reversed(HOT):
        if columns:  # a dropped column takes its CHECKs and its column grants with it
            drops = ", ".join(f"DROP COLUMN IF EXISTS {name}" for name, _kind in columns)
            _execute(f"ALTER TABLE public.{table} {drops}")
    for table, name, definition in RESTORE:
        _execute(
            f"ALTER TABLE public.{table} DROP CONSTRAINT IF EXISTS {name}, "
            f"ADD CONSTRAINT {name} CHECK ({definition}) NOT VALID"
        )
        _execute(f"ALTER TABLE public.{table} VALIDATE CONSTRAINT {name}")
