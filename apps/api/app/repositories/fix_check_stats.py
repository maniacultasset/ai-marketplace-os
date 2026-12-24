"""MET-14 (tech-lead doc section 9): how many Listing Health fixes were approved without a passed
check round, over every tenant; the target is zero. Counts only, read from `fix_events` through
`platform_scope()` (the staff CLI `ops fix-checks`): no tenant, listing, fix or text.

A passed round is a `validation` event of the fix's own after-version with `passed` true, written
before the approval. `passed` is `FixValidation`'s verdict: no check failed, and the marketplace
check may be `not_validated` (the marketplace gave no dry-run answer). The read roles cannot read
the checks themselves, so that part is not counted apart.

`before_checks` are the fixes already approved when revision 0046 brought the checks (its
backfilled rows): they are in neither other count."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import text

__all__ = ["FixCheckStats", "fix_check_stats"]

_STATS: Final = text("""
    SELECT count(*) FILTER (WHERE NOT a.backfilled) AS approved,
           count(*) FILTER (WHERE NOT a.backfilled AND NOT a.checked) AS unchecked,
           count(*) FILTER (WHERE a.backfilled) AS before_checks
      FROM (SELECT s.reason_code IS NOT DISTINCT FROM 'backfilled_0046' AS backfilled,
                   EXISTS (SELECT 1
                             FROM public.fix_events v
                             JOIN public.optimization_versions o
                               ON o.tenant_id = v.tenant_id AND o.id = v.fix_id
                            WHERE v.tenant_id = s.tenant_id AND v.fix_id = s.fix_id
                              AND v.kind = 'validation' AND v.passed AND v.seq < s.seq
                              AND v.version_id = o.after_version_id) AS checked
              FROM public.fix_events s
             WHERE s.kind = 'state' AND s.to_state = 'approved' AND s.created_at >= :since) a
    """)


@dataclass(frozen=True, slots=True)
class FixCheckStats:
    approved: int
    unchecked: int
    before_checks: int


async def fix_check_stats(session: Any, since: datetime) -> FixCheckStats:
    """The counts since `since` (module docstring); `session` is a `platform_scope()` one."""
    row = (await session.execute(_STATS, {"since": since})).one()
    return FixCheckStats(int(row.approved), int(row.unchecked), int(row.before_checks))
