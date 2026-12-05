"""v2_listing_health: the V2 listing-health foundation (Week 1 M1-03)

CANON.md ledger row 0042 (claimed with the user's OK, 2026-12-05; chained on
`0041_category_suggestion_flags`). ONE revision for the Week 1 plan's tables (TL:449-463, TL:552).
Expand only, as migrator, with `lock_timeout = '5s'`.

Steps, in `sql/0042/` (each an up/down pair):

1. `01_evaluation_dimensions`, `02_evaluation_checks`: the platform definition tables, versioned
   by `checks_version` like `category_templates` (no tenant, no RLS).
2. `03_platform_guards`: content immutable, only `is_current` moves, never deleted; SELECT only for
   the app roles; `audit_allowlist()` gains `evaluation_checks`.
3. `04_listing_snapshots`: what a marketplace showed for one SKU (v2-1 writes it); append-only by
   grant; the 0005 RLS template; the read roles never see its five jsonb columns.
4. `05_health_scans`, `06_health_check_results`: one finished scan (of a draft version or of a
   snapshot, exactly one) and its check results, SELECT and INSERT only for app_rw; the result
   CHECK mirrors the contract's `CheckResult` rule.
5. `07_append_only_guard`: `listing_health_append_only()` refuses UPDATE, DELETE and TRUNCATE on
   both, except the migrator's purge or prune DELETE and the job-retention `job_run_id` SET NULL.
6. `08_health_issues`: a scan's issues (`approval_required` always true); app_rw changes only
   `status` and the Inbox link.
7. `09_optimization_versions`: a proposed fix (six states, v2-5 CR3 digests) and its forward-only
   guard: `approved` needs an approved after-version, and the versions freeze after `proposed`.
8. `10_purge_order`: `purge_tenant_order()` with the five tables ahead of what they reference.
9. `11_account_purge`: `purge_marketplace_account()` (0011b's body) also deletes, and counts, the
   account's fixes, scan results, issues, scans and snapshots.
10. `12_vocab_checks`: the CHECKs widened for the 3.0.0 members (`agent_runs` agent `health`,
    trigger `evaluate`, run reason `health_fix`; `listing_issues` and `validation_runs` source
    `health` and `monitor`; `job_runs` kind `health_scan` and `monitor_pass`, queue `scan`, seven
    V2 entity types), each NOT VALID then validated.
11. `13_queue_trigger`: `job_runs_set_queue()` puts both scan kinds on `scan`.

Downgrade (local and CI only, RULES.md "No prod downgrade") runs the down files in reverse; it
refuses (GRD01) while any listing-health row exists (10's down file) or any row holds a V2
vocabulary value (12's), so nothing is lost.

Revision ID: 0042_v2_listing_health
Revises: 0041_category_suggestion_flags
Create Date: 2026-12-05

"""

from collections.abc import Sequence
from pathlib import Path
from typing import Final

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0042_v2_listing_health"
down_revision: str | Sequence[str] | None = "0041_category_suggestion_flags"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SQL_DIR: Final = Path(__file__).resolve().parents[1] / "sql" / "0042"
STEPS: Final = (
    "01_evaluation_dimensions",
    "02_evaluation_checks",
    "03_platform_guards",
    "04_listing_snapshots",
    "05_health_scans",
    "06_health_check_results",
    "07_append_only_guard",
    "08_health_issues",
    "09_optimization_versions",
    "10_purge_order",
    "11_account_purge",
    "12_vocab_checks",
    "13_queue_trigger",
)


def _run_sql(name: str) -> None:
    # Every colon is escaped (as in 0004, 0011 to 0041), so `text()` never reads one as a bind.
    op.execute(sa.text((SQL_DIR / name).read_text(encoding="utf-8").replace(":", "\\:")))


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    for step in STEPS:
        _run_sql(f"{step}.up.sql")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    for step in reversed(STEPS):
        _run_sql(f"{step}.down.sql")
