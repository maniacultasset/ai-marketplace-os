"""The bulk draft driver: the `bulk_import` body for an `import_draft` job (v2-2 T18, T20; AC3,
AC4; B1-B4, B7, B14).

`run_draft(ctx)`:

1. The job row, in a tenant unit of work. It must be an `import_draft` job whose `entity_id` is
   the payload's `batch_id`; anything else fails (`IMPORT_FAILED`, fixed text). The switch is
   read with the job row's tenant: a brand that left the pilot fails `NOT_IMPLEMENTED` before
   anything is sent.
2. The actor (B7): the requester's live membership (`MembershipRepository.probe`). None, or a
   role without `listing:generate`, fails `PERMISSION_DENIED` with nothing sent.
3. The items, expanded once (the import's imported products, or the selection) to styles and
   marketplaces, in a stable order (B3).
4. Each chunk of `CHUNK_ITEMS`:
   1. `chunk_allowance` (B5). A chunk an earlier attempt sent whole asks no allowance (a
      retried attempt, B3). A refusal, or no room, stops the run only once the chunk's items
      are sorted (step 2) and one of them would be sent: those, and every later item no
      attempt has sent (re-read from the batch's sent set), are `not_sent`, and
      `stopped_reason` says why. Items an earlier attempt skipped keep their bucket.
   2. One transaction in the requester's unit of work (`user_id=created_by`, B7), so each send
      moves its listing as that user: the generate lock; the sent set (`listing_id`s of this
      batch's generations, B3); the chunk's listings locked `FOR UPDATE` in id order and each
      item classified under its lock (B4: only a listing `failed` now is regenerated, and only
      for a role that may regenerate); at most the allowance sent through
      `request_generation(..., wait=True, batch_id)` under the synthetic key
      `bulk-draft:<batch_id>` (B2); each refusal counted in its bucket; the backlog promoted;
      the progress written, fenced on the attempt (a lost fence raises `StaleAttempt`, so the
      chunk rolls back, B14).
   3. A lost connection, an `OSError` or a `TimeoutError` in a chunk is `RetryableJobError`
      (the attempt retries and resumes through the sent set); any other error is a bug and
      fails the job (B14).
5. `succeeded` when nothing is left unsent, else `partial`; `sent` is re-read from the batch,
   so a retried attempt reports the true total, and `not_sent` is capped at the items the batch
   has not sent.

Week 1 item 5: a job whose payload carries the `rows` marker (every run accepted since) runs the
per-row body instead (`ledger.run_rows`: `batch_items` state, resume from the first unfinished
row, retries, `partial` on a failed row); the steps above stay as they were for a job without it
(an older run). A per-row run that cannot start (switch off, no requester) parks its batch's due
retries first.

`result_json` holds counts only (`batch_id`, `progress_pct`, `sent`, `skipped`, `not_sent`,
`stopped_reason`), never an `import_id` (B8). Logs carry counts and ids only.
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind, Marketplace

from app.core.config import get_settings
from app.core.errors import ConflictError, DomainError, InputError, NotFoundError
from app.core.flags import v2_feature_on
from app.core.logging import get_logger
from app.core.rbac import Action, Principal, allows
from app.repositories.identity import MembershipRepository
from app.repositories.jobs import DRAFT_ENTITY
from app.repositories.listings import ListingFacts
from app.repositories.products import ProductFacts
from app.repositories.transactions import unit_of_work
from app.repositories.uow import TenantUnitOfWork, tenant_uow
from app.services.bulk_draft import budget as draft_budget
from app.services.bulk_draft.items import DraftItem, chunks, classify, expand
from app.services.bulk_draft.rows import ROWS_MARKER, ROWS_VERSION
from app.services.generation import GenerateItem, ItemAccepted, ItemRefused
from app.services.generation import request_generation as request_generation  # ledger's too
from app.services.generation_backlog import promote as promote  # ledger's too
from app.services.imports.runner import StaleAttempt
from app.workers.errors import JobFailed, RetryableJobError, is_transient_db_error, system_report
from app.workers.policy import POLICIES
from app.workers.registry import JobContext, Outcome

log = get_logger(__name__)
KEY_PREFIX: Final = "bulk-draft:"
WRONG_JOB: Final = "the bulk draft job does not name its batch"
SWITCHED_OFF: Final = "bulk drafting is switched off for this brand"
NO_ACTOR: Final = "the requester may no longer draft listings for this brand"


def _failure(code: ErrorCode, message: str, ctx: JobContext) -> JobFailed:
    return JobFailed(
        system_report(
            code,
            message,
            attempt=ctx.attempt,
            max_attempts=POLICIES[JobKind.BULK_IMPORT].max_attempts,
            request_id=ctx.request_id,
        )
    )


def _uuid(raw: object) -> uuid.UUID | None:
    if not isinstance(raw, str):
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


def refusal_bucket(error: DomainError) -> str:
    """The `skipped` bucket of a `request_generation` refusal (T20 step 2.2.7)."""
    code = getattr(error, "code", None)
    if code is ErrorCode.LISTING_BUSY:
        return "busy"
    if isinstance(error, InputError) and error.field == "category":
        return "no_category"  # no category, no template, or the category switched off
    if isinstance(error, ConflictError | NotFoundError | InputError):
        return "not_draftable"
    log.warning("bulk_draft.unmapped_refusal", error_class=type(error).__name__)
    return "not_draftable"


async def actor_for(
    tenant_id: uuid.UUID, user_id: uuid.UUID | None, job_id: uuid.UUID
) -> Principal | None:
    """B7: the requester as a `Principal`, from a live membership with `listing:generate`."""
    if user_id is None:
        return None
    async with unit_of_work(tenant_id, user_id=user_id) as session:
        row = await MembershipRepository(session).probe(tenant_id, user_id)
    if row is None or not allows(row.role, Action.LISTING_GENERATE):
        return None
    return Principal(
        user_id=row.user_id,
        tenant_id=row.tenant_id,
        role=row.role,  # type: ignore[arg-type]
        email=row.email,
        jti=f"job:{job_id}",
    )


@dataclass
class Tally:
    """The run's counts (this attempt's buckets; `sent` is re-read at the end)."""

    sent_now: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    not_sent: int = 0
    stopped_reason: str | None = None

    def result(self, batch_id: uuid.UUID, progress: int, sent: int) -> dict[str, Any]:
        return {
            "batch_id": str(batch_id),
            "progress_pct": progress,
            "sent": sent,
            "skipped": dict(sorted(self.skipped.items())),
            "not_sent": self.not_sent,
            "stopped_reason": self.stopped_reason,
        }


def _wrap(exc: Exception) -> Exception:
    """B14: a transient failure becomes a retry; anything else stays as it is."""
    if isinstance(exc, OSError | TimeoutError) or is_transient_db_error(exc):
        return RetryableJobError(ErrorCode.INTERNAL_ERROR)
    return exc


async def _items(
    ctx: JobContext, payload: dict[str, Any], markets: Sequence[str]
) -> tuple[list[DraftItem], Counter[str]]:
    """The run's items, expanded once (a read in a plain tenant unit of work)."""
    return expand(await _facts(ctx, payload), markets)


async def _facts(ctx: JobContext, payload: dict[str, Any]) -> list[ProductFacts]:
    """The run's products: the import's, or the selection (a plain tenant unit of work)."""
    import_id = _uuid(payload.get("import_id"))
    raw_ids = payload.get("product_ids")
    async with tenant_uow(ctx.tenant_id) as uow:
        facts: list[ProductFacts]
        if import_id is not None:
            facts = await uow.products.draft_facts_for_import(import_id)
        elif isinstance(raw_ids, list):
            ids = [i for i in (_uuid(r) for r in raw_ids) if i is not None]
            facts = await uow.products.draft_facts_for_ids(ids)
        else:
            raise _failure(ErrorCode.IMPORT_FAILED, WRONG_JOB, ctx)
    return facts


def _pick(
    chunk: Sequence[DraftItem],
    rows: dict[tuple[uuid.UUID, str], ListingFacts],
    sent: set[uuid.UUID],
    actor: Principal,
    tally: Tally,
) -> list[GenerateItem]:
    """Classify each item under its listing lock (B4): an item already sent is skipped silently."""
    out: list[GenerateItem] = []
    for item in chunk:
        found = rows.get((item.product_id, item.marketplace))
        if found is not None and found.listing_id in sent:
            continue
        action = (
            classify(None, False, False)
            if found is None
            else classify(found.status, found.paused, found.archived)
        )
        if action == "regenerate" and not allows(actor.role, Action.LISTING_REGENERATE):
            tally.skipped["no_permission"] += 1
            continue
        if action.startswith("skip:"):
            tally.skipped[action.removeprefix("skip:")] += 1
            continue
        out.append(
            GenerateItem(
                product_id=item.product_id,
                marketplace=Marketplace(item.marketplace),
                force_regenerate=action == "regenerate",
            )
        )
    return out


async def _chunk(
    ctx: JobContext,
    actor: Principal,
    batch_id: uuid.UUID,
    chunk: Sequence[DraftItem],
    allowance: int,
    tally: Tally,
    progress: int,
    stop: str | None = None,
) -> bool:
    """One chunk in one transaction; True when the allowance cut it short. The items are sorted
    under their locks first, so a stop (`stop`, or no room) counts as `not_sent` only the items
    this chunk would send; a skipped item keeps its bucket."""
    cut = False
    async with tenant_uow(ctx.tenant_id, user_id=actor.user_id) as uow:
        await uow.job_runs.lock_generate_enqueue()
        sent = await uow.job_runs.sent_in_batch(batch_id)
        rows = await uow.listings.lock_pairs([(i.product_id, i.marketplace) for i in chunk])
        send = _pick(chunk, rows, sent, actor, tally)
        if len(send) > allowance:
            tally.not_sent += len(send) - allowance
            tally.stopped_reason = stop or "budget"
            send, cut = send[:allowance], True
        before = tally.sent_now
        if send:  # `request_generation` refuses an empty list (T20 2.2.6)
            await _send(uow, actor, batch_id, send, tally)
            await promote(uow.job_runs)
        total = len(sent) + tally.sent_now - before
        if not await uow.job_runs.set_result(
            ctx.job_run_id, ctx.attempt, tally.result(batch_id, progress, total)
        ):
            raise StaleAttempt("a newer attempt owns the job")
    return cut


async def _send(
    uow: TenantUnitOfWork,
    actor: Principal,
    batch_id: uuid.UUID,
    send: list[GenerateItem],
    tally: Tally,
) -> None:
    results = await request_generation(
        uow, actor, f"{KEY_PREFIX}{batch_id}", send, wait=True, batch_id=batch_id
    )
    for result in results:
        if isinstance(result, ItemAccepted):
            tally.sent_now += 1
        elif isinstance(result, ItemRefused):
            tally.skipped[refusal_bucket(result.error)] += 1


async def _sent_pairs(
    ctx: JobContext, batch_id: uuid.UUID, items: Sequence[DraftItem]
) -> set[tuple[uuid.UUID, str]]:
    """The `(product_id, marketplace)` pairs of `items` an attempt of this batch already sent
    (their listing is in the batch's sent set, B3), read in a short tenant unit of work."""
    if not items:
        return set()
    try:
        async with tenant_uow(ctx.tenant_id) as uow:
            sent = await uow.job_runs.sent_in_batch(batch_id)
            if not sent:
                return set()
            found: set[tuple[uuid.UUID, str]] = set()
            for part in chunks(items):
                rows = await uow.listings.statuses_for_pairs(
                    [(i.product_id, i.marketplace) for i in part]
                )
                found.update(pair for pair, facts in rows.items() if facts.listing_id in sent)
    except Exception as exc:
        wrapped = _wrap(exc)
        if wrapped is exc:
            raise
        raise wrapped from exc
    return found


async def _unsent(
    ctx: JobContext, batch_id: uuid.UUID, parts: Sequence[Sequence[DraftItem]]
) -> int:
    """How many items of `parts` no attempt of this batch has sent (a stop's `not_sent`)."""
    rest = [item for part in parts for item in part]
    done = await _sent_pairs(ctx, batch_id, rest)
    return sum(1 for item in rest if (item.product_id, item.marketplace) not in done)


async def drive(
    ctx: JobContext, actor: Principal, batch_id: uuid.UUID, items: Sequence[DraftItem]
) -> Tally:
    """T20: the chunk loop (module docstring, step 4). A retried attempt reads the batch's sent
    set first: a chunk an earlier attempt sent whole needs no allowance (it only writes progress),
    and a stop counts as `not_sent` only the items this attempt would send and the later items
    no attempt has sent."""
    tally = Tally()
    parts = list(chunks(items))
    done = await _sent_pairs(ctx, batch_id, items)
    for index, chunk in enumerate(parts):
        whole = all((i.product_id, i.marketplace) in done for i in chunk)
        allowance, stop = 0, None
        if not whole:
            allowance, stop = await draft_budget.chunk_allowance(ctx.tenant_id, datetime.now(UTC))
            if stop is not None:
                allowance = 0
        progress = (index + 1) * 100 // len(parts)
        try:
            # a stop is applied inside the chunk, after its items are sorted: a chunk with
            # nothing left to send (all sent or skipped by an earlier attempt) is not a stop
            cut = await _chunk(
                ctx, actor, batch_id, chunk, max(0, allowance), tally, progress, stop
            )
        except StaleAttempt:
            raise
        except Exception as exc:
            wrapped = _wrap(exc)
            if wrapped is exc:
                raise
            raise wrapped from exc
        if cut:
            tally.not_sent += await _unsent(ctx, batch_id, parts[index + 1 :])
            break
    return tally


async def run_draft(ctx: JobContext) -> Outcome:
    """The driver body (module docstring)."""
    batch_id = _uuid(ctx.payload.get("batch_id"))
    async with tenant_uow(ctx.tenant_id) as uow:
        job = await uow.job_runs.get_by_id(ctx.job_run_id)
    if (
        batch_id is None
        or job is None
        or job.entity_type != DRAFT_ENTITY
        or batch_id != job.entity_id
    ):
        raise _failure(ErrorCode.IMPORT_FAILED, WRONG_JOB, ctx)
    per_row = ctx.payload.get(ROWS_MARKER) == ROWS_VERSION
    if not v2_feature_on("LISTING_HEALTH_ENABLED", job.tenant_id, get_settings()):
        raise await _parked(
            per_row, ctx, batch_id, _failure(ErrorCode.NOT_IMPLEMENTED, SWITCHED_OFF, ctx)
        )
    actor = await actor_for(ctx.tenant_id, job.created_by, ctx.job_run_id)
    if actor is None:
        raise await _parked(
            per_row, ctx, batch_id, _failure(ErrorCode.PERMISSION_DENIED, NO_ACTOR, ctx)
        )
    raw_markets = ctx.payload.get("marketplaces")
    markets = [str(m) for m in raw_markets] if isinstance(raw_markets, list) else []
    if not markets:
        raise _failure(ErrorCode.IMPORT_FAILED, WRONG_JOB, ctx)
    if per_row:  # Week 1 item 5: per-row state (`ledger`); a job without the marker runs v2-2's
        from app.services.bulk_draft.ledger import run_rows

        return await run_rows(ctx, actor, batch_id, markets)
    items, skipped = await _items(ctx, ctx.payload, markets)
    tally = await drive(ctx, actor, batch_id, items)
    tally.skipped.update(skipped)
    async with tenant_uow(ctx.tenant_id) as uow:
        sent = len(await uow.job_runs.sent_in_batch(batch_id))
    # an item is sent, skipped or not sent, never two of them: `not_sent` never exceeds the items
    # the batch has not sent, so a slip in the loop's counting cannot report a sent run `partial`
    tally.not_sent = min(tally.not_sent, max(0, len(items) - sent))
    result = tally.result(batch_id, 100 if tally.not_sent == 0 else _progress(tally, items), sent)
    log.info(
        "bulk_draft.finished",
        batch_id=str(batch_id),
        sent=sent,
        not_sent=tally.not_sent,
        skipped=sum(tally.skipped.values()),
        stopped_reason=tally.stopped_reason,
    )
    return Outcome("succeeded" if tally.not_sent == 0 else "partial", result)


async def _parked(
    per_row: bool, ctx: JobContext, batch_id: uuid.UUID, failure: JobFailed
) -> JobFailed:
    """A per-row run that cannot start parks its batch's due retries first, so the reaper's sweep
    does not restart it every minute; the failure is returned for the caller to raise."""
    if per_row:
        from app.services.bulk_draft.ledger import park_batch

        await park_batch(ctx.tenant_id, batch_id)
    return failure


def _progress(tally: Tally, items: Sequence[DraftItem]) -> int:
    if not items:
        return 100
    return min(100, (len(items) - tally.not_sent) * 100 // len(items))
