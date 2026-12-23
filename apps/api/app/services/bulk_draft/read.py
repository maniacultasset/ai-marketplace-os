"""`GET /api/v1/batches/{batch_id}` (v2-2 T22; AC5, AC6; D4): a batch and its jobs by state.

`read_batch(principal, batch_id)` reads, in one tenant unit of work: the batch row (a missing or
foreign one is `NotFoundError`, one answer for both), its jobs counted by state (a waiting
generation as `waiting`, every key of `COUNT_STATES` present), and its bulk draft driver (the
newest `import_draft` job on the batch) with the counts of its `result_json`. Any batch kind
reads; `driver` is None for a batch without one.

Week 1 item 5 (DOC:302-305): `items` is the run's per-row state from `batch_items` (counts by
state, the outcome `rows.outcome` reads from them, the summed cost and the cost per drafted
row), None for a batch with no rows (made before per-row state: its job counts stand alone).
`items.outcome` is the run's status; the driver job tracks sending only. `items.drafted_blocked`
counts the drafted rows whose listing is blocked at the time of the read (a generation that ends
`blocked` still saved a draft, so its row is `drafted`). The read writes one
thing: when rows are `drafting` while nothing of the batch is live (no driver, no generation
queued, waiting or running), those rows' hooks did not settle them (a failed hook, an older
image), so it settles them from `job_runs` first (`ledger.reconcile`, one capped pass in its own
transaction; DATABASE.md Appendix C, "Rollback") and reads again. A failed repair is logged and the
read answers as it stands.
`failed_page` and `failed_csv` are the failed-rows report (`batches_failed_items`, and its CSV
download): each failed row with its SKU, reason, next step, tries and cost, in position order.
A missing or foreign batch is `NotFoundError` for both; a page cursor that names no row of the
batch is `InputError` (422).
"""

from __future__ import annotations

import csv
import io
import uuid
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final

from mkos_schemas.codes import ErrorCode

from app.core.errors import InputError, NotFoundError
from app.core.logging import get_logger
from app.core.rbac import Principal
from app.repositories.batch_items import BatchItemRepository, ItemCounts
from app.repositories.jobs import DRAFT_ENTITY
from app.repositories.uow import tenant_uow
from app.services.bulk_draft import rows

log = get_logger(__name__)
COUNT_STATES: Final[tuple[str, ...]] = (
    "waiting",
    "queued",
    "running",
    "succeeded",
    "partial",
    "failed",
    "cancelled",
    "dead_letter",
)
SKIP_REASONS: Final = rows.DRIVER_SKIP_REASONS
STOP_REASONS: Final = rows.STOP_REASONS
LIVE_DRIVER: Final = frozenset({"queued", "running"})
LIVE_JOB_COUNTS: Final = ("waiting", "queued", "running")
API_V1: Final = "/api/v1"
CSV_PAGE: Final = 1000
CSV_MAX_ROWS: Final = 20_000  # a generate batch holds at most 20,000 rows (0045, 0046)
CSV_HEADER: Final = (
    "position",
    "sku",
    "product_id",
    "marketplace",
    "error_code",
    "retryable",
    "reason",
    "next_step",
    "attempts",
    "cost_usd",
    "listing_id",
)
_FORMULA_START: Final = ("=", "+", "-", "@", "\t", "\r")


def _count(raw: object) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else 0


def driver_view(job: Any) -> dict[str, Any]:
    """The driver's state and counts; a key its result does not hold yet reads as 0 or empty."""
    result = job.result_json if isinstance(job.result_json, dict) else {}
    raw_skipped = result.get("skipped")
    skipped = (
        {k: _count(v) for k, v in raw_skipped.items() if k in SKIP_REASONS}
        if isinstance(raw_skipped, dict)
        else {}
    )
    reason = result.get("stopped_reason")
    return {
        "job_id": job.id,
        "status": job.status,
        "sent": _count(result.get("sent")),
        "skipped": skipped,
        "not_sent": _count(result.get("not_sent")),
        "stopped_reason": reason if reason in STOP_REASONS else None,
    }


def items_view(
    batch_id: uuid.UUID, counts: ItemCounts, *, driver_live: bool, drafted_blocked: int = 0
) -> dict[str, Any] | None:
    """The run's per-row summary, or None for a batch with no rows. `drafted_blocked`: the
    drafted rows whose listing is blocked now."""
    if counts.total == 0:
        return None
    drafted = counts.by_state.get("drafted", 0)
    per = (
        (counts.cost_usd / drafted).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        if drafted
        else None
    )
    base = f"{API_V1}/batches/{batch_id}"
    return {
        "counts": {state: counts.by_state.get(state, 0) for state in rows.ROW_STATES},
        "needs_attention": counts.by_state.get("failed", 0),
        "drafted_blocked": drafted_blocked,
        "outcome": rows.outcome(
            counts.by_state, driver_live=driver_live, retry_pending=counts.retry_pending
        ),
        "cost_usd": counts.cost_usd,
        "cost_usd_per_drafted": per,
        "failed_items_url": f"{base}/failed-items",
        "failed_items_csv_url": f"{base}/failed-items.csv",
        "retry_url": f"{base}/retry-failed",
    }


def stale_rows(item_counts: ItemCounts, job_counts: dict[str, int], driver_live: bool) -> bool:
    """Rows read `drafting` while nothing of the batch is live: no hook will settle them."""
    live_jobs = sum(job_counts.get(state, 0) for state in LIVE_JOB_COUNTS)
    return item_counts.by_state.get("drafting", 0) > 0 and not driver_live and live_jobs == 0


async def read_batch(principal: Principal, batch_id: uuid.UUID) -> dict[str, Any]:
    """The batch read (module docstring), with the stale-row repair."""
    body, stale = await _read_batch(principal, batch_id)
    if not stale:
        return body
    from app.services.bulk_draft.ledger import reconcile

    try:
        moved = await reconcile(principal.tenant_id, batch_id)
    except Exception as exc:  # the read still answers; the next read or run tries again
        log.warning(
            "bulk_draft.read_reconcile_failed",
            batch_id=str(batch_id),
            error_class=type(exc).__name__,
        )
        return body
    if not moved:
        return body
    body, _stale = await _read_batch(principal, batch_id)
    return body


async def _read_batch(principal: Principal, batch_id: uuid.UUID) -> tuple[dict[str, Any], bool]:
    async with tenant_uow(principal.tenant_id) as uow:
        batch = await uow.batches.get_by_id(batch_id)
        if batch is None:
            raise NotFoundError("batch_id")
        counts = await uow.job_runs.batch_state_counts(batch_id)
        job = await uow.job_runs.latest_for_entity(DRAFT_ENTITY, batch_id)
        driver = None if job is None else driver_view(job)
        rows_repo = BatchItemRepository(uow.session, principal.tenant_id)
        item_counts = await rows_repo.counts(batch_id)
        drafted = item_counts.by_state.get("drafted", 0)
        blocked = await rows_repo.drafted_blocked(batch_id) if drafted else 0
        driver_live = job is not None and job.status in LIVE_DRIVER
        items = items_view(batch_id, item_counts, driver_live=driver_live, drafted_blocked=blocked)
    stale = stale_rows(item_counts, counts, driver_live)
    return {
        "batch_id": batch.id,
        "kind": batch.kind,
        "item_count": batch.item_count,
        "import_id": batch.import_id,
        "counts_by_state": {state: counts.get(state, 0) for state in COUNT_STATES},
        "driver": driver,
        "items": items,
        "created_at": batch.created_at,
    }, stale


@dataclass(frozen=True, slots=True)
class FailedPage:
    rows: list[dict[str, Any]]
    has_more: bool
    last_created_at: Any = None
    last_id: uuid.UUID | None = None


def failed_view(item: Any, sku: str | None) -> dict[str, Any]:
    code = item.error_code or ErrorCode.INTERNAL_ERROR.value
    return {
        "item_id": item.id,
        "position": item.position,
        "product_id": item.product_id,
        "sku": sku,
        "marketplace": item.marketplace,
        "listing_id": item.listing_id,
        "error_code": code,
        "retryable": bool(item.retryable),
        "reason": item.message or rows.reason_for(code),
        "next_step": rows.next_step_for(code),
        "attempts": item.attempts,
        "cost_usd": item.cost_usd,
        "finished_at": item.finished_at,
    }


async def failed_page(
    principal: Principal, batch_id: uuid.UUID, *, after_id: uuid.UUID | None, limit: int
) -> FailedPage:
    """One page of the batch's failed rows, after the row the cursor names (module docstring)."""
    async with tenant_uow(principal.tenant_id) as uow:
        if await uow.batches.get_by_id(batch_id) is None:
            raise NotFoundError("batch_id")
        items = BatchItemRepository(uow.session, principal.tenant_id)
        after = -1
        if after_id is not None:
            found = await items.position_of(batch_id, after_id)
            if found is None:
                raise InputError(ErrorCode.VALIDATION_FAILED, "cursor")
            after = found
        found_rows = await items.failed_rows(batch_id, after=after, limit=limit + 1)
    page = found_rows[:limit]
    last = page[-1][0] if page else None
    return FailedPage(
        rows=[failed_view(item, sku) for item, sku in page],
        has_more=len(found_rows) > limit,
        last_created_at=None if last is None else last.created_at,
        last_id=None if last is None else last.id,
    )


def _cell(value: object) -> str:
    """A CSV cell a spreadsheet never runs as a formula (a leading `=`, `+`, `-`, `@`, tab or
    CR gets a `'`); a boolean is `true` or `false`, as in the JSON page."""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(_FORMULA_START) else text


async def failed_csv(principal: Principal, batch_id: uuid.UUID) -> bytes:
    """Every failed row of the batch as CSV (UTF-8, CRLF, `CSV_HEADER`), in position order."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(CSV_HEADER)
    async with tenant_uow(principal.tenant_id) as uow:
        if await uow.batches.get_by_id(batch_id) is None:
            raise NotFoundError("batch_id")
        items = BatchItemRepository(uow.session, principal.tenant_id)
        after, written = -1, 0
        while written < CSV_MAX_ROWS:
            part = await items.failed_rows(batch_id, after=after, limit=CSV_PAGE)
            for item, sku in part:
                view = failed_view(item, sku)
                writer.writerow([_cell(view[column]) for column in CSV_HEADER])
            written += len(part)
            if len(part) < CSV_PAGE:
                break
            after = part[-1][0].position
    return out.getvalue().encode("utf-8")
