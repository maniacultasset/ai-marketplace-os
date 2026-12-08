"""The per-row bulk draft run (Week 1 item 5; DOC 2.9, M3-05; 0046 `batch_items`).

`run_rows(ctx, actor, batch_id, markets)` is the driver body of a job whose payload carries the
`rows` marker (every run accepted by this code, the retry sweep's and "retry failed only"'s). A
job without it runs the v2-2 path (`driver.drive`) unchanged.

1. **Rows, once.** A batch with no rows yet is expanded (`items.split`, stable order) and its
   rows written in one transaction (`add_many`, idempotent): the items `queued` at positions
   0..n-1, then the archived styles' items `skipped` (`archived`) after them, so every later run
   reads the same skipped counts. Once rows exist they are the run's list: a later run never
   expands again, so a product that left the import later cannot shift a position.
2. **Reconcile.** A `drafting` row whose job already ended (its hook failed, or an older image ran
   it) is settled from `job_runs` as the hook would (`hooks.settle_row`); a row whose job was
   pruned fails `INTERNAL_ERROR`. Set-based: one light read of the drafting rows, the live jobs
   among theirs in chunks of `LIVE_READ_CHUNK`, then only the stale rows locked and settled, at
   most `RECONCILE_CAP` per transaction (the driver loops; an HTTP path takes one pass).
3. **Resume.** The due rows (`queued`, no retry time or one that has come; a run the sweep started,
   `retries_only`, only rows whose retry time has come), in `position` order, so a run that
   stopped or a worker that died resumes from the first unfinished row. Each chunk
   of `CHUNK_ITEMS` asks `chunk_allowance` (as v2-2), then, in one transaction in the requester's
   unit of work: the generate lock; the chunk's listings locked (the hook's order: listing, then
   row); the chunk's rows locked and re-read `queued` (a row another run claimed or skipped is
   left alone); the batch's sent set as a second guard (a never-tried row whose listing this
   batch already sent is adopted, never sent again); each row classified under its listing lock
   (B4); the sends, grouped by try, through `request_generation(..., wait=True, batch_id)` under
   `bulk-draft:<batch>` for a first try and `bulk-draft:<batch>:<try>` for a retry (so the derived
   job key is new per try); each accepted row claimed `drafting` with its job, each refusal or
   skip `skipped` with its bucket; the backlog promoted; the progress written, fenced on the
   attempt.
4. **Stop.** The budget or the AI pause stops the run like v2-2; the rows left are `not_sent`,
   stay `queued` and lose any retry time (`park`), so the sweep does not restart a stopped run.
5. The result is read from the rows, so every run of the batch (a worker's retry of this job, the
   sweep's, "retry failed only"'s) reports the batch's totals: `skipped` by reason (the driver's
   closed keys), `not_sent` the queued rows with no retry time, `stopped_reason` this run's stop,
   else the one the sweep carried while those rows are unsent. The job ends `partial` when a row
   is unsent or any row of the batch is `failed`, else `succeeded`; it tracks sending only, and
   the batch's `items.outcome` (`rows.outcome`) is the run's status.

A row is never drafted twice: only a `queued` row is sent, the claim is a fenced UPDATE in the
job's own transaction, `drafted` is never left, and a listing that already holds a draft
classifies as `skip:not_draftable` (only a `failed` listing regenerates).
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import Marketplace

from app.core.logging import get_logger
from app.core.rbac import Action, Principal, allows
from app.db.models.catalog_assets import BatchItem
from app.repositories.batch_items import BatchItemRepository
from app.repositories.listings import ListingFacts
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.bulk_draft import budget as draft_budget
from app.services.bulk_draft import rows
from app.services.bulk_draft.hooks import settle_row
from app.services.bulk_draft.items import DraftItem, chunks, classify, split
from app.services.generation import GenerateItem, ItemAccepted, ItemRefused
from app.services.imports.runner import StaleAttempt
from app.workers.registry import JobContext, Outcome

log = get_logger(__name__)
MAX_ROWS: Final = 20_000  # 0045/0046: a generate batch holds positions 0..19,999
PRUNED_MESSAGE: Final = "Drafting failed."
RECONCILE_CAP: Final = 500
"""Stale `drafting` rows settled per transaction (each is a few small statements)."""
LIVE_READ_CHUNK: Final = 1000
"""Job ids per `live_among` read."""


def key_for(batch_id: uuid.UUID, attempts: int) -> str:
    """The synthetic HTTP key of a row's next try: v2-2's for the first, one per retry after."""
    from app.services.bulk_draft.driver import KEY_PREFIX

    base = f"{KEY_PREFIX}{batch_id}"
    return base if attempts == 0 else f"{base}:{attempts + 1}"


async def _expand(
    ctx: JobContext, payload: dict[str, Any], markets: Sequence[str]
) -> tuple[list[DraftItem], list[DraftItem]]:
    """The run's items and the archived styles' items (`items.split` over the run's products)."""
    from app.services.bulk_draft.driver import _facts

    return split(await _facts(ctx, payload), markets)


async def _write_rows(ctx: JobContext, batch_id: uuid.UUID, markets: Sequence[str]) -> None:
    """Step 1: the batch's rows, written on its first run only."""
    from app.services.bulk_draft.driver import WRONG_JOB, _failure

    async with tenant_uow(ctx.tenant_id) as uow:
        if await BatchItemRepository(uow.session, ctx.tenant_id).has_items(batch_id):
            return
    items, archived = await _expand(ctx, ctx.payload, markets)
    if len(items) + len(archived) > MAX_ROWS:
        raise _failure(ErrorCode.IMPORT_FAILED, WRONG_JOB, ctx)
    async with tenant_uow(ctx.tenant_id) as uow:
        repo = BatchItemRepository(uow.session, ctx.tenant_id)
        await repo.add_many(
            batch_id, [(pos, i.product_id, i.marketplace) for pos, i in enumerate(items)]
        )
        await repo.add_many(
            batch_id,
            [(len(items) + n, i.product_id, i.marketplace) for n, i in enumerate(archived)],
            skip_reason="archived",
            now=datetime.now(UTC),
        )


async def reconcile_in(
    uow: TenantUnitOfWork, tenant_id: uuid.UUID, batch_id: uuid.UUID, *, limit: int = RECONCILE_CAP
) -> tuple[int, int]:
    """Step 2 in an open unit of work: at most `limit` stale `drafting` rows settled; returns
    (rows moved, stale rows found). A live job's row is left to its own hook, unlocked."""
    items = BatchItemRepository(uow.session, tenant_id)
    pairs = await items.drafting_jobs(batch_id)
    if not pairs:
        return 0, 0
    job_ids = [job_id for _, job_id in pairs]
    live: set[uuid.UUID] = set()
    for start in range(0, len(job_ids), LIVE_READ_CHUNK):
        live |= await uow.job_runs.live_among(job_ids[start : start + LIVE_READ_CHUNK])
    stale = [job_id for job_id in job_ids if job_id not in live]
    moved = 0
    now = datetime.now(UTC)
    for job_id in stale[:limit]:
        job = await uow.job_runs.get_by_id(job_id)
        if job is not None and job.status not in rows.TERMINAL_JOB_STATES:
            continue  # went live again cannot happen; read defensively
        locked = await items.for_job(job_id, batch_id)
        if locked is None:
            continue  # its hook settled it meanwhile
        if job is None:  # pruned: nothing tells how it ended
            moved += await items.finish(
                locked.id,
                job_id,
                state="failed",
                now=now,
                cost_usd=Decimal(0),
                error_code=ErrorCode.INTERNAL_ERROR.value,
                retryable=False,
                message=PRUNED_MESSAGE,
            )
            continue
        if await settle_row(uow.session, job, locked, now) is not None:
            moved += 1
    return moved, len(stale)


async def reconcile(
    tenant_id: uuid.UUID, batch_id: uuid.UUID, *, limit: int = RECONCILE_CAP
) -> int:
    """Step 2, one pass in its own transaction; how many rows moved."""
    async with tenant_uow(tenant_id) as uow:
        moved, stale = await reconcile_in(uow, tenant_id, batch_id, limit=limit)
    if moved:
        log.info("bulk_draft.rows_reconciled", batch_id=str(batch_id), rows=moved, stale=stale)
    return moved


async def reconcile_all(tenant_id: uuid.UUID, batch_id: uuid.UUID) -> int:
    """Step 2 for the driver: passes of `RECONCILE_CAP` rows, each its own transaction, until
    no stale row is left past the cap or a pass moves nothing (bounded by `MAX_ROWS`)."""
    total = 0
    for _ in range(MAX_ROWS // RECONCILE_CAP + 1):
        async with tenant_uow(tenant_id) as uow:
            moved, stale = await reconcile_in(uow, tenant_id, batch_id)
        total += moved
        if stale <= RECONCILE_CAP or moved == 0:
            break
    if total:
        log.info("bulk_draft.rows_reconciled", batch_id=str(batch_id), rows=total)
    return total


async def _adopt(
    uow: TenantUnitOfWork,
    items: BatchItemRepository,
    batch_id: uuid.UUID,
    row: BatchItem,
    listing_id: uuid.UUID,
) -> bool:
    """The second guard: a never-tried row whose listing this batch already sent (an older
    image's run) takes that generation (this batch's newest for the listing, never another
    origin's) as its try instead of a new one; settled at once when it already ended."""
    job_id = await items.batch_job_for(batch_id, listing_id)
    if job_id is None or not await items.claim(row.id, job_id, listing_id):
        return False
    job = await uow.job_runs.get_by_id(job_id)
    if job is not None:
        claimed = SimpleNamespace(id=row.id, attempts=row.attempts + 1)
        await settle_row(uow.session, job, claimed, datetime.now(UTC))
    return True


def _driver_skips(by_reason: dict[str, int]) -> dict[str, int]:
    """The driver result's `skipped`: the closed keys only (a row's `cancelled` or `superseded`
    end is on the row, never in the driver's counts)."""
    return {k: v for k, v in by_reason.items() if k in rows.DRIVER_SKIP_REASONS and v > 0}


def _skip_bucket(
    row: BatchItem, found: ListingFacts | None, actor: Principal
) -> tuple[str | None, GenerateItem | None]:
    action = (
        classify(None, False, False)
        if found is None
        else classify(found.status, found.paused, found.archived)
    )
    if action == "regenerate" and not allows(actor.role, Action.LISTING_REGENERATE):
        return "no_permission", None
    if action.startswith("skip:"):
        return action.removeprefix("skip:"), None
    return None, GenerateItem(
        product_id=row.product_id,
        marketplace=Marketplace(row.marketplace),
        force_regenerate=action == "regenerate",
    )


async def _chunk(
    ctx: JobContext,
    actor: Principal,
    batch_id: uuid.UUID,
    part: Sequence[BatchItem],
    allowance: int,
    tally: Any,
    progress: int,
    stop: str | None,
) -> bool:
    """Step 3 for one chunk (module docstring); True when the allowance cut it short."""
    from app.services.bulk_draft import driver

    cut = False
    async with tenant_uow(ctx.tenant_id, user_id=actor.user_id) as uow:
        items = BatchItemRepository(uow.session, ctx.tenant_id)
        now = datetime.now(UTC)
        await uow.job_runs.lock_generate_enqueue()
        listings = await uow.listings.lock_pairs([(r.product_id, r.marketplace) for r in part])
        locked = await items.lock_queued([r.id for r in part])
        sent = await uow.job_runs.sent_in_batch(batch_id)
        sends: list[tuple[BatchItem, GenerateItem]] = []
        for row in sorted(locked.values(), key=lambda r: r.position):
            found = listings.get((row.product_id, row.marketplace))
            if (
                found is not None
                and row.attempts == 0
                and found.listing_id in sent
                and await _adopt(uow, items, batch_id, row, found.listing_id)
            ):
                continue
            bucket, send = _skip_bucket(row, found, actor)
            if send is None:
                listing_id = None if found is None else found.listing_id
                if bucket is not None and await items.skip(row.id, bucket, now, listing_id):
                    tally.skipped[bucket] += 1
                continue
            sends.append((row, send))
        if len(sends) > allowance:
            unsent = sends[allowance:]
            tally.not_sent += len(unsent)
            tally.stopped_reason = stop or "budget"
            await items.park(batch_id, [row.id for row, _ in unsent])
            sends, cut = sends[:allowance], True
        before = tally.sent_now
        groups: dict[str, list[tuple[BatchItem, GenerateItem]]] = {}
        for row, send in sends:
            groups.setdefault(key_for(batch_id, row.attempts), []).append((row, send))
        for key, group in groups.items():
            # through the driver module, so one patch point covers both paths (tests' faults)
            results = await driver.request_generation(
                uow, actor, key, [g for _, g in group], wait=True, batch_id=batch_id
            )
            for (row, _send), result in zip(group, results, strict=True):
                if isinstance(result, ItemAccepted):
                    if await items.claim(row.id, result.job_id, result.listing_id):
                        tally.sent_now += 1
                elif isinstance(result, ItemRefused):
                    bucket = driver.refusal_bucket(result.error)
                    if await items.skip(row.id, bucket, now):
                        tally.skipped[bucket] += 1
        if sends:
            await driver.promote(uow.job_runs)
        total = len(sent) + tally.sent_now - before
        if not await uow.job_runs.set_result(
            ctx.job_run_id, ctx.attempt, tally.result(batch_id, progress, total)
        ):
            raise StaleAttempt("a newer attempt owns the job")
    return cut


async def park_batch(tenant_id: uuid.UUID, batch_id: uuid.UUID) -> int:
    """Every due retry of the batch parked (a run that cannot start: no requester, switch off)."""
    async with tenant_uow(tenant_id) as uow:
        return await BatchItemRepository(uow.session, tenant_id).park(batch_id)


async def run_rows(
    ctx: JobContext, actor: Principal, batch_id: uuid.UUID, markets: Sequence[str]
) -> Outcome:
    """The per-row driver body (module docstring)."""
    from app.services.bulk_draft.driver import Tally, _wrap

    retries_only = ctx.payload.get(rows.RETRIES_ONLY) is True
    try:
        await _write_rows(ctx, batch_id, markets)
        await reconcile_all(ctx.tenant_id, batch_id)
        async with tenant_uow(ctx.tenant_id) as uow:
            repo = BatchItemRepository(uow.session, ctx.tenant_id)
            due = await repo.due(batch_id, datetime.now(UTC), retries_only=retries_only)
            skipped = await repo.skip_counts(batch_id)
    except Exception as exc:
        wrapped = _wrap(exc)
        if wrapped is exc:
            raise
        raise wrapped from exc
    tally = Tally()
    tally.skipped.update(_driver_skips(skipped))  # the batch's so far; each chunk adds its own
    parts = list(chunks(due))
    for index, part in enumerate(parts):
        allowance, stop = await draft_budget.chunk_allowance(ctx.tenant_id, datetime.now(UTC))
        if stop is not None:
            allowance = 0
        progress = (index + 1) * 100 // len(parts)
        try:
            cut = await _chunk(ctx, actor, batch_id, part, max(0, allowance), tally, progress, stop)
        except StaleAttempt:
            raise
        except Exception as exc:
            wrapped = _wrap(exc)
            if wrapped is exc:
                raise
            raise wrapped from exc
        if cut:
            rest = [row.id for later in parts[index + 1 :] for row in later]
            tally.not_sent += len(rest)
            async with tenant_uow(ctx.tenant_id) as uow:
                await BatchItemRepository(uow.session, ctx.tenant_id).park(batch_id, rest)
            break
    async with tenant_uow(ctx.tenant_id) as uow:
        sent = len(await uow.job_runs.sent_in_batch(batch_id))
        repo = BatchItemRepository(uow.session, ctx.tenant_id)
        counts = await repo.counts(batch_id)
        skipped = await repo.skip_counts(batch_id)
    # step 5: the batch's totals from its rows, whichever run this is
    tally.skipped = Counter(_driver_skips(skipped))
    tally.not_sent = counts.unsent
    if tally.not_sent == 0:
        tally.stopped_reason = None
    elif tally.stopped_reason is None:
        carried = ctx.payload.get(rows.CARRIED_STOP)
        tally.stopped_reason = carried if carried in rows.STOP_REASONS else None
    total = max(counts.total, 1)
    done = 100 if tally.not_sent == 0 else min(100, (total - tally.not_sent) * 100 // total)
    result = tally.result(batch_id, done, sent)
    failed = counts.by_state.get("failed", 0)
    log.info(
        "bulk_draft.finished",
        batch_id=str(batch_id),
        sent=sent,
        not_sent=tally.not_sent,
        skipped=sum(tally.skipped.values()),
        failed=failed,
        stopped_reason=tally.stopped_reason,
    )
    return Outcome("succeeded" if tally.not_sent == 0 and failed == 0 else "partial", result)
