"""v2_fix_not_applied: a rejected Listing Health fix puts the listing back as it was

CANON.md ledger row 0052 (chained on `0050_v2_competitor_snapshots`, the single `alembic heads`
output; 0051 stays reserved for the fee tables). Runs as migrator, expand only, no new column,
table or grant; every phase starts with `SET lock_timeout = '5s'`.

A "Fix with Kuinn" on a `blocked` or `failed` listing moves it to `generating` at request. When
the fix is rejected, the terminal hook used to move it on to `failed/generation_failed`. This
revision adds the event `fix_not_applied` and four worker edges, so the hook can put the listing
back to the status and reason the fix's `request` row recorded:

* `generating -> blocked` and `generating -> failed` (the hook, any reason of the target);
* `failed -> blocked` and `failed -> failed`, only from `generation_failed` (the staff repair
  `listings restore-fix-state` for listings the old hook already failed). `failed -> failed`
  needs `ck_listing_status_transitions_moves` to allow it, for this event only.

No edge touches the approval: none needs one and none voids one.

**Phase A1** (autocommit, one idempotent `ALTER TABLE` per table): `ck_listings_last_event`,
`ck_listing_status_transitions_event` and `ck_listing_status_transitions_moves` as `DROP
CONSTRAINT IF EXISTS` plus `ADD CONSTRAINT ... NOT VALID` in one statement. ACCESS EXCLUSIVE for
milliseconds, nothing scanned.

**Phase A2** (autocommit): `VALIDATE CONSTRAINT` for each, under SHARE UPDATE EXCLUSIVE.

**Phase B** (one transaction): the four edges, `ON CONFLICT DO NOTHING`, so a rerun is a no-op.

Downgrade (local and CI only, RULES.md "No prod downgrade") refuses first (GRD01) while a
listing's last event is `fix_not_applied`, deletes the four edges, then restores the 0022 lists
and the 0004 moves CHECK in the same two phases.

Revision ID: 0052_v2_fix_not_applied
Revises: 0050_v2_competitor_snapshots
Create Date: 2026-12-18

"""

from collections.abc import Sequence
from typing import Final

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0052_v2_fix_not_applied"
down_revision: str | Sequence[str] | None = "0050_v2_competitor_snapshots"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LOCK_TIMEOUT: Final = "SET lock_timeout = '5s'"
EVENT: Final = "fix_not_applied"

# the 0022 list (0022/01_status.up.sql), the same for both tables
EVENTS_0022: Final = (
    "generate",
    "generation_clean",
    "generation_warnings",
    "corrections_exhausted",
    "human_task_opened",
    "generation_failed",
    "approve",
    "reject",
    "reject_regenerate",
    "regenerate",
    "edit",
    "revalidate",
    "task_answered",
    "publish",
    "submission_accepted",
    "submission_failed",
    "submission_attempts_exhausted",
    "marketplace_action_required",
    "marketplace_rejected",
    "sync_exhausted",
    "retry_publish",
    "auto_resubmit",
    "resume_publish",
    "create",
    "sync",
    "refresh_requested",
    "pause",
    "unpause",
    "archive",
    "unarchive",
    "auto_fix",
)
EVENTS: Final = (*EVENTS_0022, EVENT)

# = `ck_status_reason` (0002) for each status
BLOCKED_REASONS: Final = (
    "corrections_exhausted",
    "validation_errors",
    "rejected",
    "human_task_open",
    "marketplace_action_required",
    "publish_attempts_exhausted",
)
FAILED_REASONS: Final = (
    "generation_failed",
    "publish_failed",
    "publish_partial",
    "marketplace_rejected",
)
# the repair moves a failed/generation_failed listing to one of these
REPAIR_FAILED_REASONS: Final = ("publish_failed", "publish_partial", "marketplace_rejected")

# (from, to, allowed_reasons, requires_from_reason)
EDGES: Final[tuple[tuple[str, str, tuple[str, ...], tuple[str, ...] | None], ...]] = (
    ("generating", "blocked", BLOCKED_REASONS, None),
    ("generating", "failed", FAILED_REASONS, None),
    ("failed", "blocked", BLOCKED_REASONS, ("generation_failed",)),
    ("failed", "failed", REPAIR_FAILED_REASONS, ("generation_failed",)),
)

MOVES_0004: Final = (
    "to_status <> from_status OR (from_status = 'blocked' AND event = 'human_task_opened')"
)
MOVES: Final = MOVES_0004 + f" OR (from_status = 'failed' AND event = '{EVENT}')"

REFUSE: Final = """
DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM public.listings WHERE last_event = 'fix_not_applied') THEN
    RAISE EXCEPTION '0052 downgrade refused: a listing has last_event fix_not_applied'
      USING ERRCODE = 'GRD01';
  END IF;
END
$$;
"""


def _in_list(values: Sequence[str]) -> str:
    return "(" + ", ".join(f"'{v}'" for v in values) + ")"


def _array(values: Sequence[str] | None) -> str:
    if values is None:
        return "NULL"
    return "'{" + ",".join(values) + "}'"


def _checks(down: bool) -> tuple[tuple[str, str, str], ...]:
    """(table, constraint, expression) of the three CHECKs."""
    events = _in_list(EVENTS_0022 if down else EVENTS)
    return (
        ("listings", "ck_listings_last_event", f"last_event IN {events}"),
        ("listing_status_transitions", "ck_listing_status_transitions_event", f"event IN {events}"),
        (
            "listing_status_transitions",
            "ck_listing_status_transitions_moves",
            MOVES_0004 if down else MOVES,
        ),
    )


def _execute(statement: str) -> None:
    # Every colon is escaped (as in 0042 and 0049), so `text()` never reads one as a bind.
    op.execute(sa.text(statement.replace(":", "\\:")))


def _a1_statements(down: bool) -> list[str]:
    tables: dict[str, list[str]] = {}
    for table, name, expression in _checks(down):
        tables.setdefault(table, []).extend(
            [
                f"DROP CONSTRAINT IF EXISTS {name}",
                f"ADD CONSTRAINT {name} CHECK ({expression}) NOT VALID",
            ]
        )
    return [
        f"ALTER TABLE public.{table} " + ", ".join(actions) for table, actions in tables.items()
    ]


def _a2_statements() -> list[str]:
    return [
        f"ALTER TABLE public.{table} VALIDATE CONSTRAINT {name}"
        for table, name, _ in _checks(down=False)
    ]


def _edges_insert() -> str:
    rows = ",\n  ".join(
        f"('{src}', '{to}', '{EVENT}', 'worker', false, false, {_array(allowed)}, {_array(need)})"
        for src, to, allowed, need in EDGES
    )
    return (
        "INSERT INTO public.listing_status_transitions\n"
        "  (from_status, to_status, event, actor, requires_current_approval, voids_approval,\n"
        "   allowed_reasons, requires_from_reason)\n"
        f"VALUES\n  {rows}\n"
        "ON CONFLICT (from_status, to_status, event) DO NOTHING"
    )


EDGES_DELETE: Final = (
    "DELETE FROM public.listing_status_transitions WHERE event = 'fix_not_applied'"
)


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
    _execute(_edges_insert())  # B


def downgrade() -> None:
    op.execute(LOCK_TIMEOUT)
    _execute(REFUSE)
    _execute(EDGES_DELETE)  # committed when A1 opens its autocommit block
    _autocommit(_a1_statements(down=True))
    _autocommit(_a2_statements())
    op.execute(LOCK_TIMEOUT)
