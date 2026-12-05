"""v2_bulk_draft: a bulk draft batch of up to 20,000 items, and the waiting-generation index (v2-2)

CANON.md ledger row 0045 (claimed for v2-2 bulk draft; chained on `0042_v2_listing_health`, the
single `alembic heads` output when the step started). Expand only, as migrator.

1. One transaction with `lock_timeout = '5s'`: `ck_batches_item_count` becomes per kind. A
   `generate` batch (a bulk draft of an import or a selection, one item per product and
   marketplace) holds 1..20,000 items; every other kind keeps 1..200. The CHECK is dropped and
   added again under the same name `NOT VALID` (no rename, RULES.md "Database"), then validated
   after that transaction, in an autocommit block (the 0037 layout).
   The review backstop reads `item_count > 1` for `approve` only, so it is unchanged.
2. In an autocommit block: `ix_job_runs_waiting_generate` on `job_runs (tenant_id, queued_at, id)`
   where `kind = 'listing_generate' AND status = 'queued' AND queue_job_id IS NULL`, the waiting
   generations the per-tenant backlog promotes in `queued_at, id` order. CONCURRENTLY, preceded by
   `DROP INDEX CONCURRENTLY IF EXISTS`, so a rerun after an interrupted build replaces an INVALID
   index (the 0025 layout).

Downgrade (local and CI only, RULES.md "No prod downgrade") drops the index concurrently, then
refuses while a batch over 200 items exists, then restores the 1..200 CHECK the same way.

Revision ID: 0045_v2_bulk_draft
Revises: 0042_v2_listing_health
Create Date: 2026-12-05

"""

from collections.abc import Sequence
from typing import Final

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0045_v2_bulk_draft"
# The single `alembic heads` output on this branch when the step started.
down_revision: str | Sequence[str] | None = "0042_v2_listing_health"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CHECK: Final = "ck_batches_item_count"
PER_KIND: Final = (
    "item_count >= 1 AND (item_count <= 200 OR (kind = 'generate' AND item_count <= 20000))"
)
V1: Final = "item_count BETWEEN 1 AND 200"
INDEX: Final = "ix_job_runs_waiting_generate"
INDEX_ON: Final = (
    "public.job_runs (tenant_id, queued_at, id) "
    "WHERE kind = 'listing_generate' AND status = 'queued' AND queue_job_id IS NULL"
)
OVER_200: Final = """
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.batches WHERE item_count > 200) THEN
        RAISE EXCEPTION 'v2 bulk-draft batches over 200 exist';
    END IF;
END
$$;
"""


def _replace_check(definition: str) -> None:
    op.execute(f"ALTER TABLE public.batches DROP CONSTRAINT IF EXISTS {CHECK}")
    op.execute(f"ALTER TABLE public.batches ADD CONSTRAINT {CHECK} CHECK ({definition}) NOT VALID")


def _validate() -> None:
    # after the transaction (the 0037 layout): VALIDATE takes SHARE UPDATE EXCLUSIVE only
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        op.execute(f"ALTER TABLE public.batches VALIDATE CONSTRAINT {CHECK}")


def upgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    _replace_check(PER_KIND)
    _validate()
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{INDEX}")
        op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {INDEX} ON {INDEX_ON}")


def downgrade() -> None:
    op.execute("SET lock_timeout = '5s'")
    with op.get_context().autocommit_block():
        op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS public.{INDEX}")
    op.execute("SET lock_timeout = '5s'")
    op.execute(OVER_200)
    _replace_check(V1)
    _validate()
