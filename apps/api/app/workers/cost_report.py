"""M5-05: the AI cost report over a range of UTC days, every brand (the staff CLI `ops cost-report`).

`cost_report(session, start, end, today=)` reads `agent_runs` through the rollups of
`app.workers.rollup` (read-only, `rollup_session`); `report_lines` is its text, tab-separated. It
names brands by slug and SKUs by their text, so the output is private: a public report must not copy
those two tables.

What a number counts:
- a run counts on the day it started; a run with no tag is `untagged`, never left out, so each of
  the four cuts sums to the total;
- `creation` holds the listing generations, the model calls that help one (photo reads, category
  suggestions, ...) and the creation gate's scan; `fix` holds a fix's proposal, its re-score and its
  proof scan (`app.core.run_tags`). So a draft or a fix is not only its own model call;
- a draft is a succeeded generation, whole or of some sections; a fix is a fix job that ended,
  whatever the result (`rollup.work_done`);
- the scan table is `rollup.scan_cost`: the scans that ended in the range, by reason (one
  `monitor` line for the monitoring passes). A scan is counted there by its end and in the cuts by
  its runs' start.

Finished jobs are purged after 90 days, so for a range that starts earlier the unit costs and the
scan table are not answered (`scan_cost_kept`); the four cuts still are."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.run_tags import BULK, CREATION, FIX
from app.workers.rollup import (
    MONEY,
    UNTAGGED,
    ZERO,
    BrandCost,
    GroupCost,
    ScanCost,
    ScanCostRow,
    SkuCost,
    WorkDone,
    cost_by_brand,
    cost_by_feature,
    cost_by_marketplace,
    cost_by_sku,
    scan_cost,
    scan_cost_kept,
    work_done,
)

__all__ = ["TOP_SKUS", "CostReport", "cost_report", "report_lines"]

TOP_SKUS: Final = 50
NOT_ANSWERED: Final = "not answered: the range starts 90 or more days ago"


@dataclass(frozen=True)
class CostReport:
    """The four cuts, the scans by reason and the work done; the last two are None for a range that
    starts too long ago. `skus` holds at most `TOP_SKUS` rows."""

    start: date
    end: date
    features: list[GroupCost]
    marketplaces: list[GroupCost]
    brands: list[BrandCost]
    skus: list[SkuCost]
    scans: ScanCost | None
    work: WorkDone | None

    @property
    def total(self) -> Decimal:
        return sum((g.cost_usd for g in self.features), ZERO).quantize(MONEY)

    @property
    def runs(self) -> int:
        return sum(g.runs for g in self.features)

    def spend(self, *features: str) -> Decimal:
        return sum((g.cost_usd for g in self.features if g.key in features), ZERO).quantize(MONEY)


async def cost_report(session: AsyncSession, start: date, end: date, *, today: date) -> CostReport:
    """The report of the UTC days `start..end`, over every tenant."""
    kept = scan_cost_kept(start, today)
    return CostReport(
        start,
        end,
        features=await cost_by_feature(session, start, until=end),
        marketplaces=await cost_by_marketplace(session, start, until=end),
        brands=await cost_by_brand(session, start, until=end),
        skus=await cost_by_sku(session, start, TOP_SKUS, until=end),
        scans=await scan_cost(session, start, end, today=today) if kept else None,
        work=await work_done(session, start, until=end) if kept else None,
    )


def _unit(name: str, spend: Decimal, count: int, what: str) -> str:
    each = "-" if count == 0 else str((spend / count).quantize(MONEY))
    return f"{name}\t{each}\t{spend} over {count} {what}"


def _scan_line(row: ScanCostRow, name: str) -> str:
    each = "-" if row.per_scan_usd is None else str(row.per_scan_usd)
    engine = "-" if row.per_engine_scan_usd is None else str(row.per_engine_scan_usd)
    return f"{name}\t{row.spend_usd}\t{row.scans}\t{row.reused}\t{row.failed}\t{each}\t{engine}"


def _word(text: str) -> str:
    """A stored text on one line, one cell: a SKU is the seller's own and may hold anything."""
    return "".join(c if c.isprintable() else "?" for c in text)


def _cut(title: str, rows: list[tuple[str, Decimal, int]]) -> list[str]:
    return ["", f"{title}\tusd\truns", *(f"{_word(k)}\t{usd}\t{runs}" for k, usd, runs in rows)]


def report_lines(report: CostReport, *, today: date) -> list[str]:
    """The report as tab-separated lines."""
    untagged = next((g for g in report.features if g.key == UNTAGGED), None)
    lines = [
        f"days (UTC)\t{report.start} to {report.end}",
        f"total usd\t{report.total}",
        f"runs\t{report.runs}",
        f"untagged usd\t{ZERO if untagged is None else untagged.cost_usd}"
        f"\t{0 if untagged is None else untagged.runs} runs",
    ]
    if report.end >= today:
        lines.append("note\tthe last day is not over")
    lines += ["", "cost of one\tusd\tfrom"]
    if report.work is None:
        lines.append(NOT_ANSWERED)
    else:
        work = report.work
        drafts = f"drafts ({work.drafts} whole, {work.rewrites} of some sections)"
        lines += [
            _unit("draft", report.spend(CREATION, BULK), work.drafts + work.rewrites, drafts),
            _unit("fix", report.spend(FIX), work.fixes, "fix jobs"),
            "note\ta creation-gate scan counts as creation, a fix's own scans as fix",
        ]
    lines += ["", "scan reason\tusd\tscans\treused\tfailed\tper scan\tper scan not reused"]
    if report.scans is None:
        lines.append(NOT_ANSWERED)
    else:
        lines += [_scan_line(row, str(row.reason)) for row in report.scans.rows]
        lines.append(_scan_line(report.scans.total, "total"))
        if report.scans.gate is not None:
            lines.append(_scan_line(report.scans.gate, "creation gate (not in the total)"))
    lines += _cut("feature", [(g.key, g.cost_usd, g.runs) for g in report.features])
    lines += _cut("marketplace", [(g.key, g.cost_usd, g.runs) for g in report.marketplaces])
    lines += _cut("brand", [(b.slug, b.cost_usd, b.runs) for b in report.brands])
    skus = [(f"{s.slug} / {s.sku}", s.cost_usd, s.runs) for s in report.skus]
    rest = report.runs - sum(s.runs for s in report.skus)
    if len(report.skus) == TOP_SKUS and rest > 0:
        shown = sum((s.cost_usd for s in report.skus), ZERO)
        skus.append(("every other SKU", (report.total - shown).quantize(MONEY), rest))
    return lines + _cut("brand / sku", skus)
