"""The catalog import: a seller's existing Amazon listings into Listing Health (v2-1 T23, T24;
AC8; B7, B9, D9-D13; invariant 1).

`run_catalog_import(ctx)` is the `bulk_import` body for an `op: "catalog_import"` payload
(`app.workers.import_jobs`). It holds only the read-only `CatalogReaderView`
(`app.workers.catalog_readers`), never a mutating adapter (`.importlinter`
`catalog-import-reader-only`), and runs under the one platform-wide `catalog_import` lock
(`app.workers.policy.lock_for`), so one import reads a marketplace at a time.

1. One short read transaction: the job row must be a `catalog_import` job whose `entity_id` is the
   payload's `marketplace_account_id`, the account an Amazon account of the job's tenant
   (else `IMPORT_FAILED`; a revoked or `needs_reconnect` account fails `AUTH_EXPIRED`), and the
   saved progress is read from the row's `result_json` (a retry, the reaper's requeue and a
   shutdown release all leave it in place, so an attempt resumes where the last one stopped).
2. The switches, through `v2_feature_on` for the job's tenant: `LISTING_HEALTH_ENABLED` **and**
   `CATALOG_IMPORT_ENABLED`. Off: the job succeeds with `stopped: "switch_off"` and nothing is
   read.
3. Report phase. No `report_id` yet: one `start_catalog_export` (createReport for the merchant
   listings report, the one POST the kill switch lets through), saved, fenced, **before** any
   poll, so a retry never asks for a second report. A saved `report_id` is polled, never
   recreated. The poll runs every `REPORT_POLL_S` up to `REPORT_WAIT_S`: `failed` fails the job
   (`IMPORT_FAILED`), a timeout is retryable (`MARKETPLACE_UNAVAILABLE`, the `report_id` kept),
   `cancelled` ends the job `succeeded` with no SKUs (Amazon had none to give; what an earlier
   import stored stays), `done` saves the `document_id`.
4. The export is read (`read_catalog_export`: the document link, valid 5 minutes, is fetched
   fresh on every attempt and never stored). A report Kuinn cannot read (another locale) fails
   `IMPORT_FAILED` with nothing written. The SKUs are the export's, sorted and unique; past
   `MAX_CATALOG_SKUS` only the first are read and the result says `partial`.
5. Content phase, from `next_index`, 20 SKUs a batch. Before each batch, one short read
   transaction checks the switches, the account (revoked or `needs_reconnect` stops with
   `stopped: "account_inactive"`, so a disconnect ends the reads at the next batch) and the time
   budget (`CATALOG_IMPORT_BUDGET_S` since `content_started_at`, across attempts: `stopped:
   "budget"`). A switch or account stop does not start the request cooldown
   (`app.services.catalog_imports.COOLDOWN_FREE_STOPS`); a budget stop does. Then
   `read_listings` outside any transaction (the B9 call budget is carried in the progress), then
   one transaction: `listing_snapshots.record` (origin `catalog_import`, a Kuinn listing's id when
   the SKU is one of its items; B7 row protection inside `record`) and the progress, fenced on the attempt (a lost fence raises `StaleAttempt` and the batch rolls
   back). An attempt that has run close to the job timeout hands over to a retry, which resumes
   at `next_index`.

An account the marketplace refuses (403, at any read) ends the job at once: `failed` with
`ACCOUNT_PERMISSION_DENIED` and how long to wait, with an alert to us. The account stays as it is.

`result_json` is always the whole `CatalogImportProgress` (`set_result` replaces the column), so
`report_id` and `document_id` are never dropped. Every save also carries `progress_pct` (the
`JobEnvelope` progress `GET /jobs/{job_id}` answers, as the bulk and spreadsheet imports write it):
0 while the report is made, then the share of SKUs read, at most 99 until the job ends. It holds ids and counts only, never a document
link or a SKU; logs carry counts only.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Final, Literal

from mkos_schemas.codes import ErrorCode
from mkos_schemas.enums import JobKind, Marketplace
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.adapters.amazon import constants as amazon_constants
from app.adapters.snapshots import ReadBudget
from app.core.config import get_settings
from app.core.flags import v2_feature_on
from app.core.logging import get_logger
from app.repositories.uow import tenant_uow
from app.services import listing_snapshots
from app.services.imports.runner import StaleAttempt
from app.workers.account_refused import note_refused_account
from app.workers.catalog_readers import (
    AccountInactive,
    AccountRefused,
    CatalogReaderView,
    ExportUnreadable,
    NotCatalogReadable,
    ReadFailed,
    open_catalog_reader,
)
from app.workers.errors import JobFailed, RetryableJobError, system_report
from app.workers.payloads import CatalogImportPayload
from app.workers.policy import CATALOG_IMPORT_ENTITY, POLICIES
from app.workers.registry import JobContext, Outcome
from app.workers.status_sync import auth_expired_report

__all__ = [
    "ATTEMPT_BUDGET_S",
    "BATCH_SKUS",
    "CatalogImportProgress",
    "catalog_import_on",
    "run_catalog_import",
]

log = get_logger(__name__)

ORIGIN: Final = "catalog_import"
BATCH_SKUS: Final = amazon_constants.LISTINGS_SEARCH_MAX_IDENTIFIERS
# An attempt hands over to a retry this long before the `bulk_import` body timeout, so a slow
# import resumes at its saved batch instead of ending JOB_TIMEOUT.
ATTEMPT_MARGIN_S: Final = 300
ATTEMPT_BUDGET_S: Final = POLICIES[JobKind.BULK_IMPORT].timeout_s - ATTEMPT_MARGIN_S

WRONG_JOB: Final = "The catalog import job does not name its marketplace account."
NOT_AMAZON: Final = "Catalog import is for Amazon accounts."
NOT_READABLE: Final = "This marketplace account cannot list its whole catalog."
REPORT_FAILED: Final = "Amazon could not build the listings report."
REPORT_UNREADABLE: Final = "The listings report came back in a format Kuinn cannot read yet."
# the wait is Amazon's own (Resolve common HTTP and authorization error codes, 403)
ACCOUNT_REFUSED: Final = (
    "Amazon did not let Kuinn read this account. If you connected it in the last hour, wait 60 "
    "minutes and start again, and do not connect it again before that. If not, check in Seller "
    "Central, under Manage Your Apps, that Kuinn still has access."
)

Phase = Literal["report", "content", "done"]
Stopped = Literal["switch_off", "account_inactive", "budget"]

Sleep = Callable[[float], Awaitable[None]]
_sleep: Sleep = asyncio.sleep
_now: Callable[[], datetime] = lambda: datetime.now(UTC)  # noqa: E731 - injected in tests
_monotonic: Callable[[], float] = time.monotonic


class CatalogImportProgress(BaseModel):
    """The job's whole `result_json` (NAMES progress shape; T23)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    op: Literal["catalog_import"] = "catalog_import"
    phase: Phase = "report"
    report_id: str | None = None
    document_id: str | None = None
    skus_total: int = Field(default=0, ge=0)
    skus_done: int = Field(default=0, ge=0)
    skus_skipped: int = Field(default=0, ge=0)
    skipped_reasons: dict[str, int] = Field(default_factory=dict)
    next_index: int = Field(default=0, ge=0)
    partial: bool = False
    content_started_at: datetime | None = None
    single_gets_left: int = Field(default=amazon_constants.MAX_SINGLE_GETS, ge=0)
    extra_search_calls_left: int = Field(default=amazon_constants.MAX_EXTRA_SEARCH_CALLS, ge=0)
    report_cached_possible: bool = False
    stopped: Stopped | None = None

    @classmethod
    def saved(cls, raw: object) -> CatalogImportProgress:
        """The progress an earlier attempt saved, or a fresh one (none, or unreadable)."""
        if not isinstance(raw, Mapping) or raw.get("op") != "catalog_import":
            return cls()
        try:
            return cls.model_validate(raw)
        except ValidationError:
            log.warning("catalog_import.progress_unreadable")
            return cls()

    def progress_pct(self) -> int:
        """The job's `progress_pct` (`JobEnvelope`, as the bulk and spreadsheet imports write it):
        0 in the report phase, the share of the SKU list read (`next_index` of `skus_total`, so a
        skipped SKU still moves it) capped at 99 in the content phase, 100 once done."""
        if self.phase == "done":
            return 100
        if self.phase != "content" or self.skus_total == 0:
            return 0
        return min(99, 100 * min(self.next_index, self.skus_total) // self.skus_total)

    def result(self) -> dict[str, Any]:
        """The whole progress, `progress_pct` included (derived on every save, never read back)."""
        return {**self.model_dump(mode="json"), "progress_pct": self.progress_pct()}


def catalog_import_on(tenant_id: uuid.UUID) -> bool:
    """Both switches for one tenant (never the settings themselves: the string `off` is truthy)."""
    settings = get_settings()
    return v2_feature_on("LISTING_HEALTH_ENABLED", tenant_id, settings) and v2_feature_on(
        "CATALOG_IMPORT_ENABLED", tenant_id, settings
    )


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


async def _refused(ctx: JobContext, account_id: uuid.UUID, marketplace: str) -> JobFailed:
    """One refusal says nothing of the account itself, so its state stays as it is; a second one
    may ask for a reconnect (`note_refused_account`). The progress is kept with the failure: a
    `report_id` in it says that Amazon had answered before it refused."""
    async with tenant_uow(ctx.tenant_id) as uow:
        row = await uow.job_runs.get_by_id(ctx.job_run_id)
        progress = CatalogImportProgress.saved(None if row is None else row.result_json)
    if progress.report_id is None:
        await note_refused_account(ctx, account_id, marketplace)
    failed = _failure(ErrorCode.ACCOUNT_PERMISSION_DENIED, ACCOUNT_REFUSED, ctx)
    failed.alert = True
    failed.result = progress.result()
    return failed


def _stop(progress: CatalogImportProgress, why: Stopped) -> Outcome:
    log.info(
        "catalog_import.stopped",
        stopped=why,
        skus_total=progress.skus_total,
        skus_done=progress.skus_done,
    )
    return Outcome(
        "succeeded", progress.model_copy(update={"stopped": why, "partial": True}).result()
    )


async def _save(ctx: JobContext, progress: CatalogImportProgress) -> None:
    """The whole progress, fenced on this attempt, in its own transaction."""
    async with tenant_uow(ctx.tenant_id) as uow:
        if not await uow.job_runs.set_result(ctx.job_run_id, ctx.attempt, progress.result()):
            raise StaleAttempt("a newer attempt owns the job")


async def _start(
    ctx: JobContext, payload: CatalogImportPayload
) -> tuple[CatalogImportProgress, str]:
    """Step 1: the job row, the account and the saved progress (one read transaction)."""
    async with tenant_uow(ctx.tenant_id) as uow:
        job = await uow.job_runs.get_by_id(ctx.job_run_id)
        if (
            job is None
            or job.entity_type != CATALOG_IMPORT_ENTITY
            or job.entity_id != payload.marketplace_account_id
        ):
            raise _failure(ErrorCode.IMPORT_FAILED, WRONG_JOB, ctx)
        account = await uow.marketplace_accounts.active_by_id(payload.marketplace_account_id)
        progress = CatalogImportProgress.saved(job.result_json)
    if account is None or account.marketplace != Marketplace.AMAZON.value:
        raise _failure(ErrorCode.IMPORT_FAILED, NOT_AMAZON, ctx)
    if account.status != "active":
        raise JobFailed(auth_expired_report())
    return progress, account.marketplace


async def _batch_check(
    ctx: JobContext, account_id: uuid.UUID, progress: CatalogImportProgress
) -> Stopped | None:
    """Step 5's check before a batch: the switches, the account, the time budget."""
    if not catalog_import_on(ctx.tenant_id):
        return "switch_off"
    async with tenant_uow(ctx.tenant_id) as uow:
        account = await uow.marketplace_accounts.active_by_id(account_id)
    if account is None or account.status != "active":
        return "account_inactive"
    if _over_budget(progress):
        return "budget"
    return None


def _over_budget(progress: CatalogImportProgress) -> bool:
    started = progress.content_started_at
    if started is None:
        return False
    return (_now() - started).total_seconds() > amazon_constants.CATALOG_IMPORT_BUDGET_S


async def _report(
    ctx: JobContext, reader: CatalogReaderView, progress: CatalogImportProgress
) -> CatalogImportProgress:
    """Step 3: create (once) and poll the report until it names its document; phase `done` when
    Amazon cancelled it."""
    if progress.report_id is None:
        report_id = await reader.start_catalog_export()
        progress = progress.model_copy(update={"phase": "report", "report_id": report_id})
        await _save(ctx, progress)
    assert progress.report_id is not None  # noqa: S101 - set just above or saved
    deadline = _monotonic() + amazon_constants.REPORT_WAIT_S
    while True:
        status = await reader.catalog_export_status(progress.report_id)
        if status.state == "done" and status.document_id:
            progress = progress.model_copy(update={"document_id": status.document_id})
            await _save(ctx, progress)
            return progress
        if status.state == "cancelled":
            log.info("catalog_import.report_cancelled")
            return progress.model_copy(update={"phase": "done"})
        if status.state == "failed":
            raise _failure(ErrorCode.IMPORT_FAILED, REPORT_FAILED, ctx)
        if _monotonic() >= deadline:
            log.info("catalog_import.report_slow", wait_s=amazon_constants.REPORT_WAIT_S)
            raise RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE)
        await _sleep(amazon_constants.REPORT_POLL_S)


def _skus(rows: Sequence[Any]) -> list[str]:
    return sorted({row.seller_sku for row in rows if isinstance(row.seller_sku, str)})


async def _content(
    ctx: JobContext,
    reader: CatalogReaderView,
    account_id: uuid.UUID,
    marketplace: str,
    progress: CatalogImportProgress,
    skus: Sequence[str],
    attempt_started: float,
) -> Outcome:
    """Step 5: the batches from `next_index`."""
    async with tenant_uow(ctx.tenant_id) as uow:
        listing_ids = await uow.listing_items.listing_ids_by_sku(account_id, skus)
    budget = ReadBudget(
        single_gets_left=progress.single_gets_left,
        extra_search_calls_left=progress.extra_search_calls_left,
    )
    start = progress.next_index
    while start < len(skus):
        stopped = await _batch_check(ctx, account_id, progress)
        if stopped is not None:
            return _stop(progress, stopped)
        if _monotonic() - attempt_started > ATTEMPT_BUDGET_S:
            log.info("catalog_import.handover", next_index=start)
            raise RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE)
        batch = list(skus[start : start + BATCH_SKUS])
        try:
            got = await reader.read_listings(batch, budget=budget)
        except AccountInactive:
            return _stop(progress, "account_inactive")
        reasons = Counter(progress.skipped_reasons)
        reasons.update(got.skipped)
        progress = progress.model_copy(
            update={
                "next_index": start + len(batch),
                "skus_done": progress.skus_done + len(got.snapshots),
                "skus_skipped": progress.skus_skipped
                + len(got.missing)
                + sum(got.skipped.values()),
                "skipped_reasons": dict(sorted(reasons.items())),
                "single_gets_left": max(0, budget.single_gets_left),
                "extra_search_calls_left": max(0, budget.extra_search_calls_left),
            }
        )
        async with tenant_uow(ctx.tenant_id) as uow:
            await listing_snapshots.record(
                uow,
                account_id=account_id,
                marketplace=marketplace,
                origin=ORIGIN,
                items=[(s, listing_ids.get(s.seller_sku)) for s in got.snapshots],
                now=_now(),
            )
            if not await uow.job_runs.set_result(ctx.job_run_id, ctx.attempt, progress.result()):
                raise StaleAttempt("a newer attempt owns the job")
        start = progress.next_index
    done = progress.model_copy(update={"phase": "done", "stopped": None})
    log.info(
        "catalog_import.done",
        skus_total=done.skus_total,
        skus_done=done.skus_done,
        skus_skipped=done.skus_skipped,
        partial=done.partial,
    )
    return Outcome("succeeded", done.result())


async def run_catalog_import(ctx: JobContext) -> Outcome:
    """The catalog import body (module docstring)."""
    attempt_started = _monotonic()
    try:
        payload = CatalogImportPayload.model_validate(ctx.payload)
    except ValidationError:
        raise _failure(ErrorCode.IMPORT_FAILED, WRONG_JOB, ctx) from None
    account_id = payload.marketplace_account_id
    progress, marketplace = await _start(ctx, payload)
    if not catalog_import_on(ctx.tenant_id):
        return _stop(progress, "switch_off")
    if _over_budget(progress):
        return _stop(progress, "budget")
    try:
        reader = await open_catalog_reader(ctx.tenant_id, account_id)
    except AccountInactive:
        raise JobFailed(auth_expired_report()) from None
    except NotCatalogReadable:
        raise _failure(ErrorCode.IMPORT_FAILED, NOT_READABLE, ctx) from None
    except AccountRefused:
        raise await _refused(ctx, account_id, marketplace) from None
    except ReadFailed:
        raise RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE) from None
    try:
        if progress.document_id is None:
            progress = await _report(ctx, reader, progress)
        if progress.phase == "done":
            return Outcome("succeeded", progress.result())
        assert progress.document_id is not None  # noqa: S101 - `_report` saved it
        try:
            export = await reader.read_catalog_export(progress.document_id)
        except ExportUnreadable:
            raise _failure(ErrorCode.IMPORT_FAILED, REPORT_UNREADABLE, ctx) from None
        skus = _skus(export.rows)
        cap = amazon_constants.MAX_CATALOG_SKUS
        if progress.phase != "content":
            progress = progress.model_copy(
                update={
                    "phase": "content",
                    "skus_total": min(len(skus), cap),
                    "skus_skipped": export.malformed,
                    "next_index": 0,
                    "partial": len(skus) > cap,
                    "content_started_at": _now(),
                    "single_gets_left": amazon_constants.MAX_SINGLE_GETS,
                    "extra_search_calls_left": amazon_constants.MAX_EXTRA_SEARCH_CALLS,
                    "report_cached_possible": True,
                }
            )
            await _save(ctx, progress)
        return await _content(
            ctx, reader, account_id, marketplace, progress, skus[:cap], attempt_started
        )
    except AccountInactive:
        raise JobFailed(auth_expired_report()) from None
    except AccountRefused:
        raise await _refused(ctx, account_id, marketplace) from None
    except ReadFailed:
        raise RetryableJobError(ErrorCode.MARKETPLACE_UNAVAILABLE) from None
    finally:
        await reader.aclose()
