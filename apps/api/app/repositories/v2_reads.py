"""PROD-READS: the counts the V2 release runbooks ask a person to read once in production, over
every tenant, through `platform_scope()` (the staff CLI `ops v2-reads`). Product types,
engine versions and counts only: no tenant, listing, fix or category id.

- the Amazon product types of `category_templates` (V2-RELEASE.md S11): one the category registry
  does not name is no longer sent to Amazon;
- the rows of `fee_tables` (S12): there is no write path for one yet;
- the approved fixes and their check rounds (MET-14, `fix_check_stats`);
- the `published` fixes that still wait for their proof scan (ENGINE-PIN.md): a number to look at
  before an engine pin, never a problem by itself;
- the stored keyword sets by engine version (H09): a stored set logs no line, so this is how
  a person sees that scans write them. Never a problem by itself."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from sqlalchemy import text

from app.repositories.fix_check_stats import FixCheckStats, fix_check_stats

__all__ = ["V2Reads", "lines", "problems", "v2_reads"]

_TYPES: Final = text(
    "SELECT DISTINCT product_type FROM public.category_templates"
    " WHERE marketplace = 'amazon' ORDER BY product_type"
)
_FEE_TABLES: Final = text("SELECT count(*) FROM public.fee_tables")
_PUBLISHED: Final = text(
    "SELECT count(*) FROM public.optimization_versions WHERE state = 'published'"
)
_KEYWORD_SETS: Final = text(
    "SELECT engine_version, count(*) FROM public.listing_keyword_sets"
    " GROUP BY engine_version ORDER BY engine_version"
)


@dataclass(frozen=True, slots=True)
class V2Reads:
    product_types: tuple[str, ...]
    fee_tables: int
    fixes: FixCheckStats
    published_fixes: int
    keyword_sets: tuple[tuple[str, int], ...]  # (engine version, sets), by engine version


async def v2_reads(session: Any, since: datetime) -> V2Reads:
    """The reads, the approvals counted since `since`; `session` is a `platform_scope()` one."""
    return V2Reads(
        product_types=tuple(str(t) for t in (await session.execute(_TYPES)).scalars()),
        fee_tables=int((await session.execute(_FEE_TABLES)).scalar_one()),
        fixes=await fix_check_stats(session, since),
        published_fixes=int((await session.execute(_PUBLISHED)).scalar_one()),
        keyword_sets=tuple((str(e), int(n)) for e, n in await session.execute(_KEYWORD_SETS)),
    )


def lines(found: V2Reads) -> list[str]:
    """`name<TAB>value`, one line per read."""
    sets = ", ".join(f"{engine} {count}" for engine, count in found.keyword_sets)
    return [
        f"amazon product types\t{', '.join(found.product_types) or 'none'}",
        f"fee tables\t{found.fee_tables}",
        f"approved\t{found.fixes.approved}",
        f"approved without a passed check round\t{found.fixes.unchecked}",
        f"approved before the checks existed\t{found.fixes.before_checks}",
        f"published fixes waiting for proof\t{found.published_fixes}",
        f"keyword sets by engine\t{sets or 'none'}",
    ]


def problems(found: V2Reads, known_types: Collection[str]) -> list[str]:
    """What is not as the runbooks expect; empty when all is well."""
    out = []
    unknown = [t for t in found.product_types if t not in known_types]
    if unknown:
        out.append(f"product types the category registry does not name: {', '.join(unknown)}")
    if found.fee_tables:
        out.append("a fee table exists, and no write path for one is known")
    if found.fixes.unchecked:
        out.append("a fix was approved without a passed check round")
    return out
